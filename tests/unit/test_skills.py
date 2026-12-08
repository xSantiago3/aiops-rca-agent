# test_skills.py
import types

from rca_agent.skills import (
    diagnosis_synthesis,
    dynatrace_correlation,
    entity_extraction,
    historical_retrieval,
    table_selection,
    text_to_sql,
)
from rca_agent.tools.base import ToolError


def _chat(content):
    # dublê do cliente de chat: .invoke devolve um objeto com .content
    return types.SimpleNamespace(invoke=lambda messages: types.SimpleNamespace(content=content))


class _FakeVS:
    def __init__(self, name):
        self._name = name

    def search(self, query, top):
        return _FakeVS.results


class TestEntityExtraction:
    def test_devolve_entities(self, monkeypatch):
        # extract_entities coloca 'entities' no patch do estado
        monkeypatch.setattr("rca_agent.llm.get_chat_model", lambda: _chat("{}"))
        state = {"incident_context": {"number": "INC1", "short_description": "s", "description": "d"}}
        assert "entities" in entity_extraction.extract_entities(state)

    def test_parse_json_com_cerca(self):
        # _parse_json tolera bloco ```json ... ```
        assert entity_extraction._parse_json('```json\n{"a": 1}\n```') == {"a": 1}


class TestTableSelection:
    def test_mapeia_tabelas(self, monkeypatch):
        # select_tables mapeia os resultados do RAG para retrieved_schema
        _FakeVS.results = [{"datasource": "db", "schema": "dbo", "table": "t", "@search.score": 0.5}]
        monkeypatch.setattr(table_selection, "VectorSearch", _FakeVS)
        state = {"incident_context": {"short_description": "a"}, "entities": {"produto": "p"}}
        assert table_selection.select_tables(state)["retrieved_schema"][0]["name"] == "t"


class TestTextToSql:
    def test_pula_sem_tabelas(self):
        # sem retrieved_schema, text_to_sql pula a consulta
        assert "audit" in text_to_sql.text_to_sql({})

    def test_sucesso_gera_sql(self, monkeypatch):
        # com tabelas, delega ao sub-agente e guarda o SQL executado
        result = types.SimpleNamespace(model_dump=lambda: {"rows": []}, rows=[{"a": 1}])
        monkeypatch.setattr(text_to_sql, "run_sql_agent", lambda schema, ent: ("SELECT 1", result))
        state = {"retrieved_schema": [{"name": "t"}], "entities": {}}
        assert text_to_sql.text_to_sql(state)["generated_sql"] == "SELECT 1"

    def test_erro_de_tool_nao_derruba(self, monkeypatch):
        # ToolError do sub-agente vira audit de erro, sem quebrar o fluxo
        def _boom(schema, ent):
            raise ToolError("db down")
        monkeypatch.setattr(text_to_sql, "run_sql_agent", _boom)
        state = {"retrieved_schema": [{"name": "t"}], "entities": {}}
        assert "error" in text_to_sql.text_to_sql(state)["audit"][0]


class TestHistoricalRetrieval:
    def test_pula_sem_texto(self):
        # sem texto de busca, historical_retrieval pula
        assert "audit" in historical_retrieval.retrieve_historical({"incident_context": {}})

    def test_mapeia_similares(self, monkeypatch):
        # mapeia os resultados para similar_incidents
        _FakeVS.results = [{"number": "INC9", "short_description": "x", "@search.score": 0.7}]
        monkeypatch.setattr(historical_retrieval, "VectorSearch", _FakeVS)
        state = {"incident_context": {"short_description": "erro"}}
        assert historical_retrieval.retrieve_historical(state)["similar_incidents"][0]["number"] == "INC9"

    def test_erro_de_tool_nao_derruba(self, monkeypatch):
        # ToolError na busca vira audit de erro
        class _VSBoom:
            def __init__(self, name):
                pass

            def search(self, q, top):
                raise ToolError("search down")
        monkeypatch.setattr(historical_retrieval, "VectorSearch", _VSBoom)
        state = {"incident_context": {"short_description": "erro"}}
        assert "error" in historical_retrieval.retrieve_historical(state)["audit"][0]


class TestDynatraceCorrelation:
    def test_pula_sem_servico(self):
        # sem ci/serviço, correlate_dynatrace pula
        assert "audit" in dynatrace_correlation.correlate_dynatrace({"incident_context": {}})

    def test_sucesso_traz_findings(self, monkeypatch):
        # com serviço, coleta problems do Dynatrace
        finding = types.SimpleNamespace(model_dump=lambda mode="json": {"kind": "problem", "title": "t"})
        fake = types.SimpleNamespace(get_problems=lambda service, start, end: [finding])
        monkeypatch.setattr(dynatrace_correlation, "dynatrace", fake)
        state = {"incident_context": {"ci": "svc"}, "entities": {}}
        assert len(dynatrace_correlation.correlate_dynatrace(state)["dynatrace_findings"]) == 1

    def test_erro_de_tool_nao_derruba(self, monkeypatch):
        # ToolError na coleta vira audit de erro
        def _boom(service, start, end):
            raise ToolError("dt down")
        monkeypatch.setattr(dynatrace_correlation, "dynatrace", types.SimpleNamespace(get_problems=_boom))
        state = {"incident_context": {"ci": "svc"}, "entities": {}}
        assert "error" in dynatrace_correlation.correlate_dynatrace(state)["audit"][0]

    def test_parse_dt_valido(self):
        # _parse_dt converte ISO em datetime
        assert dynatrace_correlation._parse_dt("2026-07-08T10:00:00") is not None

    def test_parse_dt_invalido(self):
        # _parse_dt devolve None em formato inválido
        assert dynatrace_correlation._parse_dt("nao-e-data") is None

    def test_parse_dt_vazio(self):
        # _parse_dt devolve None quando vazio
        assert dynatrace_correlation._parse_dt("") is None


class TestDiagnosisSynthesis:
    def test_status_ok_acima_do_threshold(self, monkeypatch):
        # confiança >= threshold => status ok
        monkeypatch.setattr(diagnosis_synthesis, "get_config",
                            lambda: types.SimpleNamespace(settings=types.SimpleNamespace(confidence_threshold=0.6)))
        monkeypatch.setattr("rca_agent.llm.get_chat_model",
                            lambda: _chat('{"hypothesis": "h", "confidence": 0.9}'))
        assert diagnosis_synthesis.synthesize_diagnosis({})["status"] == "ok"

    def test_status_baixa_confianca(self, monkeypatch):
        # confiança < threshold => status low_confidence
        monkeypatch.setattr(diagnosis_synthesis, "get_config",
                            lambda: types.SimpleNamespace(settings=types.SimpleNamespace(confidence_threshold=0.6)))
        monkeypatch.setattr("rca_agent.llm.get_chat_model",
                            lambda: _chat('{"hypothesis": "h", "confidence": 0.3}'))
        assert diagnosis_synthesis.synthesize_diagnosis({})["status"] == "low_confidence"
