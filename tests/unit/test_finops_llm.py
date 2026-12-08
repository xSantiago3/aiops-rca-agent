"""FinOps de LLM: medir pela convencao GenAI e nao gastar com o que ninguem ve.

Tres garantias, e o teste de cada uma:

1. O LLM NAO roda no alerta que a regua ja decidiu nao entregar -- e RODA em todos os outros
   casos. O espiao no `_diagnose_llm` e a prova; o resto e consequencia.
2. Toda chamada de chat gera um span CLIENT `chat <modelo>` com os `gen_ai.*` da convencao, o
   proposito e os tokens (inclusive cache e raciocinio), sem deixar de escrever os `llm.*` antigos.
3. O alerta que o throttle diario vai calar nao chega a ser diagnosticado.
"""
from __future__ import annotations

import types

import pytest

from rca_agent import alerts, llm, otel
from rca_agent.api import dynatrace_webhook
from rca_agent.models import HEURISTIC_MARKER, Criticidade, Diagnosis
from rca_agent.tools import teams

_JANELA_1H = {"from": "2026-09-29T09:00:00Z", "to": "2026-09-29T10:00:00Z"}
_REC = {"display_id": "P-1", "event.name": "Failure rate increase", "event.status": "ACTIVE",
        "event.category": "ERROR"}


def _ctx(reqs=10000, erros=0, basal=1.0, rt=1000.0, coleta=None):
    """Contexto que a regua de verdade classifica: com 0 erro e latencia normal, sai INFO."""
    return {"problem": _REC,
            "service_health": {"requests": {"sum": reqs, "max": reqs}, "failures": {"sum": erros, "max": erros},
                               "response_time": {"avg": rt, "max": rt * 2}},
            "baseline": {"failure_rate_avg_pct": basal, "response_time_median": 1000.0},
            "window": _JANELA_1H, "affected_entities": [{"id": "SERVICE-1", "type": "SERVICE"}],
            "coleta": coleta or {"service_health": "ok", "baseline": "ok", "recurrence": "ok"}}


def _filtros(somente_acionavel=True, llm_so_no_entregavel=True):
    real = alerts.get_config()
    flt = types.SimpleNamespace(**{**vars(real.alerts.filters), "somente_acionavel": somente_acionavel,
                                   "llm_so_no_entregavel": llm_so_no_entregavel})
    return types.SimpleNamespace(alerts=types.SimpleNamespace(**{**vars(real.alerts), "filters": flt}),
                                 settings=real.settings, llm=real.llm)


@pytest.fixture
def espiao(monkeypatch):
    """Troca o LLM por um espiao e a coleta por um contexto fixo. Devolve as chamadas e os eventos."""
    chamadas, eventos = [], []

    def _llm(context):
        chamadas.append(context)
        return Diagnosis(hypothesis="texto do LLM", confidence=0.9)

    monkeypatch.setattr(alerts, "_diagnose_llm", _llm)
    monkeypatch.setattr(alerts, "_should_escalate", lambda d, c: False)
    monkeypatch.setattr(otel, "evento", lambda nome, **kw: eventos.append((nome, kw)))
    return types.SimpleNamespace(chamadas=chamadas, eventos=eventos)


def _decidido(eventos) -> dict:
    return next(kw for nome, kw in eventos if nome == "diagnostico.decidido")


