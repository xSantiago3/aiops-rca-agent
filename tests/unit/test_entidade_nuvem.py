# test_entidade_nuvem.py
"""Afetado que NAO e servico nem host: metricas descobertas, e o card explicando o vazio.

Nasceu de um alerta "Azure App Service memory percentage" cujo afetado era um
CUSTOM_DEVICE: nenhum coletor filtrava por esse tipo, o diagnostico saiu com 1 sinal e o
card chegou vazio ao Teams -- embora a entidade tivesse cinco metricas com dado,
incluindo a do proprio alerta.
"""
import pytest

from rca_agent import alerts
from rca_agent.tools import dynatrace_api


class TestDimensaoPorTipo:
    def test_deriva_a_dimensao_do_prefixo_do_id(self):
        assert dynatrace_api._dimensao("CUSTOM_DEVICE-ABC") == "dt.entity.custom_device"
        assert dynatrace_api._dimensao("HOST-1") == "dt.entity.host"
        assert dynatrace_api._dimensao("SERVICE-9") == "dt.entity.service"

    def test_tipo_desconhecido_nao_inventa_dimensao(self):
        assert dynatrace_api._dimensao("COISA_NOVA-1") == ""


class TestFetchEntityMetrics:
    def test_sem_id_nao_consulta(self, monkeypatch):
        monkeypatch.setattr(dynatrace_api, "_safe_dql",
                            lambda q: pytest.fail("sem entidade nao ha o que consultar"))
        assert dynatrace_api.fetch_entity_metrics([]) == {}

    def test_tipo_desconhecido_nao_consulta(self, monkeypatch):
        monkeypatch.setattr(dynatrace_api, "_safe_dql",
                            lambda q: pytest.fail("sem dimensao conhecida nao se monta filtro"))
        assert dynatrace_api.fetch_entity_metrics(["COISA-1"]) == {}

    def test_descobre_a_metrica_e_resume(self, monkeypatch):
        vistas = []

        def fake(q):
            vistas.append(q)
            if "summarize" in q:      # 1a fase: quais metricas existem
                return [{"metric.key": "cloud.azure.microsoft_web.serverfarms.memorypercentage",
                         "amostras": 174}]
            return [{"v": [10.0, 90.0, 50.0]}]      # 2a fase: a serie

        monkeypatch.setattr(dynatrace_api, "_safe_dql", fake)
        out = dynatrace_api.fetch_entity_metrics(["CUSTOM_DEVICE-ABC"])
        assert "memorypercentage" in out, "o nome curto e o que vai para o card"
        assert out["memorypercentage"]["metric"].endswith("serverfarms.memorypercentage"), \
            "a chave inteira fica no valor, para rastreio"
        assert any("dt.entity.custom_device" in q for q in vistas)

    def test_sem_metrica_devolve_vazio(self, monkeypatch):
        monkeypatch.setattr(dynatrace_api, "_safe_dql", lambda q: [])
        assert dynatrace_api.fetch_entity_metrics(["CUSTOM_DEVICE-ABC"]) == {}

    def test_serie_vazia_nao_entra(self, monkeypatch):
        def fake(q):
            if "summarize" in q:
                return [{"metric.key": "cloud.azure.x.y", "amostras": 1}]
            return [{"v": []}]

        monkeypatch.setattr(dynatrace_api, "_safe_dql", fake)
        assert dynatrace_api.fetch_entity_metrics(["CUSTOM_DEVICE-ABC"]) == {}

    def test_respeita_o_teto_de_metricas(self, monkeypatch):
        def fake(q):
            if "summarize" in q:
                assert f"limit {dynatrace_api._MAX_METRICAS}" in q, \
                    "sem teto, um recurso com 50 metricas estouraria o contexto do LLM"
                return []
            return []

        monkeypatch.setattr(dynatrace_api, "_safe_dql", fake)
        dynatrace_api.fetch_entity_metrics(["CUSTOM_DEVICE-ABC"])


class TestPorQueRaso:
    """A explicacao e DETERMINISTICA: sai do tipo do afetado, nao do LLM."""

    def _ctx(self, *ids, **extra):
        return {"affected_entities": [{"id": i} for i in ids], **extra}

    def test_recurso_de_nuvem_explica(self):
        m = alerts._por_que_raso(self._ctx("CUSTOM_DEVICE-1"))
        assert "recurso de nuvem" in m and "spans" in m

    def test_servico_sem_span_explica(self):
        m = alerts._por_que_raso(self._ctx("SERVICE-1"))
        assert "sem spans" in m, "servico de banco/fila nao gera span"

    def test_servico_com_span_nao_explica(self):
        assert alerts._por_que_raso(self._ctx("SERVICE-1", spans=[{"a": 1}])) == ""

    def test_sem_entidade_nao_inventa_motivo(self):
        assert alerts._por_que_raso({}) == ""

    def test_a_profundidade_carrega_o_motivo(self):
        txt = alerts._evidence_depth(self._ctx("CUSTOM_DEVICE-1", recurrence={"count": 3}))
        assert txt.startswith("rasa") or txt.startswith("média")
        assert "—" in txt and "recurso de nuvem" in txt

    def test_evidencia_rica_nao_carrega_motivo(self):
        ctx = self._ctx("CUSTOM_DEVICE-1", **{s: [{"x": 1}] for s in alerts._EVIDENCE_SIGNALS[:5]})
        txt = alerts._evidence_depth(ctx)
        assert txt.startswith("rica") and "—" not in txt, \
            "com 5+ sinais nao ha vazio a explicar"


class TestEntityMetricsNoContexto:
    def test_conta_como_evidencia(self):
        assert "entity_metrics" in alerts._EVIDENCE_SIGNALS

    def test_vai_para_o_payload_do_llm(self):
        assert "entity_metrics" in alerts._CTX_PRIORITY
