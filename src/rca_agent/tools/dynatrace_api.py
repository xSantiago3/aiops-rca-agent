"""Cliente Dynatrace (Gen3/Grail) via OAuth + DQL (spec: TOOL-dynatrace).

Autentica de dois jeitos (plug-and-play, detectado pelo prefixo da credencial):
  - OAuth client (dt0s02.<id>.<secret>): client-credentials no SSO -> JWT.
  - Platform token (dt0s16...) ou API token: usado direto como Bearer, sem SSO.
Consulta o Grail via DQL Query API (execute + poll). Lê env_url e a credencial do .env
(DYNATRACE_ENV_URL, DYNATRACE_API_TOKEN). Não imprime segredo/JWT.

DUAS CREDENCIAIS, DOIS PAPÉIS:
  - DYNATRACE_API_TOKEN  do CLIENTE, para INVESTIGAR (leitura). É o que `_token()` devolve.
  - DT_CLIENT_SECRET     do TIME, para a ENTREGA (`automation:workflows:run`). É o que
                         `_token_entrega()` devolve, com fallback para a do cliente.
Pedir escopo de escrita a cada cliente é pedir o que não precisamos: a credencial do time já
o tem. Quem cria os workflows e o EdgeConnect é o pipeline de deploy, não este módulo.

ONDE MEXER: as consultas DQL (list_problems/get_problem).
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any

from ..config import get_config
from ..observability import get_logger
from .base import ToolError

_log = get_logger(__name__)

SSO_TOKEN_URL = "https://sso.dynatrace.com/sso/oauth2/token"
# Pede primeiro o conjunto AMPLO (logs/spans/metrics/entities p/ enriquecimento); se o client
# não tiver esses escopos, o SSO recusa e caímos no conjunto mínimo (buckets+events).
# NAO pedimos escopo na troca do SSO. Antes havia uma lista fixa aqui, so com `storage:*`, e
# a entrega usava ESTE MESMO token: token pedido com essa lista devolve 403 em
# /platform/automation/v1/workflows. O agente investigaria e falharia na ENTREGA --
# diagnostico pronto, ninguem recebe.
#
# A entrega tem credencial propria (`_token_entrega`), o que reduz o alcance deste problema
# mas NAO o elimina: sem DT_CLIENT_SECRET configurada, a entrega volta a usar o
# token do cliente e a lição continua valendo.
#
# Sem o parametro `scope`, o SSO devolve exatamente o que a politica concede. A lista de
# permissoes passa a viver num lugar so (a politica do Dynatrace), em vez de duplicada aqui
# e obrigada a acompanhar cada capacidade nova.
#
# De quebra: pedir um escopo que a credencial NAO tem devolve `400 invalid_request` sem
# descricao -- que se le como credencial invalida. Nao pedir elimina essa classe de erro.
SCOPE_SETS: list[str] = []
QUERY_EXECUTE = "/platform/storage/query/v1/query:execute"
QUERY_POLL = "/platform/storage/query/v1/query:poll"


def _normalizar_credencial(token: str) -> str:
    """Aceita a credencial do Dynatrace em QUALQUER das formas em que ela e entregue.

    POR QUE EXISTE: o Dynatrace entrega QUATRO campos (Client_ID, Client_Secret, Dynatrace_URN,
    Service_user), e o que este modulo precisa e UM valor: `dt0s02.<id>.<segredo>`, do qual o
    client_id sai por `split(".")[:2]`. Quem preenche a configuracao tem de saber que dois
    dos quatro campos se CONCATENAM -- e nada na tela do Dynatrace diz isso.

    Errar produz o pior diagnostico possivel: o SSO devolve `400 invalid_request` com
    **error_description vazia**. Nao diz que faltou concatenar, nao diz que o segredo esta
    incompleto, nao diz nada.

    Entao: normaliza aqui, e quando nao der, FALHA DIZENDO O QUE FAZER.

    Formas aceitas:
      - `dt0s02.<id>.<segredo>`         -> ja completo, passa direto
      - Client_ID e Client_Secret juntos em DYNATRACE_CLIENT_ID/_CLIENT_SECRET -> concatena
      - `dt0s16...` / `dt0c01...`       -> token direto, nao passa pelo SSO
    """
    token = (token or "").strip().strip('"').strip("'")
    if not token.startswith("dt0s02."):
        return token                      # platform token / API token classico: usado direto

    partes = token.split(".")
    if len(partes) >= 3 and partes[2]:
        return token                      # ja e `dt0s02.<id>.<segredo>`

    # Chegou so o Client_ID (`dt0s02.<id>`). O segredo pode ter vindo separado.
    segredo = (os.getenv("DYNATRACE_CLIENT_SECRET") or "").strip().strip('"').strip("'")
    if segredo:
        # Se o proprio segredo ja vier completo, ele manda -- nao concatena duas vezes.
        return segredo if segredo.startswith("dt0s02.") else f"{token}.{segredo}"

    raise ToolError("""DYNATRACE_API_TOKEN tem so o Client_ID (%s), falta o segredo.
  O Dynatrace entrega Client_ID e Client_Secret SEPARADOS, mas aqui eles vao JUNTOS:
      DYNATRACE_API_TOKEN=<Client_ID>.<Client_Secret>
  Ou informe DYNATRACE_CLIENT_SECRET separado que eu junto.
  (Sem isso o SSO responde 400 com descricao VAZIA, que nao explica nada.)""" % token)


def _cfg() -> tuple[str, str]:
    s = get_config().settings
    base = (s.dynatrace_env_url or "").rstrip("/")
    secret = _normalizar_credencial(
        s.dynatrace_api_token or os.getenv("DYNATRACE_CLIENT_ID", ""))
    if not base or not secret:
        raise ToolError("Faltando DYNATRACE_ENV_URL ou DYNATRACE_API_TOKEN no .env.")
    return base, secret


# Socket. 60s era o valor herdado; o problema nunca foi o tamanho dele (a consulta que
# estourava responde em segundos), foi haver dez trocas de token concorrentes. Mantido em 60.
_TIMEOUT_HTTP_S = 60


def _http(url: str, method: str = "GET", headers: dict | None = None, data: bytes | None = None):
    req = urllib.request.Request(url, method=method, headers=headers or {}, data=data)
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT_HTTP_S) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except TimeoutError as e:
        # "The read operation timed out" sozinho no log não diz QUAL chamada morreu, e a
        # mensagem sobe até o `except` do coletor, que só sabe o nome da coleta. Acrescentar a
        # rota transforma meia hora de leitura de log em dez segundos.
        rota = urllib.parse.urlsplit(url).path or url
        raise TimeoutError(f"{e} (timeout de {_TIMEOUT_HTTP_S}s em {method} {rota})") from e


# LEITURA DE DQL COM RETENTATIVA -- só execute e poll do Grail, que são leitura e podem repetir.
#
# Nos logs, cerca de metade dos diagnósticos perdia ao menos um coletor, e as falhas eram TODAS
# a requisição sem resposta, não a consulta lenta:
#   The read operation timed out (timeout de 60s em POST .../query:execute)
#   The read operation timed out (timeout de 60s em GET  .../query:poll)
#   Remote end closed connection without response
# As mesmas consultas, refeitas de fora do cluster, respondem em poucos segundos -- uma por vez e
# várias em paralelo. Uma conexão perdida custava o coletor inteiro: uma tentativa de 60 s.
#
# Agora: até 3 tentativas de 20 s dentro do MESMO orçamento de 60 s por consulta, e o Grail segura
# a resposta até 10 s (`requestTimeoutMilliseconds`) -- consulta de 1-3 s volta no próprio execute,
# com menos polls e menos conexões expostas. NÃO vale para `run_workflow` (escrita: repetir duplica
# o card no Teams) nem para a troca de token no SSO (já tem a sua trava).
_TENTATIVAS_DQL = 3
_TIMEOUT_TENTATIVA_DQL_S = 20
_ORCAMENTO_DQL_S = 60
_GRAIL_SEGURA_MS = 10000


def _conexao_perdida(exc: BaseException) -> bool:
    """Timeout de leitura, conexão fechada ou resetada: a requisição se perdeu, vale repetir."""
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    if isinstance(exc, urllib.error.URLError) and not isinstance(exc, urllib.error.HTTPError):
        motivo = getattr(exc, "reason", None)
        return isinstance(motivo, (TimeoutError, ConnectionError)) or "timed out" in str(exc).lower()
    return "remote end closed" in str(exc).lower()


def _http_leitura(url: str, method: str, headers: dict, data: bytes | None, prazo: float):
    """`_http` com retentativa por conexão perdida, até o `prazo` (time.time()) da consulta."""
    ultima: BaseException | None = None
    for tentativa in range(1, _TENTATIVAS_DQL + 1):
        resta = prazo - time.time()
        if resta <= 1:
            break
        req = urllib.request.Request(url, method=method, headers=headers, data=data)
        try:
            with urllib.request.urlopen(req, timeout=min(_TIMEOUT_TENTATIVA_DQL_S, resta)) as resp:
                return resp.status, resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace")
        except Exception as e:  # noqa: BLE001 — só conexão perdida repete; o resto sobe igual
            if not _conexao_perdida(e):
                raise
            ultima = e
            rota = urllib.parse.urlsplit(url).path.rsplit("/", 1)[-1]
            _log.info("dql.retentativa rota=%s tentativa=%d motivo=%s", rota, tentativa, type(e).__name__)
            time.sleep(min(0.5 * tentativa, max(0.0, prazo - time.time() - 1)))
    rota = urllib.parse.urlsplit(url).path or url
    raise TimeoutError(f"{ultima or 'sem tempo'} (timeout: {_TENTATIVAS_DQL} tentativas em "
                       f"{_ORCAMENTO_DQL_S}s em {method} {rota})") from ultima


# JWT do SSO por credencial: (token, instante_de_expiracao). NÃO é lru_cache de propósito.
_BEARERS: dict[str, tuple[str, float]] = {}
# UMA troca no SSO por credencial, mesmo com os coletores todos partindo juntos.
#
# POR QUE ISTO EXISTE: os coletores rodam num ThreadPoolExecutor e a primeira requisição de um
# pod NOVO pega o cache de token VAZIO. Sem trava, cada thread faz a sua própria troca no SSO --
# dez ao mesmo tempo, com a mesma credencial -- e várias ficavam penduradas até estourar o
# socket de 60s. No log, os coletores caíam todos no MESMO instante: deadline compartilhado, não
# consulta pesada. Com o cache quente, o mesmo alerta não perdia coletor nenhum, e a mesma DQL,
# rodada à mão, responde em segundos.
#
# Com a trava, a primeira thread troca e as outras ESPERAM ~1s e leem do cache.
_LOCK_BEARER = threading.Lock()
# Renova este tanto ANTES de expirar. O relógio do pod e o do SSO não são o mesmo, e um
# diagnóstico pode levar minutos entre pegar o token e usá-lo na entrega.
_MARGEM_RENOVACAO_S = 120


def _bearer_cache_clear() -> None:
    """Esquece os JWTs. Usado nos testes; em runtime a expiração cuida disso."""
    _BEARERS.clear()


def _bearer(credencial: str) -> str:
    """Troca uma credencial por Bearer, RESPEITANDO O PRAZO do JWT.

    - **OAuth client** (`dt0s02.<id>.<secret>`): troca por um JWT no SSO (client-credentials).
    - **Platform token** (`dt0s16...`) ou API token clássico: usado DIRETO como Bearer (sem SSO).

    POR QUE NÃO É @lru_cache (já foi): lru_cache não tem prazo. O JWT do SSO expira, e o
    processo seguia devolvendo o mesmo para sempre -- `401 Jwt expired at ...` horas depois de
    expirar. Efeito prático: o agente sobe,
    investiga e entrega normalmente na primeira hora e para de entregar depois, sem
    reiniciar e sem nada mudar na configuração. O pod fica "saudável" e inútil.

    Cacheado POR CREDENCIAL: são duas (leitura do cliente, entrega do time). Um cache
    único devolveria o JWT de uma para a outra, e isso quase não daria sintoma -- a
    credencial do time também LÊ, então o erro só apareceria na hora de escrever.

    Não imprime segredo/JWT.
    """
    if not credencial.startswith("dt0s02."):
        return credencial            # platform/API token: já é Bearer, não passa pelo SSO
    agora = time.time()
    guardado = _BEARERS.get(credencial)
    if guardado and guardado[1] - _MARGEM_RENOVACAO_S > agora:
        return guardado[0]
    with _LOCK_BEARER:
        # Confere de novo DENTRO da trava: quem esperou provavelmente já tem o token pronto,
        # posto por quem entrou primeiro. Sem esta segunda checagem a trava só serializaria as
        # dez trocas em vez de eliminar nove.
        guardado = _BEARERS.get(credencial)
        if guardado and guardado[1] - _MARGEM_RENOVACAO_S > time.time():
            return guardado[0]
        return _trocar_no_sso(credencial)


def _trocar_no_sso(credencial: str) -> str:
    """A troca em si. Chamada SEMPRE com _LOCK_BEARER tomada."""
    agora = time.time()
    client_id = ".".join(credencial.split(".")[:2])  # dt0s02.<id>
    form = {"grant_type": "client_credentials",
            "client_id": client_id, "client_secret": credencial}
    st, body = _http(
        SSO_TOKEN_URL, "POST",
        {"Content-Type": "application/x-www-form-urlencoded"},
        urllib.parse.urlencode(form).encode(),
    )
    if st != 200:
        raise ToolError(f"Falha OAuth no SSO ({st}: {body[:200]})")
    d = json.loads(body)
    # `expires_in` é o que o SSO promete. Sem ele, 5 min: curto o bastante para não segurar
    # um token morto, longo o bastante para não trocar a cada chamada.
    prazo = float(d.get("expires_in") or 300)
    _BEARERS[credencial] = (d["access_token"], agora + prazo)
    return d["access_token"]


def _token() -> str:
    """Bearer da INVESTIGAÇÃO: a credencial do CLIENTE (DYNATRACE_API_TOKEN)."""
    _, secret = _cfg()
    return _bearer(secret)


def _token_entrega() -> str:
    """Bearer da ENTREGA: a credencial do TIME (DT_CLIENT_SECRET), se houver.

    Disparar o workflow de e-mail exige `automation:workflows:run`, que é escrita. O token do
    cliente é de leitura -- usá-lo aqui devolve 403 no primeiro alerta real, com o diagnóstico
    já pronto. A credencial do time tem o escopo e alcança o ambiente do cliente.

    Fallback para a do cliente quando DT_CLIENT_SECRET não está configurada: instância antiga,
    cujo token do cliente tem o escopo, continua entregando sem mudar nada.
    """
    nossa = (get_config().settings.dt_client_secret or "").strip()
    if not nossa:
        return _token()
    return _bearer(_normalizar_credencial(nossa))


def dql(query: str, poll_attempts: int = 30, interval_s: float = 0.6) -> list[dict]:
    """Executa uma consulta DQL no Grail (execute + poll) e devolve os records."""
    base, _ = _cfg()
    token = _token()
    prazo = time.time() + _ORCAMENTO_DQL_S
    bearer = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    st, body = _http_leitura(f"{base}{QUERY_EXECUTE}", "POST", bearer,
                             json.dumps({"query": query, "requestTimeoutMilliseconds": _GRAIL_SEGURA_MS}).encode(),
                             prazo)
    if st not in (200, 202):
        raise ToolError(f"DQL execute falhou ({st}): {body[:250]}")
    d = json.loads(body)
    if d.get("state") == "SUCCEEDED":
        return d.get("result", {}).get("records", [])
    rt = urllib.parse.quote(d["requestToken"], safe="")
    for _ in range(poll_attempts):
        if time.time() >= prazo:
            break
        time.sleep(interval_s)
        pst, pbody = _http_leitura(f"{base}{QUERY_POLL}?request-token={rt}"
                                   f"&request-timeout-milliseconds={_GRAIL_SEGURA_MS}", "GET",
                                   {"Authorization": f"Bearer {token}"}, None, prazo)
        pd = json.loads(pbody)
        state = pd.get("state")
        if state == "SUCCEEDED":
            return pd.get("result", {}).get("records", [])
        if state not in ("RUNNING", "NOT_STARTED"):
            raise ToolError(f"DQL poll estado inesperado: {pbody[:250]}")
    raise ToolError("DQL: timeout no poll.")


def list_problems(hours: int = 168, limit: int = 20) -> list[dict]:
    """Lista problems (Davis) das últimas N horas."""
    return dql(f"fetch dt.davis.problems, from:now()-{hours}h | sort event.start desc | limit {limit}")


def get_problem(display_id: str, lookback_days: int | None = None) -> dict | None:
    """Busca um problem específico pelo display_id (ex.: P-1000002).

    lookback_days controla a janela de varredura (default = depth.lookback_days do alerts.yaml).
    Encurtar a janela deixa a query bem mais rápida no Grail."""
    if lookback_days is None:
        lookback_days = get_config().alerts.depth.lookback_days
    recs = dql(
        f'fetch dt.davis.problems, from:now()-{lookback_days}d '
        f'| filter display_id == "{display_id}" | limit 1'
    )
    return recs[0] if recs else None


def run_workflow(workflow_id: str, params: dict) -> None:
    """Dispara um workflow do Dynatrace on-demand (Automation API) passando `params`.

    Usado na ENTREGA: o workflow tem um nó send-email que templa {{ execution().params.* }}.
    Requer `automation:workflows:run` -- que é ESCRITA, e por isso usa a credencial do TIME
    (`_token_entrega`) e não a do cliente. Ver o cabeçalho do módulo."""
    base, _ = _cfg()
    token = _token_entrega()
    url = f"{base}/platform/automation/v1/workflows/{workflow_id}/run"
    st, body = _http(
        url, "POST",
        {"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        json.dumps({"params": params}).encode(),
    )
    if st not in (200, 201, 202):
        raise ToolError(f"Falha ao rodar workflow {workflow_id} ({st}): {body[:200]}")


# --- Enriquecimento / investigação das entidades afetadas --------------------- #
# Tudo aqui degrada graciosamente (via _safe_dql): se faltar escopo ou a DQL falhar,
# retorna [] / {} e o diagnóstico segue com o que tiver.
# `timeframe` = fragmento DQL pronto de janela, ex.: 'from:"...", to:"..."' ou 'from:now()-2h'.
# DQLs validadas ao vivo no tenant (golden signals de serviço + logs de ERRO por janela).

def _entity_filter(entity_ids: list[str], field: str) -> str:
    """Monta um filtro DQL 'in(<field>, array("id1","id2",...))' (até 10 ids)."""
    ids = ", ".join(f'"{e}"' for e in entity_ids[:10])
    return f"in({field}, array({ids}))"


def _safe_dql(query: str) -> list[dict]:
    """Executa DQL tolerando falha (ex.: falta de escopo) — devolve [] em vez de quebrar o fluxo."""
    try:
        return dql(query)
    except ToolError as exc:
        # Não interrompe o diagnóstico; apenas segue sem essa coleta.
        import logging
        logging.getLogger(__name__).warning("coleta indisponível (%s): %s", query[:60], exc)
        return []


def _consulta_da_regua(estrito: bool):
    """`dql` (levanta) ou `_safe_dql` (engole), para os coletores que a RÉGUA lê.

    POR QUE NÃO ENGOLIR ALI. `_safe_dql` devolve [] na falha, e o coletor devolve {} -- que a
    coleta registra como "vazio", igual a "rodou e não havia dado". Para a régua os dois são
    opostos: sem dado, "sem_volumetria"; coleta caída, o nível sairia calculado sobre o que sobrou
    (basal 0 desliga as regras 2, 3 e 5 a 8) e o filtro do Teams o derrubaria. Levantando, a
    coleta marca `erro`/`timeout` e `_avaliar_criticidade_com_motivo` devolve None com o motivo,
    que PASSA no filtro. O padrão continua `_safe_dql`: o subagente de investigação chama os
    mesmos coletores como tools e conta com {} na falha."""
    return dql if estrito else _safe_dql


def _summarize_series(values: Any) -> dict | None:
    """Resume uma série (timeseries) em min/max/avg/last — evita despejar centenas de pontos no LLM."""
    nums = [v for v in (values or []) if isinstance(v, (int, float))]
    if not nums:
        return None
    return {
        "min": round(min(nums), 2), "max": round(max(nums), 2),
        "avg": round(sum(nums) / len(nums), 2), "last": round(nums[-1], 2),
        "sum": round(sum(nums), 2), "points": len(nums),
    }


# A metrica que disparou um CUSTOM_ALERT sai do texto PADRAO do metric event do Dynatrace:
# "The <metrica> value was above normal behavior." A classe de caracteres e restritiva de
# proposito: o nome vai para dentro de uma DQL, e aceitar qualquer coisa aqui seria injecao.
_METRICA_NA_DESCRICAO = re.compile(r"\bthe\s+([A-Za-z0-9_.:\-]{3,80}?)\s+value\s+was\b", re.I)


def metrica_do_alerta(descricao: str) -> str:
    """Nome da metrica citada no `event.description` de um alerta custom. "" quando nao houver.

    POR QUE assim, e nao lendo a regra do alerta: o `dt.davis.events` de um CUSTOM_ALERT tem
    dezenas de campos e NENHUM carrega a consulta ou o limiar -- so o `event.description`.
    O `dt.settings.object_id` aponta para o objeto de configuracao
    (`builtin:anomaly-detection.metric-events`), mas `/api/v2/settings/objects/{id}` responde 404
    mesmo com o id escapado. Sobra a descricao, e ela basta: com o nome da metrica a SERIE e
    consultavel, que e o que realmente interessa.
    """
    m = _METRICA_NA_DESCRICAO.search(descricao or "")
    return m.group(1) if m else ""


def fetch_serie_do_alerta(descricao: str, timeframe: str = "from:now()-2h") -> dict:
    """A CURVA que disparou o alerta custom, na janela do incidente.

    Sem isto o agente le so o TITULO ("Lag replication - Acima de 900") e nao sabe se a metrica
    subiu num degrau ou se oscila nessa faixa ha dias -- que e a diferenca entre incidente e
    limiar mal calibrado. E CUSTOM_ALERT e uma fatia grande do trafego em alguns tenants.
    """
    metrica = metrica_do_alerta(descricao)
    if not metrica:
        return {}
    recs = _safe_dql("timeseries v = avg(`%s`), %s" % (metrica, timeframe))
    if not recs:
        return {}
    resumo = _summarize_series((recs[0] or {}).get("v"))
    if not resumo:
        return {}
    return {"metrica": metrica, "janela": timeframe, **resumo}


_LOG_FIELDS = ("timestamp, loglevel, status, content, azure.resource.name, "
               "k8s.namespace.name, k8s.pod.name, log.source, dt.source_entity")
_LOG_LEVEL_FILTER = ('loglevel == "ERROR" or status == "ERROR" '
                     'or loglevel == "SEVERE" or loglevel == "FATAL"')


def _log_signature(rec: dict) -> str:
    """Assinatura de um log (origem + início do conteúdo) p/ deduplicar o fallback global."""
    src = (rec.get("azure.resource.name") or rec.get("dt.source_entity")
           or rec.get("log.source") or "")
    content = (rec.get("content") or "")[:80]
    return f"{src}|{content}"


def _dedupe_logs(recs: list[dict], limit: int) -> list[dict]:
    """Deduplica por assinatura e marca como 'ambiente'. Impede que UM workflow ruidoso
    (ex.: um workflow de OCR) domine a coleta global e contamine todo alerta."""
    seen: set[str] = set()
    out: list[dict] = []
    for r in recs:
        sig = _log_signature(r)
        if sig in seen:
            continue
        seen.add(sig)
        out.append({**r, "_escopo": "ambiente (não escopado à entidade afetada)"})
        if len(out) >= limit:
            break
    return out


def fetch_error_logs(timeframe: str = "from:now()-2h", limit: int = 25, *,
                     namespace: str | None = None,
                     entity_ids: list[str] | None = None) -> list[dict]:
    """Logs de ERRO da janela, ESCOPADOS à entidade afetada (corrige a contaminação global do OCR).

    Em alguns tenants os serviços/apps NÃO logam ERROR no Grail — só há logs de nuvem Azure (ex.:
    um workflow de OCR). Sem escopo, esse ruído dominava a coleta de QUALQUER alerta.
    Ordem de escopo:
      1. `namespace` (k8s do problem) -> filter k8s.namespace.name (traz logs de app do namespace; se
         o serviço não loga ERROR, retorna [] em vez de ruído alheio);
      2. `entity_ids` (entidades afetadas) -> filter in(dt.source_entity, ...) (cobre recursos Azure);
      3. sem escopo -> fallback GLOBAL deduplicado por assinatura (nenhuma assinatura domina), marcado
         como 'ambiente'.
    Requer storage:logs:read. Chamada sem os kwargs mantém compatibilidade (cai no fallback)."""
    base = f"fetch logs, {timeframe} | filter {_LOG_LEVEL_FILTER}"
    if namespace:
        return _safe_dql(f'{base} | filter k8s.namespace.name == "{namespace}" '
                         f"| sort timestamp desc | limit {limit} | fields {_LOG_FIELDS}")
    if entity_ids:
        filt = _entity_filter(entity_ids, "dt.source_entity")
        return _safe_dql(f"{base} | filter {filt} "
                         f"| sort timestamp desc | limit {limit} | fields {_LOG_FIELDS}")
    recs = _safe_dql(f"{base} | sort timestamp desc | limit {max(limit * 4, 80)} "
                     f"| fields {_LOG_FIELDS}")
    return _dedupe_logs(recs, limit)


def fetch_events(entity_ids: list[str], timeframe: str = "from:now()-2h", limit: int = 50) -> list[dict]:
    """Eventos (Davis) das entidades afetadas na janela. Requer storage:events:read."""
    if not entity_ids:
        return []
    filt = _entity_filter(entity_ids, "dt.entity")
    return _safe_dql(
        f"fetch dt.davis.events, {timeframe} | filter {filt} | sort timestamp desc | limit {limit}"
    )


def fetch_spans(entity_ids: list[str], timeframe: str = "from:now()-2h", limit: int = 50) -> list[dict]:
    """Spans/traces das entidades afetadas na janela. Requer storage:spans:read."""
    if not entity_ids:
        return []
    filt = _entity_filter(entity_ids, "dt.entity.service")
    return _safe_dql(
        f"fetch spans, {timeframe} | filter {filt} | sort start_time desc | limit {limit} "
        f"| fields start_time, duration, span.name, request.is_failed, dt.entity.service"
    )


def fetch_service_health(service_ids: list[str], timeframe: str = "from:now()-2h", *,
                         estrito: bool = False) -> dict:
    """Golden signals do(s) serviço(s) afetado(s) na janela: falhas, tempo de resposta, requisições.
    Devolve resumo {métrica: {min,max,avg,last}}. Requer storage:metrics:read.

    `estrito=True` (o que a coleta da RÉGUA usa): falha de DQL LEVANTA, em vez de virar {}. Ver
    _consulta_da_regua."""
    if not service_ids:
        return {}
    filt = _entity_filter(service_ids, "dt.entity.service")
    recs = _consulta_da_regua(estrito)(
        "timeseries { "
        "failures=sum(dt.service.request.failure_count), "
        "response_time=avg(dt.service.request.response_time), "
        "requests=sum(dt.service.request.count) "
        f"}}, {timeframe}, filter:{{ {filt} }}"
    )
    if not recs:
        return {}
    r = recs[0]
    return {k: s for k in ("failures", "response_time", "requests") if (s := _summarize_series(r.get(k)))}


# Prefixo do id -> dimensao pela qual as metricas daquela entidade sao filtradas. O Dynatrace
# nomeia a dimensao a partir do TIPO, e o tipo esta no proprio id.
_DIMENSAO_POR_PREFIXO = {
    "CUSTOM_DEVICE-": "dt.entity.custom_device",
    "AZURE_VM-": "dt.entity.azure_vm",
    "CLOUD_APPLICATION-": "dt.entity.cloud_application",
    "PROCESS_GROUP_INSTANCE-": "dt.entity.process_group_instance",
    "SERVICE-": "dt.entity.service",
    "HOST-": "dt.entity.host",
}
_MAX_METRICAS = 6          # o contexto do LLM tem orcamento; 6 series ja descrevem o recurso


def _dimensao(entity_id: str) -> str:
    for pref, dim in _DIMENSAO_POR_PREFIXO.items():
        if entity_id.startswith(pref):
            return dim
    return ""


def fetch_entity_metrics(entity_ids: list[str], timeframe: str = "from:now()-2h") -> dict:
    """Metricas da PROPRIA entidade afetada, DESCOBERTAS em vez de cravadas. {} se nao houver.

    POR QUE EXISTE: os coletores deste modulo filtram por `SERVICE-*` ou `HOST-*`. Um alerta
    cujo afetado e um recurso de NUVEM (`CUSTOM_DEVICE-*`: App Service, plano, APIM, conta
    de Cognitive Services) nao casa em nenhum deles -- sem spans, sem excecao, sem pod. O
    diagnostico saia com 1 sinal e o card parecia defeito do agente.

    Exemplo: num alerta "Azure App Service memory percentage", com um App Service plan como
    afetado (`CUSTOM_DEVICE-...`), havia CINCO metricas com dado -- memorypercentage (a do
    proprio alerta!), cpupercentage, bytesreceived, bytessent, diskqueuelength -- e nenhuma
    era coletada.

    POR QUE DESCOBRIR E NAO CRAVAR: a chave depende do provedor e do tipo de recurso
    (`cloud.azure.microsoft_web.serverfarms.*`, `...microsoft_apimanagement.service.*`,
    `...microsoft_cognitiveservices.accounts.*`). Cravar uma lista serviria a um recurso e
    falharia calada nos outros. Aqui perguntamos ao
    Dynatrace QUAIS metricas aquela entidade tem, e resumimos as que ele responder.

    Requer storage:metrics:read.
    """
    if not entity_ids:
        return {}
    por_dim: dict[str, list[str]] = {}
    for eid in entity_ids:
        if dim := _dimensao(eid):
            por_dim.setdefault(dim, []).append(eid)
    if not por_dim:
        return {}

    out: dict = {}
    for dim, ids in por_dim.items():
        filt = _entity_filter(ids, dim)
        # 1) QUAIS metricas esta entidade tem com dado na janela
        chaves = _safe_dql(
            f"fetch metric.series, {timeframe} | filter {filt} "
            "| summarize amostras = count(), by:{metric.key} | sort amostras desc "
            f"| limit {_MAX_METRICAS}"
        )
        for reg in (chaves or []):
            chave = reg.get("metric.key")
            if not chave:
                continue
            # 2) resumo da serie (mesmo formato de service_health/host_health)
            recs = _safe_dql(f"timeseries v = avg({chave}), {timeframe}, filter:{{ {filt} }}")
            if not recs:
                continue
            if resumo := _summarize_series((recs[0] or {}).get("v")):
                # nome curto para o card/LLM; a chave inteira fica no valor, para rastreio
                curto = chave.rsplit(".", 1)[-1]
                out[curto] = {**resumo, "metric": chave}
    return out


def fetch_host_health(host_ids: list[str], timeframe: str = "from:now()-2h") -> dict:
    """Saúde de infra do(s) host(s) afetado(s): CPU e memória (%). Resumo min/max/avg/last.
    Requer storage:metrics:read."""
    if not host_ids:
        return {}
    filt = _entity_filter(host_ids, "dt.entity.host")
    recs = _safe_dql(
        "timeseries { cpu=avg(dt.host.cpu.usage), memory=avg(dt.host.memory.usage) "
        f"}}, {timeframe}, filter:{{ {filt} }}"
    )
    if not recs:
        return {}
    r = recs[0]
    return {k: s for k in ("cpu", "memory") if (s := _summarize_series(r.get(k)))}


def fetch_span_breakdown(service_ids: list[str], timeframe: str = "from:now()-2h", limit: int = 10) -> list[dict]:
    """Breakdown por endpoint/operação do(s) serviço(s): p50/p90/máx de duração, volume e % de falha
    por `span.name`. Responde 'QUAL endpoint/operação está lento' (ex.: /token do Keycloak) — o próprio
    agente faz o que antes pedia pra pessoa 'ver o service flow/purepaths'. Requer storage:spans:read."""
    if not service_ids:
        return []
    filt = _entity_filter(service_ids, "dt.entity.service")
    return _safe_dql(
        f"fetch spans, {timeframe} | filter {filt} "
        "| summarize count = count(), "
        "failures = countIf(request.is_failed == true), "
        "p50 = percentile(duration, 50), p90 = percentile(duration, 90), max_duration = max(duration), "
        "by: { span.name } "
        f"| sort p90 desc | limit {limit}"
    )


# --- Passos 3-5-7: falhas por span (exception/stacktrace/trace) e baseline ---------------- #
# Neste tenant os apps não logam ERROR no Grail e não dá p/ filtrar spans por trace.id literal;
# então a evidência de erro real vem dos SPANS que falharam (request.is_failed==true).

_FAIL_FIELDS = ("trace.id, span.name, endpoint.name, url.path, http.request.method, "
                "http.response.status_code, duration, code.namespace, code.function, "
                "request.is_root_span, server.address, dt.service.name")


def fetch_failing_requests(service_ids: list[str], timeframe: str = "from:now()-2h",
                           limit: int = 8) -> list[dict]:
    """Requisições que FALHARAM no(s) serviço(s) afetado(s) — a evidência de erro real (Passo 5).
    Cada item traz trace.id (p/ REPORTAR quais foram analisados), endpoint (url.path/endpoint.name),
    status HTTP, duração, code.namespace/function e o destino downstream (server.address). Substitui
    o 'walk por trace.id' (indisponível neste tenant Grail). Requer storage:spans:read."""
    if not service_ids:
        return []
    filt = _entity_filter(service_ids, "dt.entity.service")
    return _safe_dql(
        f"fetch spans, {timeframe} | filter {filt} and request.is_failed == true "
        f"| sort start_time desc | limit {limit} | fields {_FAIL_FIELDS}"
    )


# Exceções que são PROPAGAÇÃO (framework), não a causa: ao escolher "a exceção de onde veio a falha",
# despriorizamos estas e preferimos a causa real (NPE/PSQLException/negócio/driver). Heurística —
# o tenant não deixa filtrar spans por trace.id, então não dá p/ caminhar o trace até a origem.
EXCEPTION_WRAPPERS = (
    "OncePerRequestFilter", "MappableException", "RestException", "ThrowableWrapper", "FeignException",
    "HttpServletResponse", "UndeclaredThrowableException", "InvocationTargetException",
    "ExecutionException", "CompletionException", "ServletException", "NestedServletException",
)


def is_wrapper_exception(exc_type: str | None) -> bool:
    """True se o tipo da exceção é um 'wrapper' de framework (propagação), não a causa-raiz."""
    t = exc_type or ""
    return any(w in t for w in EXCEPTION_WRAPPERS)


def _root_cause_from_stack(call_stack: str | None) -> str:
    """Extrai a causa-raiz do stacktrace: a ÚLTIMA linha 'Caused by:' (a exceção mais profunda da cadeia)."""
    if not call_stack:
        return ""
    caused = [ln.strip() for ln in call_stack.split("\n") if ln.strip().startswith("Caused by:")]
    return caused[-1].replace("Caused by:", "").strip() if caused else ""


def fetch_custom_alert_definicao(event_name: str, timeframe: str = "from:now()-2h", *,
                                 estrito: bool = False) -> dict:
    """O que da para MEDIR num CUSTOM_ALERT de escopo ambiente -- que hoje sai `nao_avaliada`.

    POR QUE ESTE COLETOR EXISTE. Num tenant, a maioria dos CUSTOM_ALERT era o MESMO alerta de
    timeout de um motor de decisao, e quase todos nao tocam entidade nenhuma alem do ambiente.
    Sem SERVICE nao ha `service_health`, e `_avaliar_criticidade` devolve None antes de chegar
    na regua. Resultado: o alerta que mais vira incidente no tenant e justamente o que a regua
    nao avalia.

    E ELES NAO SAO OPACOS. O registro em `dt.davis.events` -- nao em `dt.davis.problems`, que
    e onde o RCA ja olhava -- carrega:

      dt.query           a DQL INTEIRA que define o alerta, re-executavel
      event.description  o limiar em texto, ex.: "... > 5% com volume >= 20 req/min"

    Nesse alerta a DQL e sobre `bizevents`: conta eventos de inicio de simulacao contra eventos
    de timeout no namespace do cliente. Ou seja, o volume e de NEGOCIO (simulacoes/min), nao
    requisicao HTTP -- que e o eixo mais forte que a regua tem.

    O `fieldsRemove` FINAL e removido de proposito: a consulta do alerta descarta as duas
    contagens e devolve so a porcentagem, e sem as contagens nao ha volumetria para a regua.
    Tiramos apenas essa ultima projecao; o resto da consulta do alerta fica intacto.

    LEITURA DA FORMULA, e nao inferencia pelos valores. A DQL de cada alerta usa nomes de campo
    proprios, mas ela DECLARA a conta:

        porcentagem = if(simulacoes[] >= 20, 100.0 * timeouts[] / simulacoes[], else: 0.0)

    Numerador, denominador e o piso de volume estao escritos ali. Ler isso e determinista.
    Tentei antes deduzir dos numeros qual serie era volume e qual era erro -- por tamanho da
    soma, e depois conferindo a porcentagem -- e falhou de tres jeitos: a serie de porcentagem
    soma mais que a de erros; media de porcentagem so bate com taxa agregada se o volume for
    uniforme; e o teste fraco aceitava permutacao errada, produzindo taxas acima de 100%. O
    problema e mal-posto: os valores nao identificam o papel do campo.

    O piso do proprio alerta (`simulacoes[] >= 20`) e respeitado: intervalo abaixo dele nao
    conta para o alerta e nao deve contar para a regua.

    Sem formula reconhecivel, ou sem limiar em % no texto (o do dono ou o do template do Davis, ver
    _limiar_pct), devolve {} -- "nao mensuravel" e uma resposta legitima, e melhor que um numero
    adivinhado virando nivel de criticidade no card.

    Devolve {volume, erros, taxa_pct, limiar_pct, limiar_fonte, descricao, consulta} ou {}.
    """
    if not event_name:
        return {}
    esc = event_name.replace('"', '\\"')
    consulta_regua = _consulta_da_regua(estrito)
    defs = consulta_regua(f'fetch dt.davis.events, from:now()-2d '
                     f'| filter event.name == "{esc}" '
                     f'| fields dt.query, event.description | limit 1')
    if not defs:
        return {}
    consulta = str(defs[0].get("dt.query") or "").strip()
    descricao = str(defs[0].get("event.description") or "").strip()
    if not consulta:
        return {}

    # A FORMULA, lida da propria DQL do alerta -- nao deduzida dos valores. O alerta escreve
    # `100.0 * timeouts[] / simulacoes[]`, entao numerador e denominador estao nomeados ali.
    # Vem ANTES do limiar porque o limiar do template do Davis so se le com ela (ver _limiar_pct).
    formula = re.search(r"100(?:\.0+)?\s*\*\s*(\w+)\s*\[\]\s*/\s*(\w+)\s*\[\]", consulta)
    if not formula:
        return {}
    k_num, k_den = formula.group(1), formula.group(2)

    # limiar declarado. Sem ele nao ha basal, e sem basal a regra 4 trataria qualquer taxa como
    # desvio -- exatamente o defeito do alerta cronico que ja consertamos.
    lido = _limiar_pct(descricao, consulta, k_num, k_den)
    if lido is None:
        return {}
    limiar, fonte = lido

    q = re.sub(r"\n\s*\|\s*fieldsRemove[^\n]*", "", consulta)
    if "from:" not in q and "from :" not in q:
        q = q.replace("fetch bizevents", f"fetch bizevents, {timeframe}", 1)
    linhas = consulta_regua(q)
    if not linhas:
        return {}

    linha = linhas[0]
    den = [n for n in (linha.get(k_den) or []) if isinstance(n, (int, float))]
    num = [n for n in (linha.get(k_num) or []) if isinstance(n, (int, float))]
    if not den or not num:
        return {}
    # PISO DE VOLUME do proprio alerta (`simulacoes[] >= 20`): intervalo abaixo dele nao conta
    # para o alerta, e nao deve contar para a regua. Sem piso declarado, vale tudo.
    piso = 0
    mp = re.search(r"\b" + re.escape(k_den) + r"\s*\[\]\s*>=\s*(\d+)", q)
    if mp:
        piso = int(mp.group(1))
    pares = [(d, n) for d, n in zip(den, num) if d >= piso and d > 0]
    if not pares:
        return {}
    volume = sum(d for d, _ in pares)
    erros = sum(n for _, n in pares)
    if volume <= 0:
        return {}
    taxa = 100.0 * erros / volume
    return {"volume": int(volume), "erros": int(erros), "taxa_pct": round(taxa, 3),
            "limiar_pct": limiar, "limiar_fonte": fonte,
            "descricao": descricao[:300], "consulta": q[:800]}


def _limiar_pct(descricao: str, consulta: str, k_num: str, k_den: str) -> "tuple[float, str] | None":
    """O limiar do alerta, em %, e de onde ele saiu. Dois formatos, os dois LIDOS do texto:

      "descricao"       o que o dono do alerta escreveu: "... > 5% com volume >= 20 req/min".
      "template_davis"  o texto que o detector de anomalia do Davis gera quando o dono nao
                        escreveu nada: "... were above the threshold of 2." -- SEM unidade.

    POR QUE O SEGUNDO. Ha alertas custom com SO o texto do template do Davis (o dono nunca
    escreveu descricao). Lendo so o "> X%", o coletor devolvia {} para todos eles -- sempre
    `vazio`, nunca `ok` -- e a regua dava `nao_avaliada` a um alerta que ela sabia medir.

    O numero do template so e PORCENTAGEM quando a serie que o detector analisa e a da formula.
    O detector analisa o que a DQL devolve; quando o `fieldsRemove` final tira o numerador E o
    denominador, sobra so a porcentagem. Sem isso -- uma contagem pura (limiar sobre count() de
    spans), ou um fieldsRemove que deixa uma contagem viva -- o numero nao e %, e devolve None: "nao mensuravel" e melhor que um limiar
    na unidade errada virando nivel no card. "below the threshold" tambem fica de fora: a regua
    mede taxa de falha acima do basal, nao queda.
    """
    m = re.search(r">\s*=?\s*([\d]+(?:[.,][\d]+)?)\s*%", descricao)
    if m:
        return float(m.group(1).replace(",", ".")), "descricao"
    m = re.search(r"\babove the threshold of\s+(\d+(?:\.\d+)?)", descricao)
    rem = re.search(r"\|\s*fieldsRemove\s+([^\n|]+?)\s*$", consulta)
    if not m or not rem:
        return None
    removidos = {c.strip() for c in rem.group(1).split(",")}
    if not {k_num, k_den} <= removidos:
        return None
    return float(m.group(1)), "template_davis"


def fetch_recurrence(event_name: str, entity_ids: list[str] | None = None, days: int = 30) -> dict:
    """VOLUME DE RECORRÊNCIA: quantas vezes ESTE mesmo alerta (event.name) já abriu nos
    últimos N dias — escopado à(s) entidade(s) afetada(s) quando houver (senão global). Responde 'é crônico
    ou pontual?'. Lê dt.davis.problems (1 linha por problem). Devolve {count, days, scoped}."""
    if not event_name:
        return {}
    esc = event_name.replace('"', '\\"')
    ids = [i for i in (entity_ids or []) if i][:5]
    scope = ""
    if ids:  # 'in(needle, array)': problems que tocaram QUALQUER uma das entidades afetadas atuais
        scope = "| filter (" + " or ".join(f'in("{i}", affected_entity_ids)' for i in ids) + ") "
    rows = _safe_dql(f'fetch dt.davis.problems, from:now()-{days}d '
                     f'| filter event.name == "{esc}" {scope}| summarize c = count()')
    try:
        n = int(rows[0]["c"]) if rows and rows[0].get("c") is not None else 0
    except (TypeError, ValueError):
        n = 0
    return {"count": n, "days": days, "scoped": bool(ids)}


