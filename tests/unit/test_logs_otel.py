"""Logs no padrão OTel: semconv geral + a convenção GenAI fixada no commit 760c1da.

O que estes testes trancam: log com `event.name`, `service.version` e `k8s.*`; o `evento()` com
atributos, não só texto; as linhas "LLM respondeu/falhou" DENTRO do span da chamada; o
`dependencia.falhou` com o trace na thread do coletor; e as métricas `aiops.*` em delta, porque
Counter acumulativo o Dynatrace recusa.
"""
from __future__ import annotations

import contextvars
import logging
import types

import pytest

pytest.importorskip("opentelemetry.sdk")

from opentelemetry.sdk._logs import LoggerProvider  # noqa: E402
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor  # noqa: E402
from opentelemetry.sdk.trace import TracerProvider  # noqa: E402
from opentelemetry.sdk.trace.export import SimpleSpanProcessor  # noqa: E402
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter  # noqa: E402

from rca_agent import llm, otel  # noqa: E402


@pytest.fixture
def logs(monkeypatch):
    exp = InMemoryLogRecordExporter()
    lp = LoggerProvider()
    lp.add_log_record_processor(SimpleLogRecordProcessor(exp))
    h = otel.novo_handler(lp)
    monkeypatch.setattr(otel, "_LP", lp)
    pkg = logging.getLogger("rca_agent")
    nivel = pkg.level
    pkg.setLevel(logging.INFO)
    pkg.addHandler(h)
    yield exp
    pkg.removeHandler(h)
    pkg.setLevel(nivel)


def _cfg():
    chat = types.SimpleNamespace(provider="azure_openai", model="gpt-5.6", temperature=0.0,
                                 base_url=lambda: "")
    return types.SimpleNamespace(llm=types.SimpleNamespace(chat=chat, chat_fallback=None),
                                 settings=types.SimpleNamespace(azure_openai_endpoint="https://aoai.example.com/"))


@pytest.fixture
def spans(monkeypatch):
    exp = InMemorySpanExporter()
    prov = TracerProvider()
    prov.add_span_processor(SimpleSpanProcessor(exp))
    monkeypatch.setattr(otel, "tracer", lambda: prov.get_tracer("teste"))
    monkeypatch.setattr(llm, "get_config", _cfg)
    monkeypatch.setattr(otel, "contar_tokens", lambda *a, **k: None)
    return exp


class _Resp:
    content = "{}"

    def __init__(self):
        self.usage_metadata = {"input_tokens": 7000, "output_tokens": 500}
        self.response_metadata = {"finish_reason": "stop", "id": "chatcmpl-7", "model_name": "gpt-5.6"}


def _registros(exp, nome=None):
    rs = [r.log_record for r in exp.get_finished_logs()]
    return [r for r in rs if nome is None or r.event_name == nome]


def test_evento_tem_nome_e_atributos(logs):
    otel.evento("diagnostico.decidido", problem="P-9", nivel="CRITICO", acionavel=True, taxa=None)
    (r,) = _registros(logs, "diagnostico.decidido")
    a = dict(r.attributes)
    assert a["event.name"] == "diagnostico.decidido"
    assert a["aiops.problem"] == "P-9" and a["aiops.nivel"] == "CRITICO" and a["aiops.acionavel"] is True
    assert not any(k.endswith("taxa") for k in a)               # None não vira atributo
    assert "diagnostico.decidido problem=P-9" in str(r.body)     # o texto de hoje fica


