"""As decisoes de uma revisao da regua (replay sobre alertas antigos), uma classe por decisao.

1. O +1 "servico sustenta jornada" (veredito em prosa do grafo) SAIU.
2. A ATENCAO do eixo de LATENCIA e entregue no Teams; a do eixo de erro, nao.
3. A regua nao avaliada (None) continua passando -- e agora sempre diz POR QUE.
4. Coletor que a regua le e falhou da None, nunca nivel sobre dado parcial.
"""
import sys
import types

import pytest

from rca_agent import alerts, criticidade
from rca_agent.models import Criticidade, Diagnosis, DynatraceProblem
from rca_agent.tools import dynatrace_api, selfheal, teams
from rca_agent.tools.base import ToolError

_JANELA_1H = {"from": "2026-09-29T09:00:00Z", "to": "2026-09-29T10:00:00Z"}
_REC = {"event.name": "Response time degradation", "event.status": "ACTIVE"}


def _ctx(reqs=10000, erros=0, basal=1.0, rt=1000.0, rt_basal=1000.0, coleta=None, **extra):
    c = {"service_health": {"requests": {"sum": reqs}, "failures": {"sum": erros}, "response_time": {"avg": rt}},
         "baseline": {"failure_rate_avg_pct": basal, "response_time_median": rt_basal},
         "window": _JANELA_1H, "affected_entities": [{"id": "SERVICE-1", "type": "SERVICE"}],
         "coleta": coleta or {"service_health": "ok", "baseline": "ok", "recurrence": "ok"}}
    c.update(extra)
    return c


class TestSemOMaisUmDoGrafo:
    def test_classificar_nao_aceita_mais_o_eixo(self):
        """Removido, nao deixado sem efeito: quem ainda passar o argumento quebra alto."""
        with pytest.raises(TypeError):
            criticidade.classificar("svc", 120000, 12000, 0.5, servico_critico=True)

    def test_veredito_do_grafo_nao_muda_o_nivel(self):
        """O kbgraph ainda pode trazer o veredito na resposta em prosa; a regua nao o le mais."""
        sem = alerts._avaliar_criticidade(_REC, _ctx(rt=9600))
        com = alerts._avaliar_criticidade(_REC, _ctx(rt=9600, kbgraph={"criticidade_servico": {
            "critico": True, "jornadas": ["teste-e2e", "checkout"]}}))
        assert (com.nivel, com.ajustes) == (sem.nivel, sem.ajustes)
        assert not any("sustenta jornada" in a for a in com.ajustes)


class TestAtencaoDeLatencia:
    def test_lentidao_9_6x_e_entregue_sem_o_mais_um(self):
        """O caso que motivou a revisao: lentidao 9,6x, zero erro. So tinha card porque o +1 do
        grafo o levava a ERRO. Sem o +1 fica ATENCAO -- e tem de chegar mesmo assim."""
        c = alerts._avaliar_criticidade(_REC, _ctx(rt=9600))
        assert (c.nivel, c.eixo_latencia) == ("ATENCAO", True)
        assert c.entregavel and not c.acionavel

    def test_atencao_do_eixo_de_erro_nao_e_entregue(self):
        """Regra 6 (>= 100 erros/h e 1,5x o basal), latencia normal: continua fora do Teams."""
        c = alerts._avaliar_criticidade(_REC, _ctx(erros=150, basal=1.0))
        assert (c.nivel, c.regra, c.eixo_latencia) == ("ATENCAO", 6, False)
        assert not c.entregavel

    def test_latencia_que_so_acompanha_nao_marca_o_eixo(self):
        """Erro ja deu ATENCAO e a latencia tambem e alta: quem decidiu foi o erro."""
        c = alerts._avaliar_criticidade(_REC, _ctx(erros=150, basal=1.0, rt=6000))
        assert c.nivel == "ATENCAO" and not c.eixo_latencia
        assert any(a.startswith("latencia tambem alta") for a in c.ajustes)

    def test_latencia_de_20x_ja_e_erro(self):
        c = alerts._avaliar_criticidade(_REC, _ctx(rt=25000))
        assert (c.nivel, c.eixo_latencia, c.acionavel) == ("ERRO", True, True)

    def test_marca_do_eixo_e_a_constante_da_regua(self):
        """A entrega depende do texto do ajuste: se a regua mudar a frase, a constante muda junto."""
        _, _, _, aj = criticidade.classificar("svc", 10000, 0, 1.0, horas=1, latencia_desvio=9.6)
        assert aj[0].startswith(criticidade.AJUSTE_LATENCIA)


