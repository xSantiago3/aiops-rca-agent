"""Card enxuto: 🛠 Faça agora (determinístico, com comando pronto) e "Sem dado de" (o que não deu para ver).

Os passos do LLM saíram do card por serem genéricos. Estes voltam como REGRA:
cada um só aparece quando um sinal coletado o sustenta, e nenhum inventa DQL.
"""
import json
import types

import pytest

from rca_agent import alerts
from rca_agent.models import Diagnosis, DynatraceProblem
from rca_agent.tools import teams


@pytest.fixture(autouse=True)
def _depth(monkeypatch):
    depth = types.SimpleNamespace(deploy_proximity_hours=2.0)
    monkeypatch.setattr(alerts, "get_config", lambda: types.SimpleNamespace(alerts=types.SimpleNamespace(depth=depth)))


def _troca(**kw):
    base = {"workload": "core-payment-app", "ns": "pagamentos", "versao": "3.51.10", "versao_anterior": "3.51.6",
            "evento": "troca", "gap_h": 1.0, "papel": "afetado"}
    base.update(kw)
    return base


class TestPassos:
    def test_deploy_perto_do_alerta_vira_rollback_com_comando(self):
        passos = alerts._build_passos({"deploy_context": [_troca()]}, Diagnosis(hypothesis="h"))
        assert passos == ["Avaliar rollback de 3.51.10 → 3.51.6: `kubectl -n pagamentos rollout undo deployment/core-payment-app`"]

    def test_sem_versao_anterior_so_o_historico(self):
        passos = alerts._build_passos({"deploy_context": [_troca(versao_anterior=None)]}, Diagnosis(hypothesis="h"))
        assert passos == ["Ver o histórico de versões antes de reverter: `kubectl -n pagamentos rollout history deployment/core-payment-app`"]

    @pytest.mark.parametrize("linha", [
        _troca(evento="estavel", gap_h=1200), _troca(gap_h=30), _troca(gap_h=-1), _troca(evento="restart")])
    def test_deploy_que_nao_e_suspeito_NAO_sugere_rollback(self, linha):
        assert alerts._build_passos({"deploy_context": [linha]}, Diagnosis(hypothesis="h")) == []

    def test_regressao_confirmada_sugere_mesmo_longe(self):
        ctx = {"deploy_context": [_troca(gap_h=30)], "deploy_impact": {"situacao": "regressão confirmada"}}
        assert alerts._build_passos(ctx, Diagnosis(hypothesis="h"))[0].startswith("Avaliar rollback")

    def test_excecao_do_servico_chamado(self):
        ctx = {"downstream": [{"address": "gw-kong", "status": 504, "count": 12},
                              {"address": "core-limits-app", "status": 500, "callee_exception": "PSQLException: timeout"}]}
        assert alerts._build_passos(ctx, Diagnosis(hypothesis="h")) == [
            "A exceção de origem está no serviço chamado `core-limits-app` (PSQLException: timeout): começar por ele"]

    def test_pod_sem_memoria_vira_describe(self):
        ctx = {"deploy_context": [_troca(evento="estavel", gap_h=500)],
               "k8s_events": [{"reason": "OOMKilling", "objeto": "pod/x", "count": 3}]}
        assert alerts._build_passos(ctx, Diagnosis(hypothesis="h")) == [
            "Ver reinícios, limites e probes: `kubectl -n pagamentos describe deployment/core-payment-app`"]

    def test_evento_k8s_sem_saber_o_deployment_nao_inventa_comando(self):
        ctx = {"k8s_events": [{"reason": "OOMKilling"}]}
        assert alerts._build_passos(ctx, Diagnosis(hypothesis="h")) == []

    def test_codigo_conhecido_vira_passo_com_link(self):
        d = Diagnosis(hypothesis="h", codigo=[{"classe": "ProposalService", "metodo": "listOrdersInCore",
                                               "arquivo": "ProposalService.java", "linha": 260, "url": "https://ado/x"}])
        assert alerts._build_passos({}, d) == [
            "Ler `ProposalService.listOrdersInCore` em [ProposalService.java:260](https://ado/x)"]

    def test_consulta_do_custom_alert_e_a_real_e_cortada(self):
        dql = "fetch logs | filter contains(content, \"timeout\")\n| summarize c = count() " + "x" * 400
        passos = alerts._build_passos({"custom_alert": {"consulta": dql}}, Diagnosis(hypothesis="h"))
        assert passos[0].startswith('Rodar a consulta do próprio alerta: `fetch logs | filter contains(content, "timeout") | summarize')
        assert passos[0].endswith("…`") and len(passos[0]) < 300

    def test_no_maximo_tres_na_ordem_de_prioridade(self):
        ctx = {"deploy_context": [_troca()], "downstream": [{"address": "a", "callee_exception": "E"}],
               "k8s_events": [{"reason": "CrashLoopBackOff"}], "custom_alert": {"consulta": "fetch logs"}}
        d = Diagnosis(hypothesis="h", codigo=[{"classe": "C", "metodo": "m", "arquivo": "C.java", "linha": 1}])
        passos = alerts._build_passos(ctx, d)
        assert len(passos) == 3
        assert passos[0].startswith("Avaliar rollback") and "serviço chamado" in passos[1] and "describe" in passos[2]


class TestLacunas:
    def test_agrupa_por_motivo_e_ignora_vazio_e_desligado(self):
        coleta = {"error_logs": "timeout", "spans": "timeout", "k8s_events": "sem_permissao", "baseline": "vazio",
                  "host_health": "desligado", "exceptions": "erro", "exception_events": "erro",
                  "custom_alert": "timeout", "service_health": "ok"}
        assert alerts._build_lacunas({"coleta": coleta}) == (
            "logs de erro, spans (timeout) · exceções (erro) · eventos k8s (sem permissão)")

    def test_tudo_ok_sem_lacuna(self):
        assert alerts._build_lacunas({"coleta": {"spans": "ok", "baseline": "vazio"}}) == ""


class TestNoCard:
    def _card(self, **kw):
        p = DynatraceProblem(problem_id="P-1", title="t", severity="ERROR", status="OPEN")
        return teams.build_card(p, Diagnosis(hypothesis="h", **kw))

    def test_faca_agora_numerado_e_visivel(self):
        card = self._card(passos=["um `kubectl a`", "dois"])
        texto = json.dumps(card, ensure_ascii=False)
        assert "🛠 Faça agora" in texto and "1. um `kubectl a`" in texto and "2. dois" in texto
        bloco = next(b for b in card["body"] if "Faça agora" in json.dumps(b, ensure_ascii=False))
        assert bloco.get("isVisible", True) is True

    def test_sem_passo_sem_bloco(self):
        assert "Faça agora" not in json.dumps(self._card(), ensure_ascii=False)

    def test_metricas_com_teto(self):
        card = self._card(metrics={f"m{i}": str(i) for i in range(30)})
        fatos = [f for b in card["body"] if b.get("id") == "sec_metrics" for f in b.get("facts", [])]
        if not fatos:   # a seção pode vir num Container com o FactSet dentro
            fatos = [f for b in card["body"] if b.get("id") == "sec_metrics"
                     for it in b.get("items", []) for f in it.get("facts", [])]
        assert len(fatos) == teams._MAX_METRICAS
