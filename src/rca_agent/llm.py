"""Factory de modelos de LLM PROVIDER-AGNÓSTICA (spec: LLM-factory).

O provider (OpenAI, Azure OpenAI, Anthropic, Google Vertex/GenAI, Bedrock, ...) e o modelo
são definidos em config/llm.yaml. Os segredos (chaves) ficam no .env, com os NOMES padrão
que cada integração do LangChain já lê do ambiente.

- Não-Azure: usa os helpers unificados init_chat_model / init_embeddings do LangChain.
- Azure OpenAI: construímos AzureChatOpenAI/AzureOpenAIEmbeddings direto (precisa de endpoint
  e api_version, que ficam no .env).

ONDE MEXER: para trocar de provider/modelo, edite config/llm.yaml (NÃO este arquivo).
"""

from __future__ import annotations  # anotações de tipo adiantadas

import contextlib
import contextvars
from functools import lru_cache  # cacheia os clientes (não recria a cada chamada)
from typing import Any
from urllib.parse import urlparse

from .config import ChatModelConfig, get_config  # lê a config (llm.yaml + segredos)
from .observability import get_logger  # log de qual LLM respondeu (primário/reserva)

_log = get_logger(__name__)


def _provider_hint(provider: str) -> str:  # dica de qual pacote instalar por provider
    pkgs = {                              # mapeamento provider -> pacote pip
        "openai": "langchain-openai",
        "azure_openai": "langchain-openai",
        "anthropic": "langchain-anthropic",
        "google_vertexai": "langchain-google-vertexai",
        "google_genai": "langchain-google-genai",
        "bedrock": "langchain-aws",
        "bedrock_converse": "langchain-aws",
        "cohere": "langchain-cohere",
        "mistralai": "langchain-mistralai",
        "ollama": "langchain-ollama",
    }
    return pkgs.get(provider, f"langchain-{provider}")  # pacote sugerido


def _build_chat(chat: ChatModelConfig):
    """Constrói UM cliente de chat a partir de uma config (qualquer provider). Sem cache."""
    cfg = get_config()                    # config completa (segredos do Azure)
    try:                                  # o pacote do provider pode não estar instalado
        if chat.provider == "azure_openai":  # caminho Azure (conhecido-bom)
            from langchain_openai import AzureChatOpenAI  # cliente Azure
            s = cfg.settings              # segredos do Azure
            return AzureChatOpenAI(
                azure_deployment=chat.model,          # no Azure, "model" é o deployment
                azure_endpoint=s.azure_openai_endpoint,  # endpoint (do .env)
                api_key=s.azure_openai_api_key,       # chave (do .env)
                api_version=s.openai_api_version,     # versão (do .env)
                temperature=chat.temperature,         # temperatura
                **chat.params,                        # kwargs extras opcionais
            )
        # Demais providers: helper unificado do LangChain.
        from langchain.chat_models import init_chat_model  # helper multi-provider
        kwargs = dict(chat.params)         # kwargs extras opcionais
        if chat.base_url():                # se há endpoint configurado (gateway/proxy)...
            kwargs.setdefault("base_url", chat.base_url())  # ...passa como base_url
        return init_chat_model(
            chat.model,                    # id do modelo
            model_provider=chat.provider,  # provider (openai, anthropic, google_vertexai, ...)
            temperature=chat.temperature,  # temperatura
            **kwargs,                      # inclui base_url quando aplicável
        )
    except ImportError as exc:            # pacote do provider ausente...
        raise RuntimeError(               # ...mensagem clara de como resolver
            f"Provider de chat '{chat.provider}' requer o pacote '{_provider_hint(chat.provider)}'. "
            f"Instale-o (pip install {_provider_hint(chat.provider)}). Detalhe: {exc}"
        ) from exc


@lru_cache(maxsize=1)  # cria o cliente de chat PRIMÁRIO uma vez só
def get_chat_model():
    """Instancia o modelo de chat PRIMÁRIO conforme config/llm.yaml:chat (qualquer provider)."""
    return _build_chat(get_config().llm.chat)


@lru_cache(maxsize=1)  # cria o cliente de chat RESERVA uma vez só (se configurado)
def get_chat_model_fallback():
    """Instancia o modelo de chat RESERVA (llm.yaml:chat_fallback) ou None se não configurado."""
    fb = get_config().llm.chat_fallback
    return _build_chat(fb) if fb else None