def fetch_recurrence_series(event_name: str, entity_ids: list[str] | None = None,
                            days: int = 7) -> list[dict]:
    """Série DIÁRIA de recorrência (p/ o gráfico de barras do card): quantas vezes o alerta abriu por dia nos
    últimos N dias, mesma assinatura de fetch_recurrence (event.name + entidade afetada). Usa makeTimeseries
    p/ vetor de tamanho fixo (dias sem problem = 0) + rótulo de data por dia. Devolve [{day:'dd/mm', count:int}]."""
    if not event_name:
        return []
    esc = event_name.replace('"', '\\"')
    ids = [i for i in (entity_ids or []) if i][:5]
    scope = ""
    if ids:
        scope = "| filter (" + " or ".join(f'in("{i}", affected_entity_ids)' for i in ids) + ") "
    rows = _safe_dql(f'fetch dt.davis.problems, from:now()-{days}d '
                     f'| filter event.name == "{esc}" {scope}'
                     f'| makeTimeseries c = count(), interval: 1d')
    if not rows:
        return []
    row = rows[0]
    arr = row.get("c")
    if not isinstance(arr, list):
        return []
    tf = row.get("timeframe") if isinstance(row.get("timeframe"), dict) else {}
    base = None
    try:
        base = datetime.fromisoformat(str(tf.get("start"))[:19])       # início do 1º bucket
    except (TypeError, ValueError):
        base = None
    try:
        step = timedelta(seconds=int(row.get("interval") or 86400000000000) / 1e9)  # ns -> timedelta (1d)
    except (TypeError, ValueError):
        step = timedelta(days=1)
    out: list[dict] = []
    for i, v in enumerate(arr):
        try:
            count = int(v) if v is not None else 0
        except (TypeError, ValueError):
            count = 0
        day = (base + i * step).strftime("%d/%m") if base else ""
        out.append({"day": day, "count": count})

    # O ALERTA QUE ESTAMOS DIAGNOSTICANDO É UMA OCORRÊNCIA DE HOJE. O agregado do Grail pode
    # ainda não conhecê-lo: esta função é chamada segundos após o problem abrir.
    #
    # Já aconteceu: o card montado minutos depois de o problem abrir trouxe o último bucket 0 --
    # o agregado atrasado. A mesma DQL, rodada quase uma hora depois, devolvia 1. O card saiu
    # dizendo "ATIVO HÁ 6min" ao lado de "0 ocorrências hoje", e o total da semana a menos.
    #
    # A ocorrência atual é FATO, não estimativa -- estamos processando o webhook dela. Então o
    # último bucket (hoje, no fuso do timeframe da própria query) é no mínimo 1.
    #
    # CONTRATO DE QUEM CHAMA: `event_name` e `entity_ids` são os do problem em diagnóstico,
    # ou seja, ele pertence a esta série por construção. Chamar isto para uma assinatura
    # ARBITRÁRIA passaria a inventar uma ocorrência -- não faça.
    if out:
        out[-1]["count"] = max(out[-1]["count"], 1)
    return out