class TestReguaAntesDoLLM:
    def test_info_com_coletas_ok_nao_chama_o_llm(self, monkeypatch, espiao):
        monkeypatch.setattr(alerts, "_enrich", lambda rec: _ctx())
        d, _ = alerts.diagnose_with_context(_REC)
        assert espiao.chamadas == []
        assert d.origem == "pre_filtrado"
        assert d.criticidade.nivel == "INFO" and not d.criticidade.entregavel
        assert _decidido(espiao.eventos)["origem"] == "pre_filtrado"

    def test_pre_filtrado_nao_se_passa_por_llm_fora_do_ar(self, monkeypatch, espiao):
        """A marca HEURISTIC_MARKER e o sinal de "LLM indisponivel" do gate de regressao. O LLM
        estava de pe e nao foi chamado de proposito: a marca nao pode aparecer."""
        monkeypatch.setattr(alerts, "_enrich", lambda rec: _ctx())
        d, _ = alerts.diagnose_with_context(_REC)
        assert HEURISTIC_MARKER not in d.hypothesis
        assert all(HEURISTIC_MARKER not in s.detalhe for s in d.drilldown)
        assert "não analisada pelo LLM" in d.drilldown[-1].detalhe

    def test_atencao_do_eixo_de_erro_tambem_nao_chama(self, monkeypatch, espiao):
        monkeypatch.setattr(alerts, "_enrich", lambda rec: _ctx(erros=150, basal=1.0))
        d, _ = alerts.diagnose_with_context(_REC)
        assert (d.criticidade.nivel, d.criticidade.regra) == ("ATENCAO", 6)
        assert espiao.chamadas == []

    def test_entregavel_chama_o_llm(self, monkeypatch, espiao):
        monkeypatch.setattr(alerts, "_enrich", lambda rec: _ctx(rt=25000))     # 25x a mediana: ERRO
        d, _ = alerts.diagnose_with_context(_REC)
        assert d.criticidade.entregavel
        assert len(espiao.chamadas) == 1 and d.origem == "llm"

    def test_atencao_de_latencia_e_entregavel_e_chama(self, monkeypatch, espiao):
        monkeypatch.setattr(alerts, "_enrich", lambda rec: _ctx(rt=9600))
        d, _ = alerts.diagnose_with_context(_REC)
        assert d.criticidade.nivel == "ATENCAO" and d.criticidade.entregavel
        assert len(espiao.chamadas) == 1

    def test_nao_avaliada_chama_o_llm(self, monkeypatch, espiao):
        """None e entregue ao Teams (falha aberta), entao precisa do texto."""
        monkeypatch.setattr(alerts, "_enrich", lambda rec: _ctx(reqs=0))
        d, _ = alerts.diagnose_with_context(_REC)
        assert d.criticidade is None and len(espiao.chamadas) == 1

    @pytest.mark.parametrize("coleta", [
        {"service_health": "vazio", "baseline": "ok"},
        {"service_health": "ok", "baseline": "desligado"},
    ])
    def test_coleta_que_o_escalonamento_pode_preencher_chama(self, monkeypatch, espiao, coleta):
        """O escalonamento preenche service_health/baseline vazios, e a regua recalcula: o nivel
        de antes do LLM nao e o final, entao nao da para decidir sem ele."""
        monkeypatch.setattr(alerts, "_enrich", lambda rec: _ctx(coleta=coleta))
        alerts.diagnose_with_context(_REC)
        assert len(espiao.chamadas) == 1

    def test_filtro_do_teams_desligado_chama(self, monkeypatch, espiao):
        """Com somente_acionavel=false tudo vai ao Teams, entao tudo precisa do LLM."""
        monkeypatch.setattr(alerts, "_enrich", lambda rec: _ctx())
        cfg = _filtros(somente_acionavel=False)
        monkeypatch.setattr(alerts, "get_config", lambda: cfg)
        alerts.diagnose_with_context(_REC)
        assert len(espiao.chamadas) == 1

    def test_interruptor_desliga_o_pre_filtro(self, monkeypatch, espiao):
        monkeypatch.setattr(alerts, "_enrich", lambda rec: _ctx())
        cfg = _filtros(llm_so_no_entregavel=False)
        monkeypatch.setattr(alerts, "get_config", lambda: cfg)
        alerts.diagnose_with_context(_REC)
        assert len(espiao.chamadas) == 1

    def test_harness_de_regressao_sempre_chama(self, monkeypatch, espiao):
        """eval/sidebyside.py mede o texto do LLM: passa pre_filtro=False."""
        monkeypatch.setattr(alerts, "_enrich", lambda rec: _ctx())
        d, _ = alerts.diagnose_with_context(_REC, pre_filtro=False)
        assert len(espiao.chamadas) == 1 and d.origem == "llm"

    def test_pre_filtrado_sobrevive_a_heuristica_quebrada(self, monkeypatch, espiao):
        """A cadeia heuristica so rodava com o LLM fora; agora roda em metade dos alertas. Se ela
        quebrar num formato inesperado, o alerta nao pode sumir sem o evento de decisao."""
        monkeypatch.setattr(alerts, "_enrich", lambda rec: _ctx())

        def _quebra(rec, context=None):
            raise KeyError("max")
        monkeypatch.setattr(alerts, "_diagnose_heuristic", _quebra)
        d, _ = alerts.diagnose_with_context(_REC)
        assert d.origem == "pre_filtrado" and espiao.chamadas == []
        assert _decidido(espiao.eventos)["origem"] == "pre_filtrado"

    def test_proposito_das_chamadas(self, monkeypatch):
        """diagnose no primeiro passe, rediagnose na re-sintese do escalonamento."""
        import rca_agent.agents.investigation_subagent as sub
        vistos = []
        monkeypatch.setattr(alerts, "_enrich", lambda rec: _ctx(reqs=0))

        def _llm(context):
            vistos.append(llm._PROPOSITO.get())
            return Diagnosis(hypothesis="x", confidence=0.1 if len(vistos) == 1 else 0.9)
        monkeypatch.setattr(alerts, "_diagnose_llm", _llm)
        monkeypatch.setattr(alerts, "_should_escalate", lambda d, c: True)
        monkeypatch.setattr(sub, "run_investigation", lambda rec, ctx, max_calls=None: {
            "escalated": [{"tool": "spans", "observacao": [1]}], "tools_used": ["spans"]})
        alerts.diagnose_with_context(_REC)
        assert vistos[:2] == ["diagnose", "rediagnose"]


