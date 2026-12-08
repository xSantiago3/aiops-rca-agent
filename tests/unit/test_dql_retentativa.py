"""Leitura de DQL com retentativa: conexão perdida não custa mais o coletor inteiro.

Nos logs, as falhas eram `read operation timed out` no execute e no poll e `Remote end closed
connection` -- e as mesmas consultas respondem em poucos segundos quando refeitas.
"""
import http.client
import json
import urllib.error

import pytest

from rca_agent import alerts
from rca_agent.tools import dynatrace_api as d
from rca_agent.tools.base import ToolError


class _Resp:
    def __init__(self, corpo, status=200):
        self._c, self.status = corpo, status
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False
    def read(self):
        return json.dumps(self._c).encode()


@pytest.fixture
def grail(monkeypatch):
    monkeypatch.setattr(d, "_cfg", lambda: ("https://x.apps.dynatrace.com", "s"))
    monkeypatch.setattr(d, "_token", lambda: "t")
    monkeypatch.setattr(d.time, "sleep", lambda s: None)
    chamadas = []

    def instalar(roteiro):
        fila = list(roteiro)

        def urlopen(req, timeout=None):
            chamadas.append({"url": req.full_url, "metodo": req.get_method(), "timeout": timeout,
                             "corpo": json.loads(req.data.decode()) if req.data else None})
            passo = fila.pop(0)
            if isinstance(passo, BaseException):
                raise passo
            return passo

        monkeypatch.setattr(d.urllib.request, "urlopen", urlopen)
        return chamadas

    return instalar


_OK = _Resp({"state": "SUCCEEDED", "result": {"records": [{"n": 1}]}})


class TestRepete:
    @pytest.mark.parametrize("perda", [
        TimeoutError("The read operation timed out"),
        http.client.RemoteDisconnected("Remote end closed connection without response"),
        ConnectionResetError(10054, "forcibly closed"),
        urllib.error.URLError(TimeoutError("timed out")),
        urllib.error.URLError(ConnectionResetError("reset")),
    ])
    def test_conexao_perdida_no_execute_repete(self, grail, perda):
        chamadas = grail([perda, _OK])
        assert d.dql("fetch x") == [{"n": 1}]
        assert len(chamadas) == 2

    def test_poll_perdido_repete(self, grail):
        chamadas = grail([_Resp({"state": "RUNNING", "requestToken": "tk"}), TimeoutError("timed out"), _OK])
        assert d.dql("fetch x") == [{"n": 1}]
        assert [c["metodo"] for c in chamadas] == ["POST", "GET", "GET"]

    def test_tentativa_tem_20s_e_nao_60(self, grail):
        chamadas = grail([_OK])
        d.dql("fetch x")
        assert chamadas[0]["timeout"] <= d._TIMEOUT_TENTATIVA_DQL_S < 60


class TestNaoRepete:
    def test_http_403_nao_repete(self, grail):
        chamadas = grail([urllib.error.HTTPError("u", 403, "Forbidden", {}, None)])
        with pytest.raises(ToolError, match="403"):
            d.dql("fetch x")
        assert len(chamadas) == 1

    def test_erro_que_nao_e_de_conexao_sobe_na_hora(self, grail):
        chamadas = grail([ValueError("outra coisa")])
        with pytest.raises(ValueError):
            d.dql("fetch x")
        assert len(chamadas) == 1

    def test_workflow_de_ENTREGA_nunca_repete(self, grail, monkeypatch):
        """run_workflow é escrita: repetir duplicaria o card no Teams."""
        monkeypatch.setattr(d, "_token_entrega", lambda: "t")
        chamadas = grail([TimeoutError("The read operation timed out")])
        with pytest.raises(TimeoutError):
            d.run_workflow("wf-1", {"a": 1})
        assert len(chamadas) == 1


class TestOrcamento:
    def test_tres_perdas_viram_timeout_dentro_dos_60s(self, grail):
        chamadas = grail([TimeoutError("timed out")] * 3)
        with pytest.raises(TimeoutError) as exc:
            d.dql("fetch x")
        assert len(chamadas) == d._TENTATIVAS_DQL == 3
        assert "3 tentativas" in str(exc.value)
        assert alerts._classifica_falha(exc.value) == "timeout", "continua lido como timeout no mapa coleta"

    def test_grail_segura_a_resposta_no_execute_e_no_poll(self, grail):
        chamadas = grail([_Resp({"state": "RUNNING", "requestToken": "tk"}), _OK])
        d.dql("fetch x")
        assert chamadas[0]["corpo"]["requestTimeoutMilliseconds"] == d._GRAIL_SEGURA_MS
        assert f"request-timeout-milliseconds={d._GRAIL_SEGURA_MS}" in chamadas[1]["url"]