# Namespaces de infra/plataforma — não são "o app afetado". Prefixos (kube-/castai/aks-/cattle-) +
# a lista exata abaixo.
_INFRA_NS_PREFIXES = ("kube-", "castai", "aks-", "cattle-")
_INFRA_NS_EXACT = frozenset({
    "dynatrace", "gatekeeper-system", "ingress-nginx", "keda", "monitoring",
    "dashboard", "calico-system", "tigera-operator", "cert-manager",
})


def _is_infra_namespace(ns: object) -> bool:
    """True se o namespace é de infra/plataforma (não é o app afetado)."""
    n = str(ns or "")
    return bool(n) and (n in _INFRA_NS_EXACT or n.startswith(_INFRA_NS_PREFIXES))


# Filtro de HIGIENE p/ queries smartscape/deploy: fora clusters de DR e namespaces de staging (evita
# correlacionar deploy de DR/stg ao alerta de produção).
_SMARTSCAPE_HYGIENE = (
    '(isNull(k8s.cluster.name) or not (endsWith(toString(k8s.cluster.name), "-dr") '
    'or endsWith(toString(k8s.cluster.name), "-DR"))) '
    'and (isNull(k8s.namespace.name) or not contains(toString(k8s.namespace.name), "stg"))'
)

# NO K8S_REPLICASET, `k8s.workload.name` É O NOME DO PRÓPRIO REPLICASET, não o do Deployment.
# Em todos os ReplicaSets conferidos, `k8s.workload.name == name` (ex.: `sales-graphql-app-588974b5c9`);
# o Deployment está em `ownerReferences[0].name`. Filtrar por `k8s.workload.name == "<deployment>"`
# devolvia ZERO -- e por isso `recent_deploys` nunca saía `ok` e o veredito de deploy e o "o que
# mudou" do card ficavam vazios.
#
# O filtro certo é pelo DONO, em dois passos: `startsWith(name, "<wl>-")` corta barato no
# smartscape (o RS se chama `<deployment>-<hash>`), e o `owner == "<wl>"` depois do parse descarta
# o vizinho de prefixo (`shop-graphql-app` x `shop-graphql-app-v2`).
_NOME_K8S = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_DONO_DO_RS = "toString(obj[`metadata`][`ownerReferences`][0][`name`])"
_IMAGEM_DO_RS = "toString(obj[`spec`][`template`][`spec`][`containers`][0][`image`])"