def uso_de_tokens(resp) -> dict:
    """Tokens de UMA resposta. `{}` quando o provedor nao informa.

    Dois formatos porque os provedores divergem: `usage_metadata` e o campo padronizado do
    LangChain moderno; `response_metadata.token_usage` e o formato antigo que o Azure OpenAI
    ainda devolve em algumas versoes. Ler so um daria zero silencioso justamente no provedor
    que a maioria dos tenants usa.

    `cache_leitura`, `cache_escrita` e `raciocinio` so aparecem quando o provedor informa e sao
    maiores que zero. Os tres mudam a conta: token servido do cache custa uma fracao do preco, e
    token de raciocinio e cobrado como saida sem aparecer no texto. Sem eles, "o prompt cresceu" e
    "o cache parou de acertar" dao o mesmo numero.
    """
    u = getattr(resp, "usage_metadata", None) or {}
    if not u:
        u = (getattr(resp, "response_metadata", None) or {}).get("token_usage") or {}
    ent = int(u.get("input_tokens") or u.get("prompt_tokens") or 0)
    sai = int(u.get("output_tokens") or u.get("completion_tokens") or 0)
    if not (ent or sai):
        return {}
    uso = {"entrada": ent, "saida": sai, "total": ent + sai}
    det_ent = u.get("input_token_details") or u.get("prompt_tokens_details") or {}
    det_sai = u.get("output_token_details") or u.get("completion_tokens_details") or {}
    for chave, valor in (("cache_leitura", det_ent.get("cache_read") or det_ent.get("cached_tokens")),
                         ("cache_escrita", det_ent.get("cache_creation")),
                         ("raciocinio", det_sai.get("reasoning") or det_sai.get("reasoning_tokens"))):
        if valor:
            uso[chave] = int(valor)
    return uso


# PROPOSITO DA CHAMADA: diagnose, rediagnose, plan... Responde "em que o agente gasta", que o total
# de tokens nao responde. ContextVar, e nao so parametro, porque `_diagnose_llm` e chamado por
# mais de um caminho (e trocado por dubles nos testes): quem sabe o proposito e o chamador de cima,
# que embrulha com `with proposito("rediagnose"):` sem mudar a assinatura de ninguem no meio.
_PROPOSITO: contextvars.ContextVar[str] = contextvars.ContextVar("llm_proposito", default="")


@contextlib.contextmanager
def proposito(nome: str):
    """Marca com este proposito as chamadas de LLM feitas dentro do bloco."""
    tok = _PROPOSITO.set(nome)
    try:
        yield
    finally:
        _PROPOSITO.reset(tok)


# CONVENCAO GenAI DO OTel, fixada no commit 760c1da de
# github.com/open-telemetry/semantic-conventions-genai. Fixada por commit porque a spec esta em
# Development, sem release, e os nomes ja mudaram duas vezes (gen_ai.system -> provider.name,
# prompt_tokens -> input_tokens). Ao subir de commit, confira esta tabela inteira.
#
# ESCRITA DUPLA: os `llm.*` de antes continuam no span ate as consultas e o painel migrarem.
# O NOME do span e o unico que nao da para duplicar: era `llm.invoke`, agora e `chat <modelo>`.
# Consulta antiga por span.name passa a filtrar por `isNotNull(gen_ai.operation.name)`.
#
# CONTEUDO NAO VAI: `gen_ai.input.messages`/`output.messages` sao opt-in na spec e levam PII
# (o payload do Dynatrace tem response.body de cliente). Equivale a
# OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=NO_CONTENT, sem depender da variavel.
_GENAI_PROVEDOR = {
    "azure_openai": "azure.ai.openai",
    "openai": "openai",
    "anthropic": "anthropic",
    "google_vertexai": "gcp.vertex_ai",
    "google_genai": "gcp.gen_ai",
    "bedrock": "aws.bedrock",
    "bedrock_converse": "aws.bedrock",
    "cohere": "cohere",
    "mistralai": "mistral_ai",
}
_GENAI_USO = {
    "entrada": "gen_ai.usage.input_tokens",
    "saida": "gen_ai.usage.output_tokens",
    "cache_leitura": "gen_ai.usage.cache_read.input_tokens",
    "cache_escrita": "gen_ai.usage.cache_write.input_tokens",
    "raciocinio": "gen_ai.usage.reasoning.output_tokens",
}


def _servidor(chat_cfg: ChatModelConfig) -> tuple[str, int]:
    """(host, porta) do endpoint do modelo, para `server.address`. ("", 0) quando nao se sabe."""
    try:
        url = (get_config().settings.azure_openai_endpoint if chat_cfg.provider == "azure_openai"
               else chat_cfg.base_url()) or ""
        u = urlparse(url)
        return (u.hostname or "", u.port or (443 if u.scheme == "https" else 0))
    except Exception:  # noqa: BLE001
        return ("", 0)


