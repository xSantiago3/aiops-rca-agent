# test_healthcheck.py
import types

import pytest

from rca_agent import healthcheck


class TestCheckLlm:
    def test_ok(self, monkeypatch):
        # _check_llm True quando o invoke responde
        monkeypatch.setattr(healthcheck, "get_config",
                            lambda: types.SimpleNamespace(
                                llm=types.SimpleNamespace(chat=types.SimpleNamespace(provider="azure_openai", model="gpt-4o"))))
        monkeypatch.setattr("rca_agent.llm.get_chat_model",
                            lambda: types.SimpleNamespace(invoke=lambda msgs: types.SimpleNamespace(content="ok")))
        assert healthcheck._check_llm() is True

    def test_falha(self, monkeypatch):
        # _check_llm False quando o cliente falha
        monkeypatch.setattr(healthcheck, "get_config",
                            lambda: types.SimpleNamespace(
                                llm=types.SimpleNamespace(chat=types.SimpleNamespace(provider="p", model="m"))))
        def _boom():
            raise RuntimeError("no key")
        monkeypatch.setattr("rca_agent.llm.get_chat_model", _boom)
        assert healthcheck._check_llm() is False


class TestCheckMcp:
    def test_ok(self, monkeypatch):
        # _check_mcp True quando lista as tools e confere o mapeamento
        srv = types.SimpleNamespace(transport="http", url=lambda: "http://x",
                                    tools={"get_incident": "servicenow_get_incident"})
        monkeypatch.setattr(healthcheck, "get_config", lambda: types.SimpleNamespace(get_mcp=lambda n: srv))
        fake = types.SimpleNamespace(list_tools=lambda: [{"name": "servicenow_get_incident", "description": "d"}])
        monkeypatch.setattr("rca_agent.tools.mcp_client.MCPClient",
                            types.SimpleNamespace(from_config=lambda n: fake))
        assert healthcheck._check_mcp("servicenow") is True

    def test_falha(self, monkeypatch):
        # _check_mcp False quando o cliente não conecta
        srv = types.SimpleNamespace(transport="http", url=lambda: "http://x", tools={})
        monkeypatch.setattr(healthcheck, "get_config", lambda: types.SimpleNamespace(get_mcp=lambda n: srv))
        def _from_config(n):
            raise RuntimeError("down")
        monkeypatch.setattr("rca_agent.tools.mcp_client.MCPClient",
                            types.SimpleNamespace(from_config=_from_config))
        assert healthcheck._check_mcp("x") is False


class TestMain:
    def test_skip_llm_sucesso(self, monkeypatch):
        # main com --skip-llm e sem MCP sai com código 0
        monkeypatch.setattr(healthcheck, "setup_observability", lambda: None)
        monkeypatch.setattr(healthcheck, "get_config",
                            lambda: types.SimpleNamespace(mcp=types.SimpleNamespace(servers={})))
        monkeypatch.setattr("sys.argv", ["prog", "--skip-llm"])
        with pytest.raises(SystemExit) as exc:
            healthcheck.main()
        assert exc.value.code == 0

    def test_only_com_falha_sai_1(self, monkeypatch):
        # main --only <mcp> que falha sai com código 1
        monkeypatch.setattr(healthcheck, "setup_observability", lambda: None)
        monkeypatch.setattr(healthcheck, "get_config",
                            lambda: types.SimpleNamespace(mcp=types.SimpleNamespace(servers={"dynatrace": {}})))
        monkeypatch.setattr(healthcheck, "_check_mcp", lambda n: False)
        monkeypatch.setattr("sys.argv", ["prog", "--skip-llm", "--only", "dynatrace"])
        with pytest.raises(SystemExit) as exc:
            healthcheck.main()
        assert exc.value.code == 1