# --------------------------------------------------------------------------- #
# Convencao GenAI no ponto unico de chamada
# --------------------------------------------------------------------------- #
class _Resp:
    def __init__(self, usage=None, meta=None, content="{}"):
        self.content = content
        self.usage_metadata = usage
        self.response_metadata = meta or {}


class _Modelo:
    def __init__(self, resp=None, erro=None):
        self.resp, self.erro = resp, erro

    def invoke(self, _messages):
        if self.erro:
            raise self.erro
        return self.resp


def _cfg_llm(com_reserva=False):
    chat = types.SimpleNamespace(provider="azure_openai", model="gpt-5.6", temperature=0.0,
                                 base_url=lambda: "")
    fb = types.SimpleNamespace(provider="anthropic", model="claude", temperature=0.0,
                               base_url=lambda: "") if com_reserva else None
    return types.SimpleNamespace(llm=types.SimpleNamespace(chat=chat, chat_fallback=fb),
                                 settings=types.SimpleNamespace(
                                     azure_openai_endpoint="https://aoai.example.com/"))


@pytest.fixture
def spans(monkeypatch):
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    exp = InMemorySpanExporter()
    prov = TracerProvider()
    prov.add_span_processor(SimpleSpanProcessor(exp))
    monkeypatch.setattr(otel, "tracer", lambda: prov.get_tracer("teste"))
    monkeypatch.setattr(llm, "get_config", lambda: _cfg_llm())
    return exp


_USO = {"input_tokens": 7000, "output_tokens": 500,
        "input_token_details": {"cache_read": 4096}, "output_token_details": {"reasoning": 320}}


