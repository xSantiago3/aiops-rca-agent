# test_dynatrace_tool.py
import types
from datetime import datetime

from rca_agent.tools import dynatrace
from rca_agent.tools.base import ToolError


class TestToFindings:
    def test_mapeia_problems(self):
        # _to_findings extrai o id de origem do campo problemId
        raw = {"problems": [{"title": "t", "problemId": "P"}]}
        assert dynatrace._to_findings(raw, "problem")[0].source_id == "P"

    def test_lista_vazia(self):
        # sem itens, devolve lista vazia
        assert dynatrace._to_findings({}, "log") == []


class TestIso:
    def test_none(self):
        # _iso(None) devolve None
        assert dynatrace._iso(None) is None

    def test_datetime(self):
        # _iso converte datetime -> ISO
        assert dynatrace._iso(datetime(2026, 7, 8)).startswith("2026-07-08")


class TestGetProblems:
    def test_mapeia_para_findings(self, monkeypatch):
        # get_problems chama a tool MCP e mapeia para DynatraceFinding
        monkeypatch.setattr(dynatrace, "_tool", lambda logical: "real")
        monkeypatch.setattr(
            dynatrace, "_client",
            lambda: types.SimpleNamespace(call_tool=lambda name, args: {"problems": [{"title": "t"}]}),
        )
        assert len(dynatrace.get_problems(service="svc")) == 1


class TestQueryLogs:
    def test_kind_log(self, monkeypatch):
        # query_logs devolve findings do tipo 'log'
        monkeypatch.setattr(dynatrace, "_tool", lambda logical: "real")
        monkeypatch.setattr(
            dynatrace, "_client",
            lambda: types.SimpleNamespace(call_tool=lambda name, args: {"records": [{"message": "m"}]}),
        )
        assert dynatrace.query_logs(dql="fetch logs")[0].kind == "log"


class TestHealth:
    def test_ok(self, monkeypatch):
        # health True quando o MCP responde
        monkeypatch.setattr(dynatrace, "_client", lambda: types.SimpleNamespace(health=lambda: True))
        assert dynatrace.health() is True

    def test_falha(self, monkeypatch):
        # health False quando o cliente nem monta (ToolError)
        def _boom():
            raise ToolError("x")
        monkeypatch.setattr(dynatrace, "_client", _boom)
        assert dynatrace.health() is False
