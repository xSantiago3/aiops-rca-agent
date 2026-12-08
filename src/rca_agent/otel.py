"""OpenTelemetry -> Dynatrace de OBSERVABILIDADE (o nosso, não o do cliente). Logs, traces e métricas.

GÊMEO do `otel.py` dos outros dois agentes (grafo de conhecimento e self-healing). A duplicação
é consciente: são repositórios SEM BIBLIOTECA COMPARTILHADA, e publicar um pacote para 200
linhas traria versionamento e mais um pipeline para manter. Se um quarto produto aparecer, ou
se os três divergirem em algo que importe, é hora de virar lib -- fica o registro de que a
escolha foi feita, e não esquecida.

NÃO é o Dynatrace do cliente. O agente LÊ o tenant do cliente (`DYNATRACE_ENV_URL`, para
investigar problems) e ESCREVE a própria telemetria no tenant nosso (`DT_OTEL_ENDPOINT`). São
credenciais, domínios e finalidades diferentes, e confundi-los custa tempo: testar ingestão
contra o tenant do cliente dá `403 openpipeline:logs:ingest` -- o 403 está certo e a conclusão
é irrelevante, porque é o tenant errado.

TUDO É OPCIONAL, e vazio é estado VÁLIDO: sem `DT_OTEL_ENDPOINT`/`DT_OTEL_TOKEN` o módulo não
exporta nada e o app segue igual. Um cliente pode não ter o tenant de observabilidade, e um
agente que não exporta telemetria continua diagnosticando.

MAS O SILÊNCIO É BARULHENTO DE PROPÓSITO: se o endpoint existe e a ingestão é RECUSADA, isso
vira WARNING no startup, com a permissão que falta escrita por extenso. Exportador OTLP que
falha em background é invisível -- e a ausência de log no Dynatrace é indistinguível de "não
aconteceu nada". Perguntar "por que não chega log?" e não achar resposta no `kubectl logs` é o
pior desfecho possível.

O PREFIXO `[slug][tool]` é aplicado como FILTRO no logger, não colado nas chamadas. Filtro pega
TODO log do processo -- inclusive o de biblioteca, inclusive o de código que ainda não existe --
sem depender de ninguém lembrar. Colar na chamada é uma convenção, e convenção se esquece.
"""
from __future__ import annotations

import contextlib
import logging
import os
import warnings

_log = logging.getLogger(__name__)

TOOL = "rca"             # o `[tool]` do prefixo e o sufixo do service.name
_NS_FILE = "/var/run/secrets/kubernetes.io/serviceaccount/namespace"
_TIMEOUT_MS = 8000       # exportação não pode segurar o processo

# O handler e o LoggerProvider instalados. Os eventos GenAI saem pelo provider (DEBUG, que o `logging`
# padrão descartaria). None = OTel não instalado neste processo.
_HANDLER = None
_LP = None

# Eventos de log da convenção GenAI (github.com/open-telemetry/semantic-conventions-genai,
# commit 760c1da, docs/gen-ai/client-inference.md e gen-ai-exceptions.md).
GENAI_DETALHES = "gen_ai.client.inference.operation.details"     # severidade DEBUG (5)
GENAI_EXCECAO = "gen_ai.client.operation.exception"