def _workloads_seguros(workloads: list[str] | None) -> list[str]:
    """Nome de workload vai interpolado na DQL: só passa o que parece nome de objeto k8s."""
    return [w for w in dict.fromkeys(workloads or []) if w and _NOME_K8S.match(w)]


def nome_da_imagem(imagem: str | None) -> str:
    """`registro/caminho/<nome>:<tag>` (ou `@sha256:...`) -> `<nome>`.

    Na maioria dos Deployments esse nome É o do repositório de código no ADO
    (`registry.example.com/my-org/ret/orig/acme.cross.bff.graphql.app:3.61.2`)."""
    s = str(imagem or "").strip()
    if not s or s == "None":
        return ""
    s = s.split("@", 1)[0].rsplit("/", 1)[-1]
    return s.split(":", 1)[0]


def fetch_service_k8s(service_ids: list[str], timeframe: str = "from:now()-2h",
                      limit: int = 20) -> list[dict]:
    """Resolve SERVICE → workload/namespace k8s lendo os spans (k8s.workload.name/k8s.namespace.name).
    Necessário porque o NOME da entidade SERVICE afetada (ex.: 'CheckoutPaymentApiController') NÃO é o nome do
    Deployment (ex.: 'shop-paymentpanel-app') — sem isso não dá p/ casar o deploy AO serviço afetado. Ignora
    namespaces de infra. Devolve [{workload, namespace, c}] ord. por volume. Requer storage:spans:read."""
    if not service_ids:
        return []
    filt = _entity_filter(service_ids, "dt.entity.service")
    rows = _safe_dql(
        f"fetch spans, {timeframe} | filter {filt} "
        "| fieldsAdd workload = k8s.workload.name, namespace = k8s.namespace.name "
        "| filter isNotNull(workload) "
        "| summarize c = count(), by: { workload, namespace } "
        f"| sort c desc | limit {limit}"
    )
    return [r for r in (rows or []) if not _is_infra_namespace(r.get("namespace"))]