class TestSpanGenAI:
    def test_span_client_com_atributos_da_convencao(self, monkeypatch, spans):
        from opentelemetry.trace import SpanKind
        monkeypatch.setattr(llm, "get_chat_model", lambda: _Modelo(_Resp(_USO, {
            "model_name": "gpt-5.6-2026-07-09", "finish_reason": "stop", "id": "chatcmpl-1"})))
        llm.invoke_chat([("user", "x")], purpose="diagnose")
        (sp,) = spans.get_finished_spans()
        a = sp.attributes
        assert sp.name == "chat gpt-5.6" and sp.kind == SpanKind.CLIENT
        assert a["gen_ai.operation.name"] == "chat"
        assert a["gen_ai.provider.name"] == "azure.ai.openai"
        assert a["gen_ai.request.model"] == "gpt-5.6"
        assert a["gen_ai.response.model"] == "gpt-5.6-2026-07-09"
        assert a["gen_ai.usage.input_tokens"] == 7000 and a["gen_ai.usage.output_tokens"] == 500
        assert a["gen_ai.usage.cache_read.input_tokens"] == 4096
        assert a["gen_ai.usage.reasoning.output_tokens"] == 320
        assert a["server.address"] == "aoai.example.com" and a["server.port"] == 443
        assert a["aiops.purpose"] == "diagnose"
        assert tuple(a["gen_ai.response.finish_reasons"]) == ("stop",)

    def test_escrita_dupla_dos_nomes_antigos(self, monkeypatch, spans):
        """As consultas e o painel de hoje leem `llm.tokens.*`: continuam funcionando."""
        monkeypatch.setattr(llm, "get_chat_model", lambda: _Modelo(_Resp(_USO)))
        llm.invoke_chat([("user", "x")])
        a = spans.get_finished_spans()[0].attributes
        assert (a["llm.tokens.entrada"], a["llm.tokens.saida"], a["llm.tokens.total"]) == (7000, 500, 7500)
        assert a["llm.model"] == "gpt-5.6" and a["llm.tentativa"] == "primário"

    def test_conteudo_nunca_vai_para_o_span(self, monkeypatch, spans):
        """input/output.messages sao opt-in na spec e levam PII do cliente."""
        monkeypatch.setattr(llm, "get_chat_model", lambda: _Modelo(_Resp(_USO, content="CPF 123")))
        llm.invoke_chat([("user", "response.body com CPF 123")])
        a = spans.get_finished_spans()[0].attributes
        assert not any(k.endswith((".messages", "system_instructions")) for k in a)
        assert "CPF 123" not in repr(dict(a))

    def test_proposito_vem_do_contexto_e_o_explicito_vence(self, monkeypatch, spans):
        monkeypatch.setattr(llm, "get_chat_model", lambda: _Modelo(_Resp(_USO)))
        with llm.proposito("rediagnose"):
            llm.invoke_chat([("user", "x")])
            llm.invoke_chat([("user", "x")], purpose="plan")
        llm.invoke_chat([("user", "x")])
        assert [s.attributes["aiops.purpose"] for s in spans.get_finished_spans()] == [
            "rediagnose", "plan", "desconhecido"]

    def test_falha_marca_error_type_e_tenta_a_reserva(self, monkeypatch, spans):
        monkeypatch.setattr(llm, "get_config", lambda: _cfg_llm(com_reserva=True))
        monkeypatch.setattr(llm, "get_chat_model", lambda: _Modelo(erro=TimeoutError("lento")))
        monkeypatch.setattr(llm, "get_chat_model_fallback", lambda: _Modelo(_Resp(_USO)))
        llm.invoke_chat([("user", "x")])
        primario, reserva = spans.get_finished_spans()
        assert primario.attributes["error.type"] == "TimeoutError"
        assert reserva.name == "chat claude" and reserva.attributes["llm.tentativa"] == "reserva"

    def test_so_primario_nao_tenta_a_reserva(self, monkeypatch, spans):
        """O healthcheck testa o PRIMARIO: a reserva responder esconderia a falha dele."""
        monkeypatch.setattr(llm, "get_config", lambda: _cfg_llm(com_reserva=True))
        monkeypatch.setattr(llm, "get_chat_model", lambda: _Modelo(erro=RuntimeError("fora")))
        reserva = []
        monkeypatch.setattr(llm, "get_chat_model_fallback", lambda: reserva.append(1) or _Modelo(_Resp(_USO)))
        with pytest.raises(RuntimeError):
            llm.invoke_chat([("user", "x")], purpose="healthcheck", so_primario=True)
        assert reserva == []

    def test_contador_leva_o_proposito(self, monkeypatch, spans):
        contados = []
        monkeypatch.setattr(otel, "contar_tokens",
                            lambda e, s, m="", proposito="": contados.append((e, s, m, proposito)))
        monkeypatch.setattr(llm, "get_chat_model", lambda: _Modelo(_Resp(_USO)))
        llm.invoke_chat([("user", "x")], purpose="plan")
        assert contados == [(7000, 500, "gpt-5.6", "plan")]


class TestUsoDeTokens:
    def test_formato_padrao_do_langchain(self):
        assert llm.uso_de_tokens(_Resp(_USO)) == {
            "entrada": 7000, "saida": 500, "total": 7500, "cache_leitura": 4096, "raciocinio": 320}

    def test_formato_antigo_do_azure(self):
        meta = {"token_usage": {"prompt_tokens": 100, "completion_tokens": 20,
                                "prompt_tokens_details": {"cached_tokens": 64},
                                "completion_tokens_details": {"reasoning_tokens": 8}}}
        assert llm.uso_de_tokens(_Resp(None, meta)) == {
            "entrada": 100, "saida": 20, "total": 120, "cache_leitura": 64, "raciocinio": 8}

    def test_cache_zero_nao_aparece(self):
        u = {"input_tokens": 10, "output_tokens": 2, "input_token_details": {"cache_read": 0}}
        assert llm.uso_de_tokens(_Resp(u)) == {"entrada": 10, "saida": 2, "total": 12}

    def test_sem_uso_devolve_vazio(self):
        assert llm.uso_de_tokens(_Resp(None)) == {}