def _atributos_iniciais(chat_cfg: ChatModelConfig, label: str, purpose: str) -> dict:
    """O que se sabe ANTES da resposta. Vai na criacao do span e sobrevive se a chamada falhar."""
    attrs: dict[str, Any] = {
        "gen_ai.operation.name": "chat",
        "gen_ai.provider.name": _GENAI_PROVEDOR.get(chat_cfg.provider, chat_cfg.provider),
        "gen_ai.request.model": chat_cfg.model,
        "aiops.purpose": purpose,
        # `primario` ou `reserva`: quando o custo sobe sem explicacao, a primeira pergunta
        # e "o primario esta caindo?". Sem este atributo, a resposta exige ler log.
        "llm.tentativa": label,
        "llm.provider": chat_cfg.provider,
        "llm.model": chat_cfg.model,
    }
    temperatura = getattr(chat_cfg, "temperature", None)
    if isinstance(temperatura, (int, float)):
        attrs["gen_ai.request.temperature"] = float(temperatura)
    host, porta = _servidor(chat_cfg)
    if host:
        attrs["server.address"] = host
        if porta:
            attrs["server.port"] = porta
    return attrs


def _anotar(sp, *, model: str, purpose: str, resp) -> dict:
    """Poe no span e no contador o que esta chamada custou e quem respondeu. Nunca levanta."""
    uso = uso_de_tokens(resp)
    try:
        from . import otel
        otel.contar_tokens(uso.get("entrada", 0), uso.get("saida", 0), model, proposito=purpose)
    except Exception:  # noqa: BLE001
        pass
    try:
        if sp is not None and sp.is_recording():
            meta = getattr(resp, "response_metadata", None) or {}
            if meta.get("model_name"):
                sp.set_attribute("gen_ai.response.model", str(meta["model_name"]))
            if meta.get("id"):
                sp.set_attribute("gen_ai.response.id", str(meta["id"]))
            if meta.get("finish_reason"):
                sp.set_attribute("gen_ai.response.finish_reasons", [str(meta["finish_reason"])])
            for k, v in uso.items():
                sp.set_attribute(f"llm.tokens.{k}", v)
                if k in _GENAI_USO:
                    sp.set_attribute(_GENAI_USO[k], v)
    except Exception:  # noqa: BLE001 — telemetria nunca derruba a chamada
        pass
    return uso


def _atributos_do_evento(chat_cfg: ChatModelConfig, label: str, purpose: str, resp=None, uso=None) -> dict:  # noqa: ANN001
    """Atributos dos eventos GenAI de log: os da semconv que o span tem, sem os `llm.*` legados."""
    attrs = {k: v for k, v in _atributos_iniciais(chat_cfg, label, purpose).items()
             if k.startswith(("gen_ai.", "server.", "aiops."))}
    meta = getattr(resp, "response_metadata", None) or {}
    if meta.get("model_name"):
        attrs["gen_ai.response.model"] = str(meta["model_name"])
    if meta.get("id"):
        attrs["gen_ai.response.id"] = str(meta["id"])
    if meta.get("finish_reason"):
        attrs["gen_ai.response.finish_reasons"] = [str(meta["finish_reason"])]
    for k, v in (uso or {}).items():
        if k in _GENAI_USO:
            attrs[_GENAI_USO[k]] = v
    return attrs


def _span(tr, chat_cfg: ChatModelConfig, label: str, purpose: str):
    """Span CLIENT `chat <modelo>`, ou um contexto vazio quando nao ha OTel."""
    if tr is None:
        return contextlib.nullcontext()
    try:
        from opentelemetry.trace import SpanKind
        return tr.start_as_current_span(f"chat {chat_cfg.model}", kind=SpanKind.CLIENT,
                                        attributes=_atributos_iniciais(chat_cfg, label, purpose))
    except Exception:  # noqa: BLE001
        return contextlib.nullcontext()