# Ruído GENÉRICO (vocabulário de alerta), nunca nome de cliente: o produto é multi-cliente e um
# nome de cliente cravado aqui só filtra o cliente que estava na frente quando a lista foi escrita.
# O nome do cliente aparece MESMO no texto do alerta ("[<Cliente> PRD][Hikari] …") e é ruído para
# esta heurística — por isso cada tenant acrescenta o seu em HINT_STOPWORDS (lista por vírgula).
_HINT_STOP_BASE = frozenset({"error", "erro", "timeout", "problem", "problema", "spring", "wrap",
                             "prd", "hml", "com", "por", "the", "and"})


def _hint_stopwords() -> frozenset[str]:
    extra = os.environ.get("HINT_STOPWORDS", "")
    return _HINT_STOP_BASE | {w.strip().lower() for w in extra.split(",") if w.strip()}


def resolve_services_by_hint(name: str, description: str = "", timeframe: str = "from:now()-2h",
                             limit: int = 15) -> list[dict]:
    """Resolve um alerta SEM entidade concreta (CUSTOM_ALERT/ambiente) → serviços reais, lendo o NOME/DESCRIÇÃO.
    Alertas custom trazem o serviço no texto (ex.: '[RCA PRD][Hikari] … core-checkout app'); o
    evento bruto só aponta o ENVIRONMENT. Extrai tokens kebab-case (nomes de workload) e casa nos spans por
    `contains(k8s.workload.name, token)`. Devolve [{service, workload, namespace}] p/ alimentar coletores+deploys.
    Heurístico e best-effort (depende da convenção de nomenclatura). Requer storage:spans:read."""
    import re
    text = f"{name or ''} {description or ''}".lower()
    stop = _hint_stopwords()
    tokens = {t for t in re.findall(r"[a-z][a-z0-9]+(?:-[a-z0-9]+)+", text) if t not in stop}
    tokens = {t for t in tokens if len(t) >= 5}
    if not tokens:
        return []
    conds = " or ".join(f'contains(k8s.workload.name, "{t}")' for t in list(tokens)[:6])
    rows = _safe_dql(
        f"fetch spans, {timeframe} | filter ({conds}) and isNotNull(k8s.workload.name) "
        "| fieldsAdd service = dt.entity.service, workload = k8s.workload.name, namespace = k8s.namespace.name "
        "| summarize c = count(), by: { service, workload, namespace } | sort c desc "
        f"| limit {limit}"
    )
    return [r for r in (rows or [])
            if r.get("service") and not _is_infra_namespace(r.get("namespace"))]


def fetch_recent_deploys(namespaces: list[str], workloads: list[str] | None = None,
                         window_hours: int = 48, limit: int = 12) -> list[dict]:
    """Deploys recentes (versão nova de um workload) via smartscape K8S_REPLICASET.

    Deploy = **primeiro-visto** de uma (versão, pipeline adoIdentifier): `min(creationTimestamp)` sobre TODO o
    histórico de ReplicaSets retido, e SÓ ENTÃO filtra por recência. Isso evita o erro clássico de tratar um
    `rollout restart` como deploy: um restart cria um RS NOVO com a MESMA imagem/versão/pipeline, então seu
    creationTimestamp é recente — mas o `min` da (versão, pipeline) continua sendo o deploy original (antigo),
    que a recência descarta. Agrupar por `adoIdentifier` também separa rollback/redeploy da MESMA tag por
    OUTRA pipeline (ado diferente) como deploy distinto. ⚠️ NÃO filtrar `criado` ANTES do `min` (era o bug:
    cortava o primeiro-visto real e o restart dentro da janela virava 'deploy').

    Escopa por **namespace** do alerta E/OU por **workload afetado** (`k8s.workload.name`) — o filtro por
    workload cobre alertas SEM namespace k8s. Portável p/ qualquer tenant com k8s. Requer storage:entities:read.
    Devolve [{owner, ns, versao, deploy_em, imagem}] (owner = o Deployment DONO do ReplicaSet, de
    `ownerReferences` -- ver `_DONO_DO_RS`; `imagem` = a referência completa da imagem)."""
    ns = [n for n in (namespaces or []) if n]
    wl = _workloads_seguros(workloads)
    ns_conds = [f'k8s.namespace.name == "{n}"' for n in ns]
    # pré-filtro barato no smartscape (o RS é `<deployment>-<hash>`) + o DONO exato depois do parse
    pre = ns_conds + [f'startsWith(name, "{w}-")' for w in wl]   # workload cobre alerta sem namespace
    if not pre:
        return []
    pos = ns_conds + [f'owner == "{w}"' for w in wl]
    return _safe_dql(
        'smartscapeNodes "K8S_REPLICASET" '
        f"| filter ({' or '.join(pre)}) and {_SMARTSCAPE_HYGIENE} "   # fora DR/staging
        '| parse k8s.object, "JSON:obj" '
        f"| fieldsAdd owner = {_DONO_DO_RS}, ns = k8s.namespace.name "
        f"| filter ({' or '.join(pos)}) "
        f"| fieldsAdd img = {_IMAGEM_DO_RS} "
        '| fieldsAdd versao = arrayLast(splitString(img, ":")) '
        "| fieldsAdd criado = toTimestamp(toString(obj[`metadata`][`creationTimestamp`])) "
        "| fieldsAdd pipe = toString(obj[`spec`][`template`][`metadata`][`labels`][`devops/adoIdentifier`]) "
        "| summarize deploy_em = min(criado), imagem = takeAny(img), by: {owner, ns, versao, pipe} "  # primeiro-visto REAL
        f"| filter deploy_em > now()-{window_hours}h "   # recência no primeiro-visto (restart não é deploy)
        "| fields owner, ns, versao, deploy_em, imagem "
        f"| sort deploy_em desc | limit {limit}"
    )


