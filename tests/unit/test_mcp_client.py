# test_mcp_client.py
import types

import pytest

from rca_agent.tools.base import ToolError
from rca_agent.tools.mcp_client import MCPClient, _extract_result


class TestInit:
    def test_http_exige_url(self):
        # transporte http sem URL levanta ToolError
        with pytest.raises(ToolError):
            MCPClient(transport="http", url="")

    def test_stdio_exige_command(self):
        # transporte stdio sem command levanta ToolError
        with pytest.raises(ToolError):
            MCPClient(transport="stdio", command="")

    def test_url_sem_barra_final(self):
        # a URL é normalizada sem barra final
        assert MCPClient(transport="http", url="http://x/").url == "http://x"


class TestHeaders:
    def test_com_token(self):
        # com token, envia Authorization Bearer
        c = MCPClient(transport="http", url="http://x", token="T")
        assert c._headers()["Authorization"] == "Bearer T"

    def test_sem_token(self):
        # sem token, não envia cabeçalho de auth
        assert MCPClient(transport="http", url="http://x")._headers() is None


class TestExtractResult:
    def test_structured_content(self):
        # usa structuredContent quando é dict
        assert _extract_result(types.SimpleNamespace(structuredContent={"a": 1})) == {"a": 1}

    def test_texto_json(self):
        # junta blocos de texto e interpreta como JSON
        r = types.SimpleNamespace(structuredContent=None, content=[types.SimpleNamespace(text='{"b": 2}')])
        assert _extract_result(r) == {"b": 2}

    def test_texto_cru(self):
        # texto não-JSON vira {"text": ...}
        r = types.SimpleNamespace(structuredContent=None, content=[types.SimpleNamespace(text="oi")])
        assert _extract_result(r) == {"text": "oi"}


class TestFromConfig:
    def test_monta_do_mcp_yaml(self, monkeypatch):
        # from_config lê o servidor do mcp.yaml
        srv = types.SimpleNamespace(transport="http", url=lambda: "http://x", token=lambda: "",
                                    command="", args=[])
        monkeypatch.setattr("rca_agent.config.get_config",
                            lambda: types.SimpleNamespace(get_mcp=lambda n: srv))
        assert MCPClient.from_config("dynatrace").transport == "http"


class TestCallAndHealth:
    def test_call_tool_normaliza(self, monkeypatch):
        # call_tool normaliza o resultado via _extract_result
        c = MCPClient(transport="http", url="http://x")
        monkeypatch.setattr(c, "_sync", lambda coro_fn: types.SimpleNamespace(structuredContent={"ok": 1}))
        assert c.call_tool("t", {}) == {"ok": 1}

    def test_list_tools(self, monkeypatch):
        # list_tools devolve a lista simplificada
        c = MCPClient(transport="http", url="http://x")
        monkeypatch.setattr(c, "_sync", lambda coro_fn: [{"name": "t", "description": "d"}])
        assert c.list_tools()[0]["name"] == "t"

    def test_health_true(self, monkeypatch):
        # health True quando list_tools funciona
        c = MCPClient(transport="http", url="http://x")
        monkeypatch.setattr(c, "list_tools", lambda: [{"name": "t"}])
        assert c.health() is True

    def test_health_false(self, monkeypatch):
        # health False quando list_tools falha
        c = MCPClient(transport="http", url="http://x")
        def _boom():
            raise RuntimeError("down")
        monkeypatch.setattr(c, "list_tools", _boom)
        assert c.health() is False