def _cfg(somente_acionavel=True):
    """O mesmo stub do test_teams (`_cfg_stub`), so com o que o gate le."""
    target = types.SimpleNamespace(name="sre-geral", webhook=lambda: "https://hook.local", webhook_env="TEAMS")
    a = types.SimpleNamespace(
        get_teams_target=lambda n: target,
        teams=types.SimpleNamespace(backend="webhook", outbox_dir="."),
        email=types.SimpleNamespace(to=["a@b.com"]),
        filters=types.SimpleNamespace(skip_statuses=["CLOSED", "RESOLVED"], somente_acionavel=somente_acionavel),
        dedupe=types.SimpleNamespace(daily_limit=3))
    return types.SimpleNamespace(alerts=a, settings=types.SimpleNamespace(
        dry_run=False, dt_email_workflow_id="", subject_tag="", teams_targets_json="", graph_public_url=""))


@pytest.fixture
def _sem_dedupe(monkeypatch):
    monkeypatch.setattr(teams.dedupe, "count_today", lambda problem: 0)
    monkeypatch.setattr(teams.dedupe, "record", lambda problem: None)


@pytest.mark.usefixtures("_sem_dedupe")
class TestFiltroDoTeams:
    def _send(self, monkeypatch, crit):
        enviados = []
        monkeypatch.setattr(teams, "get_config", lambda: _cfg())
        fake = types.ModuleType("httpx")
        fake.post = lambda url, json=None, timeout=None: (enviados.append(1), types.SimpleNamespace(status_code=202, text="ok"))[1]
        monkeypatch.setitem(sys.modules, "httpx", fake)
        p = DynatraceProblem(problem_id="P-1", title="t", severity="ERROR", status="OPEN", url="https://dt/p")
        res = teams.send("sre", p, Diagnosis(hypothesis="h", criticidade=crit))
        return res.sent, enviados

    def test_atencao_de_latencia_chega(self, monkeypatch):
        crit = Criticidade(nivel="ATENCAO", regra=9, eixo_latencia=True, latencia_desvio=9.6)
        assert self._send(monkeypatch, crit) == (True, [1])

    def test_atencao_de_erro_continua_silenciada(self, monkeypatch):
        crit = Criticidade(nivel="ATENCAO", regra=6)
        assert self._send(monkeypatch, crit) == (False, [])

    def test_info_mesmo_com_eixo_de_latencia_nao_chega(self, monkeypatch):
        """`eixo_latencia` so vale para ATENCAO: INFO com a marca (nao deveria existir) fica fora."""
        crit = Criticidade(nivel="INFO", regra=9, eixo_latencia=True)
        assert self._send(monkeypatch, crit) == (False, [])


class TestSelfHealingNaoMuda:
    def test_atencao_de_latencia_nao_vai_ao_self_healing(self):
        """A decisao foi de ENTREGA no Teams. O self-healing recebe so o acionavel (nem a nao
        avaliada vai), e ATENCAO de latencia nao e acionavel."""
        d = Diagnosis(hypothesis="x", criticidade=Criticidade(nivel="ATENCAO", regra=9, eixo_latencia=True))
        assert selfheal.vale_enviar(d) is False


class TestNaoAvaliadaComMotivo:
    def test_sem_volumetria(self):
        ctx = {"window": _JANELA_1H, "affected_entities": [{"id": "HOST-1", "type": "HOST"}],
               "coleta": {"service_health": "desligado", "baseline": "desligado"}}
        assert alerts._avaliar_criticidade_com_motivo(_REC, ctx) == (None, "sem_volumetria")

    def test_regua_indisponivel(self, monkeypatch):
        monkeypatch.setattr(alerts, "criticidade", None)
        assert alerts._avaliar_criticidade_com_motivo(_REC, _ctx()) == (None, "regua_indisponivel")

    def test_regua_falhou(self, monkeypatch):
        def _bomba(*a, **k):
            raise ValueError("x")
        monkeypatch.setattr(alerts.criticidade, "classificar", _bomba)
        assert alerts._avaliar_criticidade_com_motivo(_REC, _ctx()) == (None, "regua_falhou")

    def test_nivel_calculado_nao_tem_motivo(self):
        c, motivo = alerts._avaliar_criticidade_com_motivo(_REC, _ctx())
        assert c is not None and motivo == ""