def invoke_chat(messages, *, purpose: str = "", so_primario: bool = False):
    """Invoca a cadeia de LLMs: primário -> reserva. Loga qual respondeu; levanta se ambos falharem.

    E O PONTO UNICO de chamada de chat do agente: o que chama LLM por fora daqui fica de fora da
    conta de custo. `purpose` diz para que foi a chamada; sem ele, vale o de `proposito()`.

    `so_primario` e para quem testa o PRIMARIO de proposito (o healthcheck) ou nunca teve reserva
    (as skills do fluxo do ServiceNow): o comportamento deles fica igual, so passa a ser medido.

    A heurística (fallback final, sem LLM) fica a cargo de quem chama (ex.: alerts.diagnose)."""
    cfg = get_config()
    attempts = [("primário", cfg.llm.chat, get_chat_model)]
    if cfg.llm.chat_fallback and not so_primario:      # só entra na cadeia se houver reserva
        attempts.append(("reserva", cfg.llm.chat_fallback, get_chat_model_fallback))
    purpose = purpose or _PROPOSITO.get() or "desconhecido"

    try:
        from . import otel
        tr = otel.tracer()
    except Exception:  # noqa: BLE001
        tr = None

    last_exc: Exception | None = None
    for label, chat_cfg, factory in attempts:
        try:
            # UM SPAN POR CHAMADA, e nao um por diagnostico: um diagnostico faz varias
            # chamadas (diagnose, plan, rediagnose) e somar tudo num span so esconde
            # qual delas custa. `contextlib.nullcontext` quando nao ha OTel -- o caminho
            # sem telemetria fica identico ao de antes.
            #
            # Os LOGS desta chamada saem DENTRO do span: fora dele, a linha
            # "respondeu"/"falhou" levava o trace do diagnostico, e nao o da chamada.
            with _span(tr, chat_cfg, label, purpose) as sp:
                try:
                    resp = factory().invoke(messages)
                except Exception as exc:
                    if sp is not None:
                        with contextlib.suppress(Exception):
                            sp.set_attribute("error.type", type(exc).__qualname__)
                    _log.warning("LLM %s falhou (%s/%s): %s", label, chat_cfg.provider, chat_cfg.model, exc)
                    with contextlib.suppress(Exception):
                        from . import otel
                        # Convencao GenAI: `gen_ai.client.operation.exception`, WARN.
                        otel.genai_excecao(sp, exc, dict(_atributos_do_evento(chat_cfg, label, purpose),
                                                         **{"error.type": type(exc).__qualname__}))
                    raise
                uso = _anotar(sp, model=chat_cfg.model, purpose=purpose, resp=resp)
                _log.info("LLM %s respondeu (%s/%s)%s | proposito %s.", label, chat_cfg.provider, chat_cfg.model,
                          (" | tokens %d (entrada %d, saida %d) | cache %d"
                           % (uso["total"], uso["entrada"], uso["saida"], uso.get("cache_leitura", 0)))
                          if uso else "", purpose)
                with contextlib.suppress(Exception):
                    from . import otel
                    # Convencao GenAI: `gen_ai.client.inference.operation.details`, um por
                    # chamada, DEBUG e sem corpo, com os atributos do span e no contexto dele.
                    otel.genai_detalhes(sp, _atributos_do_evento(chat_cfg, label, purpose, resp, uso))
            return resp
        except Exception as exc:  # noqa: BLE001 — tenta o próximo da cadeia (a falha ja foi logada)
            last_exc = exc

    raise RuntimeError(f"Todos os LLMs configurados falharam. Último erro: {last_exc}")


@lru_cache(maxsize=1)  # cria o cliente de embeddings uma vez só
def get_embeddings():
    """Instancia o modelo de embeddings conforme config/llm.yaml (qualquer provider)."""
    cfg = get_config()                    # config completa
    emb = cfg.llm.embedding               # seção de embedding
    extra = dict(emb.params)              # kwargs extras
    if emb.dimensions:                    # se o modelo permite reduzir dimensões...
        extra.setdefault("dimensions", emb.dimensions)  # ...passa como kwarg
    try:                                  # o pacote do provider pode não estar instalado
        if emb.provider == "azure_openai":  # caminho Azure (conhecido-bom)
            from langchain_openai import AzureOpenAIEmbeddings  # cliente Azure de embeddings
            s = cfg.settings              # segredos do Azure
            return AzureOpenAIEmbeddings(
                azure_deployment=emb.model,           # no Azure, "model" é o deployment
                azure_endpoint=s.azure_openai_endpoint,  # endpoint
                api_key=s.azure_openai_api_key,       # chave
                api_version=s.openai_api_version,     # versão
                **extra,                              # dimensões + kwargs extras
            )
        # Demais providers: helper unificado do LangChain.
        from langchain.embeddings import init_embeddings  # helper multi-provider
        if emb.base_url():                # se há endpoint configurado (gateway/proxy)...
            extra.setdefault("base_url", emb.base_url())  # ...passa como base_url
        return init_embeddings(emb.model, provider=emb.provider, **extra)  # instancia
    except ImportError as exc:            # pacote do provider ausente...
        raise RuntimeError(               # ...mensagem clara
            f"Provider de embeddings '{emb.provider}' requer o pacote '{_provider_hint(emb.provider)}'. "
            f"Instale-o (pip install {_provider_hint(emb.provider)}). Detalhe: {exc}"
        ) from exc