def fetch_deploy_context(workloads: list[str], problem_start: "datetime | None" = None,
                         window_hours: int = 168, limit: int = 300) -> list[dict]:
    """ESTADO de deploy por workload — p/ a IA DECIDIR correlacionar o incidente com o deploy OU NÃO (não só
    quando há deploy recente). Para cada workload afetado/dependência devolve: versão em produção + DESDE
    quando (primeiro-visto REAL, mesmo antigo → idade), versão_anterior, `evento` classificado
    ('troca'=versão nova subiu dentro da janela = deploy genuíno / 'restart'=mesma versão, só recriou o RS /
    'estavel'=nada recente) e `gap_h` = horas entre o deploy e o início do problem (+ = deploy ANTES). Assim a
    IA afirma tanto 'deploy é a causa' quanto 'deploy improvável (versão estável há Nd / foi restart / subiu
    depois)'. Portável (smartscape k8s). Devolve [{workload, ns, versao, desde, idade_h, versao_anterior,
    evento, ultimo_rs, gap_h, imagem}], uma linha por (workload, namespace)."""
    wl = _workloads_seguros(workloads)
    if not wl:
        return []
    rows = _safe_dql(
        'smartscapeNodes "K8S_REPLICASET" '
        f"| filter ({' or '.join(f'startsWith(name, {chr(34)}{w}-{chr(34)})' for w in wl)}) "
        f"and {_SMARTSCAPE_HYGIENE} "
        '| parse k8s.object, "JSON:obj" '
        f"| fieldsAdd owner = {_DONO_DO_RS}, ns = k8s.namespace.name "
        f"| filter ({' or '.join(f'owner == {chr(34)}{w}{chr(34)}' for w in wl)}) "
        f"| fieldsAdd img = {_IMAGEM_DO_RS} "
        '| fieldsAdd versao = arrayLast(splitString(img, ":")) '
        "| fieldsAdd criado = toTimestamp(toString(obj[`metadata`][`creationTimestamp`])) "
        "| fieldsAdd pipe = toString(obj[`spec`][`template`][`metadata`][`labels`][`devops/adoIdentifier`]) "
        "| summarize first_seen = min(criado), last_seen = max(criado), imagem = takeAny(img), "
        "by: {owner, ns, versao, pipe} "
        f"| sort last_seen desc | limit {limit}"
    )
    if not rows:
        return []
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=window_hours)

    def _ts(v: object) -> "datetime | None":
        try:
            return datetime.fromisoformat(str(v)[:19]).replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            return None

    # Por (workload, NAMESPACE): o mesmo Deployment roda versões e imagens diferentes por namespace
    # (blue/green: uma versão em app, outra em app-green e, às vezes, imagem de OUTRO repo em
    # app-blue). Agrupado só pelo workload, a "versão atual" vinha da namespace com o RS mais
    # recente -- não da namespace do alerta.
    by_owner: dict[tuple[str, str], list[dict]] = {}
    for r in rows:
        by_owner.setdefault((str(r.get("owner") or ""), str(r.get("ns") or "")), []).append(r)

    out: list[dict] = []
    for (owner, _ns), grp in by_owner.items():
        grp = [g for g in grp if owner and _ts(g.get("last_seen"))]
        if not grp:
            continue
        grp.sort(key=lambda g: _ts(g["last_seen"]), reverse=True)  # type: ignore[arg-type]
        cur = grp[0]                                   # versão ATUAL = a com o RS mais recente
        desde, ultimo_rs = _ts(cur.get("first_seen")), _ts(cur.get("last_seen"))
        versao = cur.get("versao")
        cands = sorted((x for x in grp if x.get("versao") != versao and _ts(x.get("first_seen"))),
                       key=lambda x: _ts(x["first_seen"]), reverse=True)  # type: ignore[arg-type]
        prev = next((g for g in cands                   # versão ANTERIOR = outra versão, com o maior first_seen
                     if desde is None or _ts(g["first_seen"]) <= desde), None)
        if desde and desde >= cutoff:
            evento = "troca"           # versão nova dentro da janela = deploy genuíno recente
        elif ultimo_rs and ultimo_rs >= cutoff:
            evento = "restart"         # versão antiga + RS novo recente = restart/recriação (NÃO é deploy)
        else:
            evento = "estavel"         # nada recente
        idade_h = round((now - desde).total_seconds() / 3600.0, 1) if desde else None
        gap_h = round((problem_start - desde).total_seconds() / 3600.0, 1) if (desde and problem_start) else None
        out.append({"workload": owner, "ns": cur.get("ns"), "versao": versao,
                    "desde": cur.get("first_seen"), "idade_h": idade_h,
                    "versao_anterior": (prev or {}).get("versao"), "evento": evento,
                    "ultimo_rs": cur.get("last_seen"), "gap_h": gap_h,
                    "imagem": nome_da_imagem(cur.get("imagem")) or None})
    order = {"troca": 0, "restart": 1, "estavel": 2}    # troca primeiro (mais relevante p/ correlação)
    out.sort(key=lambda d: (order.get(str(d["evento"]), 3),
                            -(_ts(d.get("ultimo_rs")).timestamp() if _ts(d.get("ultimo_rs")) else 0)))
    return out


# Razões de evento Kubernetes que indicam FALHA/degradação (ignora ruído rotineiro: Pulled/Created/Started/
# Scheduled/Killing/Completed/SuccessfulCreate…). Cobre crashloop, OOM, probe (Unhealthy), scheduling, autoscaler.
_K8S_FAIL_REASONS = ("Unhealthy", "BackOff", "CrashLoopBackOff", "OOMKilling", "OOMKilled", "Evicted",
                     "FailedScheduling", "FailedMount", "FailedCreatePodSandBox", "FailedAttachVolume",
                     "FailedGetResourceMetric", "ScaledObjectCheckFailed", "FailedComputeMetricsReplicas",
                     "NodeNotReady", "ProbeWarning", "FailedKillPod")


def fetch_k8s_events(namespaces: list[str], workloads: list[str] | None = None,
                     timeframe: str = "from:now()-2h", limit: int = 10) -> list[dict]:
    """Eventos KUBERNETES de FALHA (dt.davis.events) do workload/namespace afetado: crashloop, OOMKilled,
    probe (Unhealthy), FailedScheduling, autoscaler. Classe de sinal que faltava p/ restart/resource/
    availability. Escopa por ns/workload + fora DR. Devolve [{reason, objeto, count, mensagem}]."""
    ns = [n for n in (namespaces or []) if n]
    wl = [w for w in (workloads or []) if w]
    if not ns and not wl:
        return []
    scope = " or ".join([f'k8s.namespace.name == "{n}"' for n in ns]
                        + [f'k8s.workload.name == "{w}"' for w in wl]
                        + [f'k8s.deployment.name == "{w}"' for w in wl])
    reasons = ", ".join(f'"{r}"' for r in _K8S_FAIL_REASONS)
    return _safe_dql(
        f"fetch dt.davis.events, {timeframe} "
        f"| filter in(dt.kubernetes.event.reason, {reasons}) and ({scope}) and {_SMARTSCAPE_HYGIENE} "
        "| summarize count = count(), mensagem = takeFirst(dt.kubernetes.event.message), "
        "by: { reason = dt.kubernetes.event.reason, "
        "objeto = toString(dt.kubernetes.event.involved_object.name) } "
        f"| sort count desc | limit {limit}"
    )


def fetch_downstream_targets(service_ids: list[str], timeframe: str = "from:now()-2h",
                             limit: int = 3) -> list[dict]:
    """TRAVESSIA DOWNSTREAM: dos spans que FALHARAM no serviço afetado, quais destinos (server.address) e com
    que status HTTP; p/ o TOP destino, resolve o(s) serviço(s) CALLEE (spans onde ele é o server) e traz a
    EXCEÇÃO REAL dele — aponta se a causa raiz está no downstream (ex.: core-checkout → gw-kong → PSQL).
    Requer storage:spans:read. Devolve [{address, status, count, callee_exception?}]."""
    if not service_ids:
        return []
    filt = _entity_filter(service_ids, "dt.entity.service")
    addrs = _safe_dql(
        f"fetch spans, {timeframe}, samplingRatio: 1 | filter {filt} and request.is_failed == true "
        "and isNotNull(server.address) "
        "| summarize count = count(), by: { address = server.address, status = http.response.status_code } "
        f"| sort count desc | limit {limit}"
    )
    out: list[dict] = []
    for i, a in enumerate(addrs or []):
        row = {"address": a.get("address"), "status": a.get("status"), "count": a.get("count")}
        if i == 0 and a.get("address"):        # só p/ o TOP destino: resolve callee + exceção real (limita custo)
            esc = str(a["address"]).replace('"', '\\"')
            callee = _safe_dql(f'fetch spans, {timeframe} | filter server.address == "{esc}" '
                               "| summarize c = count(), by: { svc = dt.entity.service } | sort c desc | limit 4")
            cids = [c["svc"] for c in (callee or []) if c.get("svc")]
            excs = fetch_exception_events(cids, timeframe, limit=1) if cids else []
            if excs:
                etype = str(excs[0].get("exception.type") or "").rsplit(".", 1)[-1]
                emsg = str(excs[0].get("exception.message") or "").strip()
                row["callee_exception"] = (f"{etype}: {emsg}" if emsg else etype)[:140]
            if cids:                            # workloads do callee — p/ correlacionar DEPLOY de dependência
                k8s = fetch_service_k8s(cids, timeframe)
                row["callee_workloads"] = list(dict.fromkeys(
                    str(w["workload"]) for w in (k8s or []) if w.get("workload")))[:5]
        out.append(row)
    return out


