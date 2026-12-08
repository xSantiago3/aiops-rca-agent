# test_servicenow.py
import types

from rca_agent.tools import servicenow
from rca_agent.tools.base import ToolError


class TestGetHelper:
    def test_pega_primeira_chave_nao_nula(self):
        # _get devolve o valor da 1ª chave existente e não-nula
        assert servicenow._get({"a": None, "b": "x"}, "a", "b") == "x"

    def test_default_quando_ausente(self):
        # _get devolve o default quando nenhuma chave existe
        assert servicenow._get({}, "a", default="d") == "d"


class TestGetIncident:
    def test_mapeia_numero(self, monkeypatch):
        # get_incident mapeia o record do ServiceNow p/ IncidentContext
        monkeypatch.setattr(servicenow, "_tool", lambda logical: "real")
        monkeypatch.setattr(
            servicenow, "_client",
            lambda: types.SimpleNamespace(
                call_tool=lambda name, args: {"record": {"number": "INC1", "short_description": "s"}}
            ),
        )
        assert servicenow.get_incident("INC1").number == "INC1"


class TestAddWorkNote:
    def test_retorna_true(self, monkeypatch):
        # add_work_note devolve True quando a tool MCP não levanta
        monkeypatch.setattr(servicenow, "_tool", lambda logical: "real")
        monkeypatch.setattr(servicenow, "_client", lambda: types.SimpleNamespace(call_tool=lambda name, args: {}))
        assert servicenow.add_work_note("INC1", "nota") is True


class TestSearchResolved:
    def test_mapeia_resolvidos(self, monkeypatch):
        # search_resolved_incidents mapeia os resultados p/ SimilarIncident
        monkeypatch.setattr(servicenow, "_tool", lambda logical: "real")
        monkeypatch.setattr(
            servicenow, "_client",
            lambda: types.SimpleNamespace(
                call_tool=lambda name, args: {"results": [{"number": "INC2", "close_notes": "ok"}]}
            ),
        )
        assert servicenow.search_resolved_incidents("q")[0].number == "INC2"


class TestHealth:
    def test_ok(self, monkeypatch):
        # health True quando o MCP responde
        monkeypatch.setattr(servicenow, "_client", lambda: types.SimpleNamespace(health=lambda: True))
        assert servicenow.health() is True

    def test_falha(self, monkeypatch):
        # health False quando o cliente nem monta (ToolError)
        def _boom():
            raise ToolError("x")
        monkeypatch.setattr(servicenow, "_client", _boom)
        assert servicenow.health() is False