class TestChamadaDeLLM:
    def test_detalhes_e_linha_respondeu_no_span_da_chamada(self, logs, spans, monkeypatch):
        monkeypatch.setattr(llm, "get_chat_model", lambda: types.SimpleNamespace(invoke=lambda m: _Resp()))
        llm.invoke_chat([("user", "x")], purpose="diagnose")
        (sp,) = spans.get_finished_spans()
        ctx = sp.context.span_id
        (ev,) = _registros(logs, otel.GENAI_DETALHES)
        assert ev.severity_number.value == 5 and ev.body is None and ev.span_id == ctx
        a = dict(ev.attributes)
        assert a["gen_ai.usage.input_tokens"] == 7000 and a["gen_ai.response.id"] == "chatcmpl-7"
        assert a["aiops.purpose"] == "diagnose" and "llm.tentativa" not in a     # sem os legados
        (linha,) = [r for r in _registros(logs) if "respondeu" in str(r.body)]
        assert linha.span_id == ctx                                # antes: o trace do pai

    def test_falha_emite_excecao_no_span_e_loga_uma_vez(self, logs, spans, monkeypatch):
        def _quebra(_m):
            raise TimeoutError("sem resposta do deployment")
        monkeypatch.setattr(llm, "get_chat_model", lambda: types.SimpleNamespace(invoke=_quebra))
        with pytest.raises(RuntimeError):
            llm.invoke_chat([("user", "x")], purpose="diagnose")
        (sp,) = spans.get_finished_spans()
        (ev,) = _registros(logs, otel.GENAI_EXCECAO)
        assert ev.severity_number.value == 13 and ev.span_id == sp.context.span_id
        assert dict(ev.attributes)["exception.type"] == "TimeoutError"
        assert len([r for r in _registros(logs) if "falhou" in str(r.body)]) == 1


def test_thread_do_coletor_herda_o_contexto():
    """O mesmo `copy_context().run` do `alerts._enrich`: sem ele, a thread do pool começa vazia."""
    from concurrent.futures import ThreadPoolExecutor
    var = contextvars.ContextVar("v", default="")
    var.set("diagnose")
    with ThreadPoolExecutor(max_workers=1) as ex:
        sem = ex.submit(var.get).result()
        com = ex.submit(contextvars.copy_context().run, var.get).result()
    assert sem == "" and com == "diagnose"


def test_alerts_submete_com_o_contexto():
    import inspect

    from rca_agent import alerts
    assert "ex.submit(contextvars.copy_context().run, _cronometrado(key, fn))" in inspect.getsource(alerts)


def test_recurso(monkeypatch):
    monkeypatch.setenv("TENANT_SLUG", "tenant-d")
    monkeypatch.setenv("SERVICE_VERSION", "0.11.0.dev12")
    monkeypatch.setenv("DEPLOYMENT_ENVIRONMENT", "prd")
    a = otel.atributos_do_recurso()
    assert a["service.name"] == "tenant-d-rca" and a["service.version"] == "0.11.0.dev12"
    assert a["aiops.tenant"] == "tenant-d" and a["aiops.tool"] == "rca"


def test_metricas_em_delta():
    from opentelemetry.sdk.metrics import Counter, Histogram
    from opentelemetry.sdk.metrics.export import AggregationTemporality
    t = otel.temporalidade()
    assert t[Counter] is AggregationTemporality.DELTA and t[Histogram] is AggregationTemporality.DELTA


def test_log_source_do_container(logs, monkeypatch):
    """`log.source` chegava vazio: o Dynatrace só o preenche para log de arquivo, e o nosso é OTLP."""
    monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "k8s.pod.name=p1,k8s.container.name=app")
    otel.evento("diagnostico.decidido", problem="P-1")
    otel.genai_detalhes(None, {"gen_ai.operation.name": "chat"})
    assert {dict(r.attributes)["log.source"] for r in _registros(logs)} == {"rca/app"}


def test_log_source_tambem_fora_do_handler(monkeypatch):
    """O `http.server.request.exception` da instrumentacao sai pela API de logs, sem o handler."""
    from opentelemetry.sdk._logs import LoggerProvider
    from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor

    monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "k8s.pod.name=p1,k8s.container.name=c1")
    exp = InMemoryLogRecordExporter()
    lp = LoggerProvider()
    lp.add_log_record_processor(otel.processador_de_fonte())
    lp.add_log_record_processor(SimpleLogRecordProcessor(exp))
    lp.get_logger("opentelemetry.instrumentation.asgi").emit(
        event_name="http.server.request.exception", attributes={"exception.type": "X"})
    lp.get_logger("x").emit(event_name="ja.tem", attributes={"log.source": "outro/fonte"})
    fontes = [dict(r.log_record.attributes)["log.source"] for r in exp.get_finished_logs()]
    assert fontes == [f"{otel.TOOL}/c1", "outro/fonte"]
    nomes = [dict(r.log_record.attributes).get("event.name") for r in exp.get_finished_logs()]
    assert nomes == ["http.server.request.exception", "ja.tem"]