class TestColetorQueFalhou:
    @pytest.mark.parametrize("chave, status", [("service_health", "timeout"), ("service_health", "erro"),
                                               ("baseline", "timeout"), ("baseline", "sem_permissao")])
    def test_coletor_da_regua_falhou_da_none_com_motivo(self, chave, status):
        """Sem basal, as regras 2, 3 e 5 a 8 nao tem como disparar: o nivel sairia subestimado e o
        filtro o derrubaria. None passa no filtro."""
        coleta = {"service_health": "ok", "baseline": "ok", chave: status}
        ctx = _ctx(erros=400, basal=1.0, coleta=coleta)
        if chave == "baseline":
            ctx["baseline"] = {}
        assert alerts._avaliar_criticidade_com_motivo(_REC, ctx) == (None, f"coletor_falhou:{chave}:{status}")

    def test_basal_que_rodou_e_veio_vazio_nao_e_falha(self):
        """`vazio` = a consulta terminou e nao havia dado: a regua avalia, como sempre avaliou."""
        ctx = _ctx(erros=400, coleta={"service_health": "ok", "baseline": "vazio"})
        ctx["baseline"] = {}
        c, motivo = alerts._avaliar_criticidade_com_motivo(_REC, ctx)
        assert c is not None and motivo == ""

    def test_custom_alert_que_falhou(self):
        ctx = {"window": _JANELA_1H, "affected_entities": [{"id": "ENVIRONMENT-1", "type": "ENVIRONMENT"}],
               "coleta": {"service_health": "desligado", "baseline": "desligado", "custom_alert": "timeout"}}
        assert alerts._avaliar_criticidade_com_motivo(_REC, ctx) == (None, "coletor_falhou:custom_alert:timeout")

    def test_recorrencia_que_falhou_nao_anula_o_nivel(self):
        """Sem recorrencia so o teto cronico (CRITICO -> ERRO) deixa de valer -- e os dois sao
        acionaveis. O nivel sai, com o ajuste a vista."""
        c, motivo = alerts._avaliar_criticidade_com_motivo(
            _REC, _ctx(coleta={"service_health": "ok", "baseline": "ok", "recurrence": "timeout"}))
        assert c is not None and motivo == ""
        assert any(a.startswith("recorrencia nao medida (timeout)") for a in c.ajustes)


class TestColetorEstrito:
    @pytest.fixture
    def dql_quebrado(self, monkeypatch):
        def _boom(q, *a, **k):
            raise ToolError("DQL: timeout no poll.")
        monkeypatch.setattr(dynatrace_api, "dql", _boom)

    @pytest.mark.parametrize("chamada", [
        lambda **k: dynatrace_api.fetch_service_health(["SERVICE-1"], **k),
        lambda **k: dynatrace_api.fetch_baseline(["SERVICE-1"], **k),
        lambda **k: dynatrace_api.fetch_custom_alert_definicao("Timeout - Motor", **k),
    ], ids=["service_health", "baseline", "custom_alert"])
    def test_estrito_levanta_e_o_padrao_engole(self, dql_quebrado, chamada):
        """O padrao segue engolindo: o subagente de investigacao chama os mesmos coletores como
        tools e conta com {} na falha. So a coleta da regua pede estrito."""
        assert chamada() == {}
        with pytest.raises(ToolError):
            chamada(estrito=True)

    def test_falha_estrita_vira_timeout_na_coleta_e_none_na_regua(self, monkeypatch, dql_quebrado):
        """De ponta a ponta no _enrich: o coletor levanta, a coleta marca `timeout` (nao `vazio`),
        e a regua devolve None com o motivo."""
        depth = types.SimpleNamespace(            # o _patch_depth do test_alerts_extra, com a infra ligada
            fetch_logs=False, fetch_traces=False, fetch_infra=True, fetch_changes=False,
            fetch_traces_detail=False, fetch_exceptions=False, fetch_baseline=False,
            baseline_days=7, max_traces=8, max_spans=10, window_padding_min=15, window_max_hours=3)
        monkeypatch.setattr(alerts, "get_config",
                            lambda: types.SimpleNamespace(alerts=types.SimpleNamespace(depth=depth)))
        for nome in ("fetch_service_infra", "fetch_span_breakdown", "fetch_host_health", "fetch_entity_metrics"):
            monkeypatch.setattr(dynatrace_api, nome, lambda *a, **k: {})
        ctx = alerts._enrich({"affected_entity_ids": ["SERVICE-1"], "event.status": "ACTIVE"})
        assert ctx["coleta"]["service_health"] == "timeout"
        assert alerts._avaliar_criticidade_com_motivo(_REC, ctx) == (None, "coletor_falhou:service_health:timeout")


class TestRastroDaDecisao:
    def test_evento_leva_motivo_e_entregavel(self, monkeypatch):
        from rca_agent import otel
        eventos = []
        monkeypatch.setattr(otel, "evento", lambda nome, **kw: eventos.append((nome, kw)))
        d = Diagnosis(hypothesis="h", criticidade=Criticidade(nivel="ATENCAO", regra=9, eixo_latencia=True))
        alerts._registrar_decisao(d, {"problem": {"display_id": "P-1"}})
        d2 = Diagnosis(hypothesis="h", criticidade_motivo="coletor_falhou:baseline:timeout")
        alerts._registrar_decisao(d2, {"problem": {"display_id": "P-2"}})
        (_, a), (_, b) = eventos
        assert (a["acionavel"], a["entregavel"], a["motivo"]) == (False, True, "")
        assert (b["nivel"], b["entregavel"], b["motivo"]) == ("nao_avaliada", True, "coletor_falhou:baseline:timeout")