def fetch_deploy_impact(service_ids: list[str], deploy_ts: "datetime | None",
                        win_h: int = 2, lookback_h: int = 192) -> dict:
    """CAUSALIDADE de deploy: compara failure rate / p50 do(s) serviço(s)
    afetado(s) na janela DEPOIS do deploy vs ANTES, D-1 e D-7 (mesma hora ontem/semana passada = baseline
    sazonal). 1 timeseries horária + fatiamento em torno de `deploy_ts` (datetime aware UTC). Devolve
    {reqs_depois, erro_antes/depois/d1/d7, p50_*_ms, piora_erro, piora_p50_pct, situacao} ou {}."""
    if not service_ids or deploy_ts is None:
        return {}
    filt = _entity_filter(service_ids, "dt.entity.service")
    recs = _safe_dql(
        "timeseries { c=sum(dt.service.request.count), f=sum(dt.service.request.failure_count), "
        "p50=percentile(dt.service.request.response_time, 50) }, "
        f"from:now()-{lookback_h}h, to:now(), interval:1h, filter:{{ {filt} }}"
    )
    if not recs:
        return {}
    n = max((len(r.get("c") or []) for r in recs), default=0)
    if not n:
        return {}
    C, F, P, PN = [0.0] * n, [0.0] * n, [0.0] * n, [0] * n
    for r in recs:                                   # agrega os serviços por hora
        c, f, p = r.get("c") or [], r.get("f") or [], r.get("p50") or []
        for i in range(n):
            C[i] += c[i] if i < len(c) and c[i] is not None else 0
            F[i] += f[i] if i < len(f) and f[i] is not None else 0
            if i < len(p) and p[i] is not None:
                P[i] += p[i]
                PN[i] += 1
    tf = recs[0].get("timeframe") if isinstance(recs[0].get("timeframe"), dict) else {}
    try:
        start = datetime.fromisoformat(str(tf.get("start"))[:19]).replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return {}
    dep_idx = (deploy_ts - start).total_seconds() / 3600.0

    def window(off_h: float) -> dict | None:         # janela [dep+off, dep+off+win_h)
        a = int(round(dep_idx + off_h))               # índice de início (horas desde o começo da série)
        b = min(n, a + win_h)                         # fim, limitado ao tamanho da série
        a = max(0, a)                                 # só agora clampa o início (b já usou o valor cru)
        if b <= a:
            return None
        csum, fsum = sum(C[a:b]), sum(F[a:b])
        pv = [P[i] / PN[i] for i in range(a, b) if PN[i]]
        return {"reqs": int(csum),
                "erro": round(100 * fsum / csum, 2) if csum > 0 else None,
                "p50": round(sum(pv) / len(pv) / 1000.0, 1) if pv else None}   # µs -> ms
    depois, antes, d1, d7 = window(0), window(-win_h), window(-24), window(-168)
    if not depois or depois["erro"] is None:
        return {}
    ref = d1 or antes or d7 or {}                    # baseline: prefere D-1 (sazonal), senão antes/D-7
    piora_erro = round(depois["erro"] - (ref.get("erro") or 0), 2)
    piora_p50 = (round(100 * (depois["p50"] - ref["p50"]) / ref["p50"], 1)
                 if depois.get("p50") and ref.get("p50") else None)
    if piora_erro > 0 and (piora_p50 or 0) > 10:
        situacao = "regressão confirmada (erro + latência)"
    elif piora_erro > 0:
        situacao = "regressão confirmada (erro)"
    elif (piora_p50 or 0) > 10:
        situacao = "regressão confirmada (latência)"
    elif piora_erro < 0 or (piora_p50 or 0) < -10:
        situacao = "melhorou após o deploy"
    else:
        situacao = "estável (sem regressão clara)"
    return {"reqs_depois": depois["reqs"], "erro_depois": depois["erro"], "erro_antes": (antes or {}).get("erro"),
            "erro_d1": (d1 or {}).get("erro"), "erro_d7": (d7 or {}).get("erro"),
            "p50_depois_ms": depois.get("p50"), "p50_d1_ms": (d1 or {}).get("p50"),
            "piora_erro": piora_erro, "piora_p50_pct": piora_p50, "situacao": situacao}