def slug() -> str:
    """Slug do tenant, nesta ordem de confianca.

    `TENANT_SLUG` primeiro por simetria com o grafo (o deploy do RCA pode nao defini-lo, mas
    quem for padronizar depois nao precisa mexer aqui). Depois `SELFHEALING_CLIENT_ID`, que o
    pipeline JA calcula a partir do slug do tenant -- nome infeliz para o que e, mas e o valor
    certo e ja esta no pod. Por ultimo o namespace, que coincide com o slug quando o deploy segue
    o padrao.

    Vazio e melhor que palpite: este valor vira prefixo de TODO log e `service.name` no
    Dynatrace, e um slug errado mistura tenants na mesma busca.
    """
    for chave in ("TENANT_SLUG", "SELFHEALING_CLIENT_ID"):
        s = (os.getenv(chave) or "").strip()
        if s:
            return s
    try:
        with open(_NS_FILE, encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def etiqueta() -> str:
    """O prefixo de todo log: `[slug][tool]`. Sem slug, só `[tool]` -- melhor que `[][tool]`."""
    s = slug()
    return f"[{s}][{TOOL}]" if s else f"[{TOOL}]"


def service_name() -> str:
    """`service.name` no Dynatrace = `<slug>-<tool>`, para o filtro de lá casar com o prefixo
    daqui. Quem vê `[<slug>][rca]` no log procura `<slug>-rca` no Dynatrace."""
    nome = (os.getenv("DT_OTEL_SERVICE_NAME") or "").strip()
    if nome:
        return nome
    s = slug()
    return f"{s}-{TOOL}" if s else TOOL


class _Etiqueta(logging.Filter):
    """Prega `[slug][tool]` na frente da mensagem. Idempotente: se já tem, não repete.

    A idempotência não é preciosismo -- o filtro pode acabar em mais de um handler (o nosso e o
    do uvicorn), e aí o prefixo sairia dobrado."""

    def __init__(self, texto: str) -> None:
        super().__init__()
        self.texto = texto

    def filter(self, record: logging.LogRecord) -> bool:
        msg = str(record.msg)
        if not msg.startswith(self.texto):
            record.msg = f"{self.texto} {msg}"
        return True


def aplicar_etiqueta(logger: logging.Logger) -> None:
    """Põe o filtro no logger e nos handlers dele."""
    f = _Etiqueta(etiqueta())
    if not any(isinstance(x, _Etiqueta) for x in logger.filters):
        logger.addFilter(f)
    for h in logger.handlers:
        if not any(isinstance(x, _Etiqueta) for x in h.filters):
            h.addFilter(f)


def endpoint() -> str:
    """Base OTLP, sem barra no fim. Vazio = exportação desligada."""
    return (os.getenv("DT_OTEL_ENDPOINT") or "").strip().rstrip("/")


def habilitado() -> bool:
    return bool(endpoint() and (os.getenv("DT_OTEL_TOKEN") or "").strip())


def _cabecalhos() -> dict:
    # Api-Token, e não Bearer: a ingestão usa um token CLÁSSICO `dt0c01` do tenant de
    # observabilidade, e clássico se autentica com `Api-Token`.
    return {"Authorization": "Api-Token " + (os.getenv("DT_OTEL_TOKEN") or "").strip()}


def _sonda() -> None:
    """Export VAZIO no startup, só para descobrir se a ingestão é aceita.

    Custa uma requisição e compra a diferença entre "não há telemetria porque nada aconteceu" e
    "não há telemetria porque o token não pode escrever". Sem isto, as duas se parecem.
    """
    import urllib.error
    import urllib.request

    url = f"{endpoint()}/v1/logs"
    cab = dict(_cabecalhos(), **{"Content-Type": "application/x-protobuf"})
    try:
        # corpo vazio = ExportLogsServiceRequest sem registros: requisição válida, nada escrito
        req = urllib.request.Request(url, method="POST", data=b"", headers=cab)
        with urllib.request.urlopen(req, timeout=10) as r:
            _log.info("otel: ingestao aceita em %s (HTTP %s)", url, r.status)
    except urllib.error.HTTPError as exc:
        corpo = ""
        try:
            corpo = exc.read().decode("utf-8", "replace")[:200]
        except Exception:  # noqa: BLE001
            pass
        _log.warning("otel: ingestao RECUSADA em %s -- HTTP %s %s. "
                     "A telemetria NAO vai chegar ao Dynatrace enquanto isto nao for resolvido.",
                     url, exc.code, corpo)
    except Exception as exc:  # noqa: BLE001
        _log.warning("otel: nao consegui sondar %s (%s). Exportacao segue ligada, mas sem "
                     "confirmacao -- se nao aparecer nada no Dynatrace, comece por aqui.", url, exc)


def _env(nome: str) -> str:
    """Variável de ambiente, tratando o `$(NOME)` literal como ausente: é o que chega ao pod
    quando o pipeline de deploy não recebeu a variável."""
    v = (os.getenv(nome) or "").strip()
    return "" if v.startswith("$(") else v


def atributos_do_recurso() -> dict:
    """Atributos do Resource (semconv do OTel), além do que o SDK lê sozinho.

    O `Resource.create()` do SDK já mescla `OTEL_RESOURCE_ATTRIBUTES`, e é por ela que chegam os
    `k8s.*` (`k8s.pod.name`, `k8s.namespace.name`, `k8s.node.name`, `k8s.container.name`,
    `k8s.job.name`), montada pela Downward API nos manifestos. Os daqui vencem os de lá.

    `service.name` fica `<slug>-<tool>`: as consultas e o painel usam esse nome. O tenant e o
    produto vão TAMBÉM em `aiops.tenant`/`aiops.tool`, com prefixo, que é como a semconv quer
    atributo próprio; `tool` e `slug` soltos continuam por escrita dupla.
    """
    s = slug()
    attrs = {
        "service.name": service_name(),
        "service.namespace": s or "desconhecido",
        "aiops.tool": TOOL,
        "aiops.tenant": s or "desconhecido",
        "tool": TOOL,
        "slug": s,
    }
    if _env("SERVICE_VERSION"):
        attrs["service.version"] = _env("SERVICE_VERSION")
    if _env("DEPLOYMENT_ENVIRONMENT"):
        attrs["deployment.environment.name"] = _env("DEPLOYMENT_ENVIRONMENT")
    return attrs


def temporalidade() -> dict:
    """Counter e Histogram em DELTA. O SDK exporta acumulativo por padrão, e o Dynatrace só
    aceita esses dois em delta: sem isto, das métricas `aiops.*` só os Gauges chegam; nenhum
    contador nem histograma."""
    from opentelemetry.sdk.metrics import (Counter, Histogram, ObservableCounter,
                                           ObservableUpDownCounter, UpDownCounter)
    from opentelemetry.sdk.metrics.export import AggregationTemporality as T
    return {Counter: T.DELTA, Histogram: T.DELTA, ObservableCounter: T.DELTA,
            UpDownCounter: T.CUMULATIVE, ObservableUpDownCounter: T.CUMULATIVE}


_FONTE = {"valor": ""}


def _container() -> str:
    """O `k8s.container.name` que o manifesto passa em OTEL_RESOURCE_ATTRIBUTES (Downward API)."""
    for par in (os.getenv("OTEL_RESOURCE_ATTRIBUTES") or "").split(","):
        chave, _, valor = par.partition("=")
        if chave.strip() == "k8s.container.name" and valor.strip():
            return valor.strip()
    return ""


def fonte_do_log() -> str:
    """O `log.source` de todo registro: `<tool>/<container>` (ex.: `rca/agent`).

    Sem isto o campo chega vazio: o Dynatrace so o preenche para log lido de arquivo ou de
    container, e o nosso chega por OTLP. Baixa cardinalidade de proposito: e
    filtro de "de onde veio", nao identificador (para isso ha k8s.pod.name e code.*).
    """
    if _FONTE["valor"]:
        return _FONTE["valor"]
    c = _container()
    return f"{TOOL}/{c}" if c else TOOL


def definir_fonte(sufixo: str) -> None:
    """Fixa o `log.source` do processo (o Job do grafo usa `job/<etapa>`)."""
    _FONTE["valor"] = f"{TOOL}/{sufixo}"


def processador_de_fonte():  # noqa: ANN201
    """LogRecordProcessor que poe o `log.source` em TODO registro, antes do exportador.

    O handler do `logging` ja o poe, mas nem todo registro passa por ele: a instrumentacao do
    FastAPI emite `http.server.request.exception` direto pela API de logs. Rodando local, esse
    era o unico registro sem `log.source`, e e justamente o da excecao, e ele tambem nao tinha o
    atributo `event.name`. Quem ja preencheu
    (o `job/<etapa>` dos Jobs, o `evento()`) vence.
    """
    from opentelemetry.sdk._logs import LogRecordProcessor

    class _FonteDoLog(LogRecordProcessor):
        def on_emit(self, registro):  # noqa: ANN001, ANN202
            attrs = registro.log_record.attributes
            if attrs is None:
                return
            if "log.source" not in attrs:
                attrs["log.source"] = fonte_do_log()
            # a mesma escrita dupla do `evento()`: o nome tambem como atributo, para uma
            # consulta so por `event.name` achar o evento nosso e o da instrumentacao
            nome = getattr(registro.log_record, "event_name", None)
            if nome and "event.name" not in attrs:
                attrs["event.name"] = nome

        def shutdown(self):  # noqa: ANN202
            return None

        def force_flush(self, timeout_millis: int = 30000) -> bool:
            return True

    return _FonteDoLog()


def novo_handler(lp):  # noqa: ANN001, ANN201
    """O `LoggingHandler` do SDK, mais o nome do evento no campo `EventName` do registro.

    O `evento()` manda o nome em `extra={"event.name": ...}`. O handler do SDK já o exporta como
    atributo (todo `extra` vira atributo); aqui ele vai também no campo próprio, que é onde o
    modelo de log do OTel põe o nome de evento. Os dois de propósito, até confirmar qual o
    Dynatrace expõe.
    """
    from opentelemetry.sdk._logs import LoggingHandler

    class _ComNomeDeEvento(LoggingHandler):
        @staticmethod
        def _get_attributes(record):  # noqa: ANN001, ANN205
            attrs = dict(LoggingHandler._get_attributes(record))
            attrs.setdefault("log.source", fonte_do_log())
            return attrs

        def _translate(self, record):  # noqa: ANN001, ANN202
            lr = super()._translate(record)
            nome = getattr(record, "event.name", None)
            if nome:
                with contextlib.suppress(Exception):
                    lr.event_name = nome
            return lr

    with warnings.catch_warnings():        # obsoleto no 1.45, ainda o caminho do SDK
        warnings.simplefilter("ignore", DeprecationWarning)
        return _ComNomeDeEvento(level=logging.INFO, logger_provider=lp)


def _coberto(logger: logging.Logger) -> bool:
    """O handler já pega este logger, direto ou por um ancestral com propagate?"""
    lg: logging.Logger | None = logger
    while lg is not None:
        if _HANDLER in lg.handlers:
            return True
        if not lg.propagate:
            return False
        lg = lg.parent
    return False


def instalar(logger_raiz: logging.Logger) -> bool:
    """Liga o OTel. Devolve True se exportou de fato. NUNCA levanta.

    Falhar aqui não pode derrubar a API: observabilidade que impede o produto de subir é pior
    que observabilidade nenhuma.

    IDEMPOTENTE no processo: a segunda chamada (ex.: `upstream._observabilidade` dentro de um Job
    que já passou pelo `observability.job()`) só pendura o handler que já existe, se o logger
    ainda não estiver coberto -- dois providers mandariam cada log duas vezes.
    """
    global _HANDLER, _LP
    aplicar_etiqueta(logger_raiz)          # o prefixo vale mesmo SEM exportação
    if _HANDLER is not None:
        if not _coberto(logger_raiz):
            logger_raiz.addHandler(_HANDLER)
        return True
    if not habilitado():
        _log.info("otel: desligado (sem DT_OTEL_ENDPOINT/DT_OTEL_TOKEN). Logs so no stdout.")
        return False
    try:
        from opentelemetry import trace
        from opentelemetry._logs import set_logger_provider
        from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk._logs import LoggerProvider
        from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
    except ImportError as exc:
        _log.warning("otel: biblioteca ausente (%s) -- exportacao desligada.", exc)
        return False

    try:
        rec = Resource.create(atributos_do_recurso())
        prov = TracerProvider(resource=rec)
        prov.add_span_processor(BatchSpanProcessor(
            OTLPSpanExporter(endpoint=f"{endpoint()}/v1/traces", headers=_cabecalhos(),
                             timeout=_TIMEOUT_MS // 1000)))
        trace.set_tracer_provider(prov)

        lp = LoggerProvider(resource=rec)
        lp.add_log_record_processor(processador_de_fonte())   # ANTES do exportador
        lp.add_log_record_processor(BatchLogRecordProcessor(
            OTLPLogExporter(endpoint=f"{endpoint()}/v1/logs", headers=_cabecalhos(),
                            timeout=_TIMEOUT_MS // 1000)))
        set_logger_provider(lp)
        h = novo_handler(lp)
        h.addFilter(_Etiqueta(etiqueta()))     # o log EXPORTADO leva o mesmo prefixo do stdout
        logger_raiz.addHandler(h)
        _HANDLER, _LP = h, lp

        # METRICAS. Span responde "esta chamada custou X"; metrica responde "quanto a tool
        # gastou no mes". A segunda pergunta nao se responde varrendo span: agregar trace e
        # caro e o retention e curto. Contador e barato e soma sozinho.
        from opentelemetry import metrics as _m
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
        leitor = PeriodicExportingMetricReader(
            OTLPMetricExporter(endpoint=f"{endpoint()}/v1/metrics", headers=_cabecalhos(),
                               timeout=_TIMEOUT_MS // 1000,
                               preferred_temporality=temporalidade()),
            export_interval_millis=60000)
        _m.set_meter_provider(MeterProvider(resource=rec, metric_readers=[leitor]))
    except Exception as exc:  # noqa: BLE001
        _log.warning("otel: falhou ao instalar (%s) -- o app segue sem telemetria.", exc)
        return False

    _log.info("otel: exportando para %s como service.name=%s", endpoint(), service_name())
    _sonda()
    return True


_CONTADORES: dict = {}


def contar_tokens(entrada: int, saida: int, modelo: str = "", proposito: str = "") -> None:
    """Soma tokens no contador `aiops.llm.tokens`, com `direcao`, `tool`, `modelo` e `proposito`.

    CUSTO POR TOOL, e nao por pod: `tool` e `slug` vem do Resource, entao a mesma serie
    responde "quanto o kb-graph gastou" e "quanto um tenant gastou" sem consulta nova. Um
    contador local do processo nao responde nenhuma das duas -- ele morre com o pod, e o pod
    troca a cada deploy.

    `modelo` entra como atributo porque trocar de modelo muda o preco: sem ele, uma conta de
    tokens estavel esconde um custo que dobrou. `proposito` (diagnose, rediagnose, plan...) diz
    ONDE o custo esta, que e a pergunta seguinte. Os valores sao poucos e fixos no codigo, entao
    a cardinalidade nao cresce.
    """
    try:
        from opentelemetry import metrics
        c = _CONTADORES.get("tokens")
        if c is None:
            c = metrics.get_meter("aiops").create_counter(
                "aiops.llm.tokens", unit="{token}", description="Tokens de LLM por tool")
            _CONTADORES["tokens"] = c
        # `slug` como atributo da METRICA: o Dynatrace nao usa atributo de Resource como
        # dimensao (`by:{slug}` volta nulo).
        base = {"tool": TOOL, "slug": slug(), "modelo": modelo or "desconhecido",
                "proposito": proposito or "desconhecido"}
        if entrada:
            c.add(int(entrada), dict(base, direcao="entrada"))
        if saida:
            c.add(int(saida), dict(base, direcao="saida"))
    except Exception:  # noqa: BLE001 — telemetria nunca derruba o chamador
        return


def autoexame(itens: dict) -> None:
    """Declara NO STARTUP o que esta ligado e o que nao esta. Um log por item.

    POR QUE EXISTE: um deploy pode fechar VERDE com a regua de criticidade em None e o OTel
    configurado mas nao instalado. Nenhum dos dois da erro -- degradar em silencio e o
    comportamento CORRETO de cada um deles isoladamente, e por isso passa despercebido.

    O conserto nao e fazer cada um gritar: e alguem DECLARAR, toda vez que o processo sobe, o
    que conseguiu ligar. Quem procura "por que o card saiu sem flag" acha a resposta no
    primeiro segundo do log, em vez de cruzar dois pods a mao.

    Emite WARNING para o que esta desligado. INFO some no meio de mil linhas; WARNING nao.
    """
    ligados = [k for k, v in itens.items() if v]
    desligados = [k for k, v in itens.items() if not v]
    _log.info("autoexame: LIGADO %s", ", ".join(sorted(ligados)) or "(nada)")
    if desligados:
        _log.warning("autoexame: DESLIGADO %s -- o produto sobe assim mesmo, degradado. "
                     "Se algo abaixo era esperado funcionar, comece por aqui.",
                     ", ".join(sorted(desligados)))
    try:
        from opentelemetry import metrics
        g = _CONTADORES.get("autoexame")
        if g is None:
            g = metrics.get_meter("aiops").create_counter(
                "aiops.componente.estado", description="1 por componente no startup")
            _CONTADORES["autoexame"] = g
        for nome, ok in itens.items():
            g.add(1, {"tool": TOOL, "slug": slug(), "componente": nome,
                      "estado": "ligado" if ok else "desligado"})
    except Exception:  # noqa: BLE001
        return


# Prefixos que já são da semconv: a chave passa como está. O resto ganha `aiops.`.
_SEMCONV = ("aiops.", "gen_ai.", "error.", "exception.", "server.", "code.", "http.")


def _chave(k: str) -> str:
    if k in ("problem", "problem_id"):     # o mesmo nome que os spans usam
        return "aiops.problem"
    return k if k.startswith(_SEMCONV) else f"aiops.{k}"


_PRIMITIVOS = (str, bool, int, float)


def _valor(v):  # noqa: ANN001, ANN202
    """O que o OTel aceita como valor de atributo: primitivo ou lista de primitivos."""
    if isinstance(v, _PRIMITIVOS):
        return v
    if isinstance(v, (list, tuple)) and all(isinstance(x, _PRIMITIVOS) for x in v):
        return list(v)
    return str(v)


def evento(nome: str, **atributos) -> None:
    """Evento pontual com atributos, como log estruturado.

    Existe porque `_log.info("texto %s", x)` vira UMA string no Dynatrace: para filtrar por
    `etapa=ingest_code` era preciso reparsear texto.

    O texto continua o mesmo (`nome k=v ...`), no stdout e no corpo do log, porque há consultas
    que o parseiam. Os campos vão TAMBÉM como atributos do registro (`aiops.<chave>`), com o nome
    do evento em `event.name`, e não só no span. `None` não vira atributo.
    """
    try:
        pares = " ".join(f"{k}={v}" for k, v in atributos.items())
        extra = {_chave(k): _valor(v) for k, v in atributos.items() if v is not None}
        extra["event.name"] = nome
        _log.info("%s %s", nome, pares, extra=extra)
        from opentelemetry import trace
        sp = trace.get_current_span()
        if sp is not None and sp.is_recording():
            sp.add_event(nome, {k: (v if isinstance(v, (str, int, float, bool)) else str(v))
                                for k, v in atributos.items()})
    except Exception:  # noqa: BLE001
        return


def _emitir_evento(nome: str, severidade: str, atributos: dict, sp) -> None:  # noqa: ANN001
    """Um evento de log pela API do OTel, no contexto do span `sp` (trace_id/span_id dele).

    Pela API, e não pelo `logging`, porque o evento de inferência é DEBUG e o handler do
    `logging` corta abaixo de INFO. Sem OTel instalado, não faz nada. Nunca levanta.
    """
    try:
        from opentelemetry import _logs, trace
        provedor = _LP or _logs.get_logger_provider()
        attrs = {k: _valor(v) for k, v in atributos.items() if v is not None}
        attrs["event.name"] = nome
        attrs["log.source"] = fonte_do_log()
        provedor.get_logger("rca_agent.genai").emit(
            event_name=nome,
            severity_number=getattr(_logs.SeverityNumber, severidade),
            severity_text=severidade,
            attributes=attrs,
            context=trace.set_span_in_context(sp) if sp is not None else None,
        )
    except Exception:  # noqa: BLE001
        return


def genai_detalhes(sp, atributos: dict) -> None:  # noqa: ANN001
    """`gen_ai.client.inference.operation.details`: um por chamada de LLM, severidade DEBUG e
    sem corpo, com os mesmos atributos do span `chat`. Conteúdo (mensagens) NUNCA: é opt-in na
    spec e leva dado de cliente."""
    _emitir_evento(GENAI_DETALHES, "DEBUG", atributos, sp)


def genai_excecao(sp, exc: BaseException, atributos: dict) -> None:  # noqa: ANN001
    """`gen_ai.client.operation.exception`: a chamada de LLM falhou. Severidade WARN, com
    `exception.*` e os atributos do span (a spec permite preencher com eles)."""
    import traceback
    tipo = type(exc)
    attrs = dict(atributos)
    attrs["exception.type"] = (tipo.__qualname__ if tipo.__module__ == "builtins"
                               else f"{tipo.__module__}.{tipo.__qualname__}")
    attrs["exception.message"] = str(exc)[:500]
    attrs["exception.stacktrace"] = "".join(
        traceback.format_exception(tipo, exc, exc.__traceback__))[-4000:]
    _emitir_evento(GENAI_EXCECAO, "WARN", attrs, sp)


def tracer():
    """Tracer do pacote. Devolve um no-op quando o OTel não está instalado."""
    try:
        from opentelemetry import trace
        return trace.get_tracer("rca_agent")
    except ImportError:
        return None
