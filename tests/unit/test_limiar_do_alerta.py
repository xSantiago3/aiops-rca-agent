"""O limiar do CUSTOM_ALERT: o "> X%" que o dono escreve E o texto do template do detector do Davis.

As DQLs e descricoes abaixo sao sinteticas, no formato que a producao grava (dt.davis.events).
O formato real importa: os fixtures antigos de busca exata do grafo usavam um
formato que a producao nunca gera, e por isso o defeito passou.
"""
import pytest

from rca_agent.tools import dynatrace_api

_PRECOS = """fetch bizevents
| filter matchesPhrase(event.provider,"transaction-log-producer-app")
    and (matchesPhrase(Etapa,"PRICING-TIMEOUT") or matchesPhrase(Etapa,"INICIO-COTACAO"))
    and k8s.namespace.name == "ns"
| fieldsAdd
    is_simul = Etapa == "INICIO-COTACAO",
    is_timeout = Etapa == "PRICING-TIMEOUT"
| makeTimeseries
    simulacoes = countIf(is_simul),
    timeouts = countIf(is_timeout), interval: 60000ms
| fieldsAdd porcentagem = 100.0 * timeouts[] / simulacoes[]
| fieldsRemove simulacoes, timeouts"""

_RISCOS = _PRECOS.replace("PRICING-TIMEOUT", "SCORING-TIMEOUT").replace(
    "porcentagem = 100.0 * timeouts[] / simulacoes[]",
    "porcentagem = if(simulacoes[] >= 20, 100.0 * timeouts[] / simulacoes[], else: 0.0)")

_HOST = """fetch spans
| search "UnknownHostException"
| makeTimeseries total=count(), time:start_time, interval: 60000ms"""

_TEMPLATE = ("❗Teste - Acionar em horário comercial\n**Alert description:**\nAn anomaly was detected on "
             "{metricname}. Within the sliding window, 5 violation samples were detected that were "
             "above the threshold of %s.")
_DONO = "SCORING-TIMEOUT > 5% com volume >= 20 req/min (8 de 15 min). Gap envio vs retorno."

# 4 minutos: o 3o tem 10 simulacoes, abaixo do piso de 20 do Motor de Riscos
_SERIE = [{"simulacoes": [100, 50, 10, 40], "timeouts": [10, 5, 9, 4]}]


def _dql(monkeypatch, consulta, descricao, serie=_SERIE):
    chamadas = []

    def falso(q):
        chamadas.append(q)
        if q.startswith("fetch dt.davis.events"):
            return [{"dt.query": consulta, "event.description": descricao}]
        return serie

    monkeypatch.setattr(dynatrace_api, "_safe_dql", falso)
    return chamadas


class TestTemplateDoDavis:
    def test_motor_de_precos_passa_a_ser_avaliado(self, monkeypatch):
        """Antes: {} -- e em producao a coleta saia sempre `vazio`, nunca `ok`."""
        _dql(monkeypatch, _PRECOS, _TEMPLATE % "2")
        r = dynatrace_api.fetch_custom_alert_definicao("Timeout - Motor de Preços")
        assert (r["limiar_pct"], r["limiar_fonte"]) == (2.0, "template_davis")
        assert (r["volume"], r["erros"]) == (200, 28), "sem piso declarado, conta todo minuto"
        assert r["taxa_pct"] == 14.0

    def test_limiar_decimal(self, monkeypatch):
        _dql(monkeypatch, _PRECOS, _TEMPLATE % "2.5")
        assert dynatrace_api.fetch_custom_alert_definicao("x")["limiar_pct"] == 2.5

    def test_contagem_pura_nao_vira_porcentagem(self, monkeypatch):
        """Host Nao Encontrado: 4336.83 e contagem de spans, nao %. E nem roda a DQL do alerta."""
        chamadas = _dql(monkeypatch, _HOST, _TEMPLATE % "4336.83")
        assert dynatrace_api.fetch_custom_alert_definicao("Host Não Encontrado") == {}
        assert len(chamadas) == 1

    @pytest.mark.parametrize("consulta", [
        _PRECOS.replace("| fieldsRemove simulacoes, timeouts", "| fieldsRemove simulacoes"),
        _PRECOS.replace("\n| fieldsRemove simulacoes, timeouts", ""),
    ], ids=["contagem-viva", "sem-fieldsRemove"])
    def test_serie_analisada_nao_e_so_a_porcentagem(self, monkeypatch, consulta):
        """O detector analisa o que a DQL devolve. Sobrou contagem? O limiar pode ser dela."""
        _dql(monkeypatch, consulta, _TEMPLATE % "2")
        assert dynatrace_api.fetch_custom_alert_definicao("x") == {}

    def test_abaixo_do_limiar_fica_de_fora(self, monkeypatch):
        _dql(monkeypatch, _PRECOS, (_TEMPLATE % "2").replace("above", "below"))
        assert dynatrace_api.fetch_custom_alert_definicao("x") == {}


class TestTextoDoDono:
    def test_motor_de_riscos_continua_igual(self, monkeypatch):
        """O formato que ja funcionava: limiar do texto, piso de 20 do alerta respeitado."""
        _dql(monkeypatch, _RISCOS, _DONO)
        r = dynatrace_api.fetch_custom_alert_definicao("Timeout - Motor de Riscos")
        assert (r["limiar_pct"], r["limiar_fonte"]) == (5.0, "descricao")
        assert (r["volume"], r["erros"]) == (190, 19)

    def test_texto_do_dono_vence_o_template(self, monkeypatch):
        _dql(monkeypatch, _PRECOS, "> 3% de timeout. " + _TEMPLATE % "2")
        r = dynatrace_api.fetch_custom_alert_definicao("x")
        assert (r["limiar_pct"], r["limiar_fonte"]) == (3.0, "descricao")

    def test_sem_limiar_nenhum(self, monkeypatch):
        _dql(monkeypatch, _PRECOS, "Alerta de timeout do motor.")
        assert dynatrace_api.fetch_custom_alert_definicao("x") == {}

    def test_a_dql_que_roda_nao_tem_fieldsRemove_e_tem_janela(self, monkeypatch):
        chamadas = _dql(monkeypatch, _PRECOS, _TEMPLATE % "2")
        dynatrace_api.fetch_custom_alert_definicao("x", "from:now()-30m")
        assert "fieldsRemove" not in chamadas[1]
        assert chamadas[1].startswith("fetch bizevents, from:now()-30m")
