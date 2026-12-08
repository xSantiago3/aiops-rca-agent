"""Observabilidade (spec: OBS-tracing): logging + LangSmith + App Insights.

ONDE MEXER: para ligar traces, preencha LANGSMITH_API_KEY / APPINSIGHTS_CONNECTION_STRING no .env.
"""

from __future__ import annotations  # anotações de tipo adiantadas

import logging  # logging padrão do Python
import os  # para setar variáveis de ambiente que o LangSmith lê
import sys  # stdout para o handler próprio

from .config import get_config  # lê a configuração (chaves de observabilidade)

_LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"
_HANDLER_TAG = "rca-stdout"     # marca o nosso handler p/ não duplicar em chamadas repetidas


def setup_observability() -> None:  # configura logs e traces (chamado no startup da API)
    # basicConfig cobre o caso standalone (CLI). PORÉM, sob o uvicorn o basicConfig é NO-OP
    # (o uvicorn já configurou o logging) e os logs INFO do app ficariam INVISÍVEIS no
    # `kubectl logs`. Por isso damos ao logger do pacote um handler PRÓPRIO no stdout.
    logging.basicConfig(level=logging.INFO, format=_LOG_FORMAT)

    pkg = logging.getLogger("rca_agent")   # logger raiz de todos os módulos do app
    pkg.setLevel(logging.INFO)
    if not any(getattr(h, "_tag", None) == _HANDLER_TAG for h in pkg.handlers):  # idempotente
        handler = logging.StreamHandler(sys.stdout)
        handler.setLevel(logging.INFO)
        handler.setFormatter(logging.Formatter(_LOG_FORMAT))
        handler._tag = _HANDLER_TAG            # type: ignore[attr-defined]  # marca p/ dedupe
        pkg.addHandler(handler)
        pkg.propagate = False                  # evita duplicar via handlers do root/uvicorn

    # OTel DEPOIS do handler existir, e nao antes: o que etiqueta TODO log e o filtro no
    # HANDLER, nao no logger. Filtro de logger so vale para registro criado NAQUELE logger --
    # `logging.getLogger("rca_agent.alerts").info(...)` sobe direto para os handlers do pai
    # sem passar pelos filtros dele. Instalar antes daria prefixo em PARTE dos logs, o que e
    # pior que em nenhum: quem visse `[<slug>][rca]` sumindo culparia o filtro do Dynatrace.
    from . import otel
    otel.instalar(pkg)
    otel.aplicar_etiqueta(logging.getLogger())   # uvicorn.* nao e filho de rca_agent

    # AUTOEXAME. Cada item aqui degrada em SILENCIO: a regua pode carregar None (todo card sem
    # flag); o self-healing pode nunca receber uma requisicao; o grafo pode nao existir no
    # namespace. Nenhum deles da erro -- e por isso alguem precisa DECLARAR, a cada startup, o
    # que conseguiu ligar.
    try:
        from . import alerts
        from .tools import kbgraph, selfheal
        otel.autoexame({
            "regua_criticidade": alerts.criticidade is not None,
            "kbgraph": kbgraph.enabled(),
            "selfhealing": selfheal.enabled(),
            "otel_export": otel.habilitado(),
            "slug": bool(otel.slug()),
        })
    except Exception as exc:  # noqa: BLE001
        logging.getLogger(__name__).warning("autoexame falhou (%s)", exc)

    s = get_config().settings       # pega os segredos
    if s.langsmith_api_key:         # se há chave do LangSmith...
        os.environ.setdefault("LANGSMITH_TRACING", "true")        # liga o tracing
        os.environ.setdefault("LANGSMITH_API_KEY", s.langsmith_api_key)  # informa a chave
    # (o OTel para o Dynatrace de observabilidade e instalado acima, em otel.instalar)


def get_logger(name: str) -> logging.Logger:  # atalho para obter um logger nomeado
    return logging.getLogger(name)             # retorna o logger daquele módulo