# --------------------------------------------------------------------------- #
# Throttle antes do diagnostico
# --------------------------------------------------------------------------- #
def _cfg_throttle(dry_run=False, limite=3):
    return types.SimpleNamespace(settings=types.SimpleNamespace(dry_run=dry_run),
                                 alerts=types.SimpleNamespace(dedupe=types.SimpleNamespace(daily_limit=limite)))


class TestSilenciadoPeloThrottle:
    def test_no_limite_cala(self, monkeypatch):
        monkeypatch.setattr(teams, "get_config", lambda: _cfg_throttle())
        monkeypatch.setattr(teams.dedupe, "count_today", lambda p: 3)
        assert teams.silenciado_pelo_throttle(object()) == (True, 3, 3)

    def test_abaixo_do_limite_nao_cala(self, monkeypatch):
        monkeypatch.setattr(teams, "get_config", lambda: _cfg_throttle())
        monkeypatch.setattr(teams.dedupe, "count_today", lambda p: 2)
        assert teams.silenciado_pelo_throttle(object())[0] is False

    def test_dry_run_nunca_cala_nem_le_o_store(self, monkeypatch):
        """Como no send: em dry-run o throttle nao conta nem cala."""
        monkeypatch.setattr(teams, "get_config", lambda: _cfg_throttle(dry_run=True))

        def _nao_le(p):
            raise AssertionError("leu o store em dry-run")
        monkeypatch.setattr(teams.dedupe, "count_today", _nao_le)
        assert teams.silenciado_pelo_throttle(object()) == (False, 0, 3)

    def test_limite_zero_desliga(self, monkeypatch):
        monkeypatch.setattr(teams, "get_config", lambda: _cfg_throttle(limite=0))
        assert teams.silenciado_pelo_throttle(object())[0] is False


class TestWebhookNaoDiagnosticaOQueOThrottleCala:
    def _prepara(self, monkeypatch, calado):
        feito = {"diagnose": 0, "send": 0, "selfheal": 0, "eventos": []}
        problem = types.SimpleNamespace(status="OPEN", problem_id="P-1", severity="ERROR")
        monkeypatch.setattr(dynatrace_webhook.dynatrace_api, "get_problem", lambda d: {"display_id": "P-1"})
        monkeypatch.setattr(dynatrace_webhook, "to_problem", lambda rec: problem)
        monkeypatch.setattr(dynatrace_webhook, "get_config", lambda: types.SimpleNamespace(
            alerts=types.SimpleNamespace(
                filters=types.SimpleNamespace(skip_statuses=["CLOSED"]),
                route=lambda _: types.SimpleNamespace(name="sre"))))
        monkeypatch.setattr(dynatrace_webhook.teams, "silenciado_pelo_throttle",
                            lambda p: (calado, 3 if calado else 0, 3))
        monkeypatch.setattr(dynatrace_webhook.otel, "evento", lambda n, **kw: feito["eventos"].append(n))

        def _diag(rec):
            feito["diagnose"] += 1
            return Diagnosis(hypothesis="h", criticidade=Criticidade(nivel="ERRO", regra=4)), {}

        def _send(target, p, d):
            feito["send"] += 1
            return types.SimpleNamespace(problem_id="P-1", sent=True, dry_run=False)

        monkeypatch.setattr(dynatrace_webhook, "diagnose_with_context", _diag)
        monkeypatch.setattr(dynatrace_webhook.teams, "send", _send)
        monkeypatch.setattr(dynatrace_webhook.selfheal, "enabled", lambda: True)
        monkeypatch.setattr(dynatrace_webhook.selfheal, "enviar",
                            lambda p, d, c: feito.__setitem__("selfheal", feito["selfheal"] + 1) or "ok")
        return feito

    def test_calado_nao_coleta_nao_chama_llm_nem_self_healing(self, monkeypatch):
        feito = self._prepara(monkeypatch, calado=True)
        dynatrace_webhook._process({"display_id": "P-1"})
        assert (feito["diagnose"], feito["send"], feito["selfheal"]) == (0, 0, 0)
        assert "alerta.silenciado_pelo_throttle" in feito["eventos"]

    def test_nao_calado_segue_o_fluxo(self, monkeypatch):
        feito = self._prepara(monkeypatch, calado=False)
        dynatrace_webhook._process({"display_id": "P-1"})
        assert (feito["diagnose"], feito["send"], feito["selfheal"]) == (1, 1, 1)