def fetch_business_impact(workloads: list[str], anchor_ts: "datetime | None",
                          win_h: int = 2, lookback_h: int = 192) -> dict:
    """IMPACTO NO NEGÓCIO via bizevents (eventos de negócio: simulações, propostas, logins, cálculos…): compara
    o THROUGHPUT de negócio do(s) workload(s) afetado(s) na janela DO INCIDENTE vs a MEDIANA da MESMA hora nos
    últimos 7 dias (baseline SAZONAL robusto — obrigatório: o volume cai naturalmente de madrugada, então
    'antes×depois' daria falso alarme). Só opina quando o workload está de fato ATIVO na janela (baseline ≥ 10%
    do pico) — assim a madrugada ociosa não vira 'queda'. Responde 'quanto o negócio parou'. Requer
    storage:bizevents:read. NÃO expõe corpo do evento (só CONTAGEM — os bizevents carregam request/response body
    com dado de cliente). Devolve {reqs_durante, reqs_baseline, variacao_pct, situacao, tipos} ou {}."""
    wl = [w for w in (workloads or []) if w]
    if not wl or anchor_ts is None:
        return {}
    scope = " or ".join(f'k8s.workload.name == "{w}"' for w in wl)
    rows = _safe_dql(
        f"fetch bizevents, from:now()-{lookback_h}h, to:now() "
        f"| filter {scope} "
        "| makeTimeseries c = count(), interval: 1h"
    )
    if not rows:
        return {}
    arr = rows[0].get("c") or []
    n = len(arr)
    if not n:
        return {}
    C = [int(x) if x is not None else 0 for x in arr]
    tf = rows[0].get("timeframe") if isinstance(rows[0].get("timeframe"), dict) else {}
    try:
        start = datetime.fromisoformat(str(tf.get("start"))[:19]).replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return {}
    anc_idx = (anchor_ts - start).total_seconds() / 3600.0

    def wsum(off_h: float) -> int | None:            # soma dos bizevents na janela [anc+off, anc+off+win_h)
        a = int(round(anc_idx + off_h))               # índice de início (horas desde o começo da série)
        b = min(n, a + win_h)                         # fim, limitado ao tamanho da série
        a = max(0, a)                                 # só agora clampa o início (b já usou o valor cru)
        return sum(C[a:b]) if b > a else None
    durante = wsum(0)
    if durante is None:
        return {}
    dailies = sorted(v for off in range(-24, -169, -24) if (v := wsum(off)) is not None)  # D-1..D-7, mesma hora
    if not dailies:
        return {}
    m = len(dailies)                                 # MEDIANA (robusta a um dia atípico)
    base = dailies[m // 2] if m % 2 else (dailies[m // 2 - 1] + dailies[m // 2]) / 2
    max_win = max((sum(C[i:i + win_h]) for i in range(max(1, n - win_h + 1))), default=0)
    if base < 30 or base < 0.10 * max_win:           # workload ocioso/pouco volume -> sem sinal confiável
        return {}
    variacao = round(100 * (durante - base) / base, 1)   # negativo = queda de negócio
    if variacao <= -60:
        situacao = "queda de negócio confirmada"
    elif variacao <= -30:
        situacao = "queda parcial de negócio"
    elif variacao >= 80:
        situacao = "pico de volume de negócio"
    else:
        situacao = "sem impacto de negócio observável"
    tipos = _safe_dql(                               # nomeia os principais fluxos de negócio (o QUE caiu)
        f"fetch bizevents, from:now()-24h | filter {scope} "
        "| summarize c = count(), by: { event.type } | sort c desc | limit 3")
    top = [str(t.get("event.type")) for t in (tipos or []) if t.get("event.type")]
    return {"reqs_durante": int(durante), "reqs_baseline": int(round(base)),
            "variacao_pct": variacao, "situacao": situacao, "tipos": top}


# Chaves de erro comuns no response.body (JSON) — prioriza a MENSAGEM útil sobre o rótulo HTTP genérico.
_BIZ_ERR_KEYS = ("message", "errorMessage", "error_description", "mensagem", "detail", "descricao", "fault", "error")


def _extract_bizevent_error(body: str) -> str | None:
    """Extrai APENAS o campo que EXPLICA o erro de um response.body JSON (GraphQL errors[].message; REST
    message/error/code…) — NUNCA o corpo inteiro (privacidade: o body carrega dado de cliente). Devolve None
    se não houver indício de erro (corpo de sucesso é ignorado)."""
    if not body or len(body) > 20000:                # corpo gigante: não parseia (custo/ruído)
        return None
    try:
        obj = json.loads(body)
    except (ValueError, TypeError):
        return None
    if not isinstance(obj, dict):
        return None
    errs = obj.get("errors")                         # GraphQL: {"data":null,"errors":[{"message":...}]}
    if isinstance(errs, list) and errs:
        msgs = [str(e.get("message")) for e in errs if isinstance(e, dict) and e.get("message")]
        if msgs:
            return "; ".join(dict.fromkeys(msgs))[:200]
    code = obj.get("code") or obj.get("errorCode") or obj.get("status")   # REST: status/code + mensagem
    for k in _BIZ_ERR_KEYS:
        v = obj.get(k)
        if isinstance(v, str) and v.strip():
            return (f"{code}: {v}" if code and str(code) not in v else v)[:200]
    err = obj.get("error")                           # {"error":{"message":...}} aninhado
    if isinstance(err, dict):
        m = err.get("message") or err.get("description")
        if isinstance(m, str) and m.strip():
            return m[:200]
    return None


def fetch_failed_trace_ids(service_ids: list[str], timeframe: str = "from:now()-2h", limit: int = 40) -> list[str]:
    """Conjunto AMPLO de trace.ids das requisições que falharam no(s) serviço(s) afetado(s) — p/ casar com
    bizevents (join por trace.id, que cruza a camada de ingresso onde o payload é capturado). Complementa
    failing_requests (limitado p/ o card). Requer storage:spans:read."""
    if not service_ids:
        return []
    filt = _entity_filter(service_ids, "dt.entity.service")
    rows = _safe_dql(
        f"fetch spans, {timeframe} | filter {filt} and request.is_failed == true and isNotNull(trace.id) "
        f"| summarize c = count(), by: {{ trace.id }} | sort c desc | limit {limit} | fields trace.id")
    return [str(r.get("trace.id")) for r in (rows or []) if r.get("trace.id")]


def fetch_failure_payloads(trace_ids: list[str], workloads: list[str] | None = None,
                           timeframe: str = "from:now()-2h", limit: int = 8) -> list[dict]:
    """MOTIVO REAL da falha via bizevents (uso do cliente): extrai do `response.body` SÓ a mensagem/código que
    EXPLICA o erro (nunca o corpo/headers completos — privacidade). Duas fontes complementares: (1) join por
    `trace.id` das requisições que falharam (bizevents SÃO filtráveis por trace.id neste tenant, ≠ spans); (2)
    fallback por WORKLOAD afetado — bizevents com erro no body na janela, que pega as falhas de NEGÓCIO/GraphQL
    que voltam HTTP 200 (erro só no body) e por isso não entram em failing_requests. Responde 'por que falhou /
    por que TANTAS falhas'. Agrega por motivo. Requer storage:bizevents:read. Devolve [{motivo, count}]."""
    ids = [t for t in (trace_ids or []) if t][:40]
    wl = [w for w in (workloads or []) if w]
    if not ids and not wl:
        return []
    agg: dict[str, int] = {}

    def _ingest(rows: list[dict] | None) -> None:
        for r in rows or []:
            motivo = _extract_bizevent_error(str(r.get("response.body") or ""))
            if motivo:
                agg[motivo] = agg.get(motivo, 0) + 1

    if ids:                                          # (1) preciso: bizevents dos traces que falharam
        arr = ", ".join(f'"{t}"' for t in ids)
        _ingest(_safe_dql(
            f"fetch bizevents, {timeframe} | filter in(trace.id, array({arr})) and isNotNull(response.body) "
            "| fields response.body | limit 60"))
    if wl:                                           # (2) fallback: erros de negócio/GraphQL (HTTP 200 c/ erro no body)
        scope = " or ".join(f'k8s.workload.name == "{w}"' for w in wl)
        _ingest(_safe_dql(
            f"fetch bizevents, {timeframe} | filter ({scope}) "
            'and (contains(response.body, "error") or contains(response.body, "xception")) '
            "| sort timestamp desc | limit 40 | fields response.body"))
    return [{"motivo": k, "count": v} for k, v in sorted(agg.items(), key=lambda x: -x[1])][:limit]


def fetch_failure_signatures(service_ids: list[str], timeframe: str = "from:now()-2h",
                             limit: int = 8) -> list[dict]:
    """CORRELAÇÃO: 1 linha por (serviço · endpoint · código HTTP) das requisições que
    falharam, com contagem e, quando houver, a EXCEÇÃO real (span.events: exception.type/message). Faz duas
    consultas (assinaturas + exceções por assinatura) e casa no Python — assim 500 de gateway sem exceção
    ainda aparece (exceção = '—'). Requer storage:spans:read."""
    if not service_ids:
        return []
    filt = _entity_filter(service_ids, "dt.entity.service")
    base = (
        f"fetch spans, {timeframe}, samplingRatio: 1 | filter {filt} and request.is_failed == true "
        "| fieldsAdd svc = dt.service.name, "
        "endpoint = if(isNotNull(endpoint.name), endpoint.name, else: span.name), "
        "status = http.response.status_code "
    )
    sigs = _safe_dql(base + "| summarize count = count(), by: { svc, endpoint, status } "
                     f"| sort count desc | limit {limit}")
    if not sigs:
        return []
    excs = _safe_dql(
        base + "| expand span.events "
        "| fieldsFlatten span.events, fields: { exception.type, exception.message, span_event.name } "
        '| filter span_event.name == "exception" '
        "| summarize c = count(), by: { svc, endpoint, status, exception.type, exception.message } "
        "| sort c desc"
    )
    by_key: dict[tuple, list[dict]] = {}       # excs vem ordenado por contagem desc
    for e in excs or []:
        by_key.setdefault((e.get("svc"), e.get("endpoint"), str(e.get("status"))), []).append(e)
    top: dict[tuple, dict] = {}
    for key, lst in by_key.items():            # ORIGEM: prefere a causa real (não-wrapper) de maior contagem
        nonwrap = [e for e in lst if not is_wrapper_exception(e.get("exception.type"))]
        top[key] = (nonwrap or lst)[0]
    out: list[dict] = []
    for s in sigs:
        e = top.get((s.get("svc"), s.get("endpoint"), str(s.get("status"))))
        exc = "—"
        if e:
            etype = str(e.get("exception.type") or "").rsplit(".", 1)[-1] or "Exception"
            emsg = str(e.get("exception.message") or "").strip()
            exc = f"{etype}: {emsg}" if emsg else etype
            exc = (exc[:160] + "…") if len(exc) > 160 else exc
        out.append({"service": s.get("svc"), "endpoint": s.get("endpoint"),
                    "status": s.get("status"), "count": s.get("count"), "exception": exc})
    return out


def fetch_exceptions(service_ids: list[str], timeframe: str = "from:now()-2h",
                     limit: int = 10) -> list[dict]:
    """Assinaturas de falha agregadas por (code.namespace, code.function, status) no(s) serviço(s):
    quantas vezes cada uma falhou (Passo 3). Aproxima 'classe/mensagem de exception' onde o span não
    expõe exception.type/message. Requer storage:spans:read."""
    if not service_ids:
        return []
    filt = _entity_filter(service_ids, "dt.entity.service")
    return _safe_dql(
        f"fetch spans, {timeframe} | filter {filt} and request.is_failed == true "
        "| summarize count = count(), "
        "by: { code.namespace, code.function, http.response.status_code } "
        f"| sort count desc | limit {limit}"
    )


def fetch_exception_events(service_ids: list[str], timeframe: str = "from:now()-2h",
                           limit: int = 12) -> list[dict]:
    """Lista de EXCEÇÕES reais geradas nos spans: expande span.events[] onde span_event.name == "exception"
    e agrega por (exception.type, exception.message) com contagem. Diferente de fetch_exceptions (que só
    aproxima por code.namespace/function), aqui vêm a CLASSE e a MENSAGEM da exceção. Escopado aos serviços
    afetados + janela do alerta (evita o firehose do namespace). Mensagem truncada. Requer storage:spans:read."""
    if not service_ids:
        return []
    filt = _entity_filter(service_ids, "dt.entity.service")
    recs = _safe_dql(
        f"fetch spans, {timeframe}, samplingRatio: 1 | filter {filt} "
        '| filter iAny(span.events[][span_event.name] == "exception") '
        "| expand span.events "
        "| fieldsFlatten span.events, fields: { exception.type, exception.message, span_event.name } "
        '| filter span_event.name == "exception" '
        "| summarize count = count(), by: { exception.type, exception.message } "
        f"| sort count desc | limit {limit}"
    )
    out: list[dict] = []
    for r in recs:
        msg = str(r.get("exception.message") or "").strip()
        out.append({
            "exception.type": r.get("exception.type"),
            "exception.message": (msg[:200] + "…") if len(msg) > 200 else msg,
            "count": r.get("count"),
        })
    return out


def fetch_stacktrace(service_ids: list[str], timeframe: str = "from:now()-2h",
                     max_frames: int = 12) -> dict:
    """Um stacktrace representativo (code.call_stack) de um span falho do serviço (Passo 4).
    Trunca p/ max_frames (evita estourar o contexto do LLM). Requer storage:spans:read."""
    if not service_ids:
        return {}
    filt = _entity_filter(service_ids, "dt.entity.service")
    recs = _safe_dql(
        f"fetch spans, {timeframe} | filter {filt} and request.is_failed == true "
        "and isNotNull(code.call_stack) | limit 1 "
        "| fields span.name, endpoint.name, code.namespace, code.function, "
        "http.response.status_code, code.call_stack"
    )
    if not recs:
        return {}
    r = dict(recs[0])
    cs = r.get("code.call_stack")
    if isinstance(cs, str):
        rc = _root_cause_from_stack(cs)        # ORIGEM: último "Caused by:" da cadeia (antes de truncar)
        if rc:
            r["root_cause"] = rc
        frames = [f for f in cs.split("\n") if f.strip()]
        r["code.call_stack"] = "\n".join(frames[:max_frames])
        r["_frames_total"] = len(frames)
    return r


def fetch_baseline(service_ids: list[str], days: int = 7, *, estrito: bool = False) -> dict:
    """Baseline dos últimos N dias (falhas/requisições por dia) do(s) serviço(s) — Passo 7.
    Permite dizer 'X× acima do normal' ou 'falha crônica (consistente com os últimos N dias)'.
    Janela PRÓPRIA (from:now()-Nd), independente da janela do incidente. Requer storage:metrics:read."""
    if not service_ids:
        return {}
    filt = _entity_filter(service_ids, "dt.entity.service")
    # response_time entra aqui para alimentar o EIXO DE LATENCIA da regua. Ele e o sinal que
    # mais separa alerta que virou incidente de alerta que nao virou (bem mais que o eixo de
    # erro), e a maioria dos incidentes que a regua perdia era lentidao pura -- erro igual ou
    # ABAIXO do basal. Sem esta metrica aqui, o eixo existe no codigo e nao tem dado em producao.
    recs = _consulta_da_regua(estrito)(
        "timeseries { failures = sum(dt.service.request.failure_count), "
        "requests = sum(dt.service.request.count), "
        "response_time = avg(dt.service.request.response_time) }, "
        f"from:now()-{days}d, interval:1d, filter:{{ {filt} }}"
    )
    if not recs:
        return {}
    r = recs[0]
    out: dict = {"days": days}
    if fails := _summarize_series(r.get("failures")):
        out["failures"] = fails
    if reqs := _summarize_series(r.get("requests")):
        out["requests"] = reqs
    if out.get("failures") and out.get("requests") and out["requests"]["avg"]:
        out["failure_rate_avg_pct"] = round(100 * out["failures"]["avg"] / out["requests"]["avg"], 1)
    # MEDIANA, e nao a media: a regua compara com a mediana de 7d justamente porque um unico dia
    # ruim dentro da janela de referencia puxaria a media e mascararia o desvio que se quer ver.
    rt = [v for v in (r.get("response_time") or []) if isinstance(v, (int, float))]
    if rt:
        rt.sort()
        n = len(rt)
        out["response_time_median"] = round(
            rt[n // 2] if n % 2 else (rt[n // 2 - 1] + rt[n // 2]) / 2, 2)
        if s := _summarize_series(r.get("response_time")):
            out["response_time"] = s
    return out


def fetch_service_infra(service_ids: list[str], timeframe: str = "from:now()-2h") -> dict:
    """Infra POR TRÁS do serviço afetado: resolve os process-group instances que executam os spans do
    serviço (via os próprios spans) e puxa CPU/memória/GC desses processos. Cobre 'métricas de infra
    dos pods' que antes eram delegadas ao humano. Best-effort: degrada p/ {} se não resolver.
    Requer storage:spans:read + storage:metrics:read."""
    if not service_ids:
        return {}
    filt = _entity_filter(service_ids, "dt.entity.service")
    # 1) descobre os PGIs que atenderam os spans do serviço na janela (relação confiável via spans)
    pgi_recs = _safe_dql(
        f"fetch spans, {timeframe} | filter {filt} "
        "| filter isNotNull(dt.entity.process_group_instance) "
        "| summarize c = count(), by: { dt.entity.process_group_instance } "
        "| sort c desc | limit 5"
    )
    pgis = [str(r.get("dt.entity.process_group_instance")) for r in pgi_recs
            if r.get("dt.entity.process_group_instance")]
    if not pgis:
        return {}
    pfilt = _entity_filter(pgis, "dt.entity.process_group_instance")
    # 2) métricas de processo desses PGIs (CPU/mem sempre; GC best-effort)
    recs = _safe_dql(
        "timeseries { cpu = avg(dt.process.cpu.usage), memory = avg(dt.process.memory.usage), "
        "gc = avg(dt.process.gc.suspension.time) "
        f"}}, {timeframe}, filter:{{ {pfilt} }}"
    )
    if not recs:  # GC pode não existir p/ o runtime -> tenta só CPU/mem
        recs = _safe_dql(
            "timeseries { cpu = avg(dt.process.cpu.usage), memory = avg(dt.process.memory.usage) "
            f"}}, {timeframe}, filter:{{ {pfilt} }}"
        )
    if not recs:
        return {}
    r = recs[0]
    out = {k: s for k in ("cpu", "memory", "gc") if (s := _summarize_series(r.get(k)))}
    if out:
        out["process_groups"] = pgis
    return out


def fetch_change_events(timeframe: str = "from:now()-2h", limit: int = 10) -> list[dict]:
    """Eventos de deploy/mudança na janela (best-effort; correlação causa↔mudança).
    Requer storage:events:read."""
    return _safe_dql(
        f"fetch events, {timeframe} "
        f'| filter event.kind == "DEPLOYMENT_EVENT" or event.type == "CUSTOM_DEPLOYMENT" '
        f"| sort timestamp desc | limit {limit}"
    )


def health() -> bool:
    try:
        _token()
        return True
    except Exception:
        return False
