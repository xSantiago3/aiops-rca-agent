"""Escalonamento com o grafo de código: o drill-down chega à LINHA, não só à exceção.

Conferido contra um graph-mcp real: `codigo` com o id `...Service#metodo` devolveu o fonte da
função, começando pela linha de log que o card do self-healing mandava trocar. Os nomes abaixo
são sintéticos, no formato de produção.
"""
import json

import pytest

from rca_agent.agents import investigation_subagent as inv
from rca_agent.prompts import investigation
from rca_agent.tools import kbgraph_mcp

FID = "acme.cross.bff.graphql.app::com.example.app.query.services.ProposalService#listOrdersInCore"


class _SessaoFalsa:
    def __init__(self, respostas):
        self.chamadas, self._r = [], respostas

    def chamar(self, tool, **args):
        self.chamadas.append((tool, args))
        return self._r[tool](args) if callable(self._r[tool]) else self._r[tool]


def _grafo(respostas):
    g = inv._Grafo()
    g._s = _SessaoFalsa(respostas)
    return g


class TestCodigo:
    def test_traduz_o_id_e_le_o_fonte(self):
        g = _grafo({"run_cypher": [{"eid": "4:abc:165056"}],
                    "read_source": {"available": True, "repo": "r", "source": "private X f() {\n log.info(...);\n}"}})
        out = g.codigo(FID)
        assert out["source"].startswith("private X f()")
        (t1, a1), (t2, a2) = g._s.chamadas
        assert t1 == "run_cypher" and f"MATCH (n:Function {{id: '{FID}'}})" in a1["query"]
        assert t2 == "read_source" and a2["node_id"] == "4:abc:165056"

    def test_resultado_unico_do_run_cypher_tambem_serve(self):
        """O MCP manda uma lista de 1 elemento como o próprio elemento (sem structuredContent)."""
        g = _grafo({"run_cypher": {"eid": "4:abc:1"}, "read_source": {"available": True, "source": "x"}})
        assert g.codigo(FID)["source"] == "x"

    def test_fonte_cortado_no_orcamento(self):
        g = _grafo({"run_cypher": [{"eid": "e"}], "read_source": {"available": True, "source": "a" * 99999}})
        assert len(g.codigo(FID)["source"]) == inv._MAX_FONTE

    def test_no_que_nao_existe(self):
        g = _grafo({"run_cypher": [], "read_source": {}})
        assert "_vazio" in g.codigo(FID)
        assert [t for t, _ in g._s.chamadas] == ["run_cypher"], "sem eid nao le fonte"

    @pytest.mark.parametrize("ruim", ["x' OR 1=1 //", "a} RETURN n //", "", "id com espaco"])
    def test_id_estranho_nao_entra_no_cypher(self, ruim):
        g = _grafo({"run_cypher": pytest.fail, "read_source": pytest.fail})
        assert "_recusado" in g.codigo(ruim)
        assert g._s.chamadas == []


class TestDispatch:
    def test_sem_grafo_responde_indisponivel(self):
        out = inv._dispatch({"tool": "codigo", "args": {"node_id": FID}}, timeframe="t", ids=[],
                            service_ids=[], host_ids=[], grafo=None)
        assert "_indisponivel" in out

    def test_quem_lanca_e_quem_chama(self):
        g = _grafo({"who_throws": {"total": 2}, "endpoint_callers": {"total_chamadores": 3}})
        assert inv._dispatch({"tool": "quem_lanca", "args": {"exception": "PSQLException"}}, timeframe="t",
                             ids=[], service_ids=[], host_ids=[], grafo=g) == {"total": 2}
        assert inv._dispatch({"tool": "quem_chama", "args": {"path": "/graphql", "method": "POST"}}, timeframe="t",
                             ids=[], service_ids=[], host_ids=[], grafo=g) == {"total_chamadores": 3}
        assert g._s.chamadas[1] == ("endpoint_callers", {"path": "/graphql", "method": "POST"})


class TestPrompt:
    def test_tools_do_grafo_so_com_o_grafo_ligado(self):
        com = investigation.build_messages({"problem": {}, "_com_grafo": True})[0][1]
        sem = investigation.build_messages({"problem": {}})[0][1]
        assert "codigo {node_id}" in com and "quem_lanca" in com
        assert "codigo {node_id}" not in sem

    def test_chave_privada_nao_vai_ao_modelo(self):
        user = investigation.build_messages({"problem": {}, "_com_grafo": True})[1][1]
        assert "_com_grafo" not in user


class TestNoLaco:
    def test_planner_ve_o_codigo_conhecido_do_repo_do_alerta_e_le_o_fonte(self, monkeypatch):
        monkeypatch.setattr(kbgraph_mcp, "enabled", lambda: True)
        lido = []

        class _G(inv._Grafo):
            def codigo(self, node_id):
                lido.append(node_id)
                return {"available": True, "source": "private X f() {}"}

        monkeypatch.setattr(inv, "_Grafo", _G)
        estados = []

        def gen(state):
            estados.append(state)
            if len(estados) == 1:
                return json.dumps({"tool": "codigo", "args": {"node_id": state["codigo_conhecido"][0]["id"]}})
            return json.dumps({"done": True, "porque": "achei a linha"})

        ctx = {"problem": {"display_id": "P-1"},
               "repo_resolvido": {"repo": "acme.cross.bff.graphql.app", "como": "imagem"},
               "kbgraph": {"code_for_failure": [
                   {"id": FID, "fqcn": "com.example.app.query.services.ProposalService",
                    "name": "listOrdersInCore", "repo": "acme.cross.bff.graphql.app", "line": 260},
                   {"id": "fork::X#f", "fqcn": "X", "name": "f", "repo": "portal.catalog.bff.graphql.app", "line": 95}]}}
        out = inv.run_investigation({"display_id": "P-1", "event.start": "2026-10-14T12:15:35Z"}, ctx,
                                    generate_fn=gen, max_calls=3)
        assert [c["id"] for c in estados[0]["codigo_conhecido"]] == [FID], "o fork de outro repo nao entra"
        assert estados[0]["repo_do_alerta"] == "acme.cross.bff.graphql.app"
        assert lido == [FID] and out["tools_used"] == ["codigo"]


class TestClienteMcpComLista:
    """Achado ao validar contra o graph-mcp real: lista volta como um bloco de texto POR ELEMENTO."""

    def _sessao(self, monkeypatch, resultado):
        monkeypatch.setattr(kbgraph_mcp, "base_url", lambda: "http://graph-api.ns.svc.cluster.local")
        s = kbgraph_mcp.Sessao()
        s._sid = "S"
        monkeypatch.setattr(kbgraph_mcp, "_post", lambda url, corpo, sid: (sid, {"result": resultado}))
        return s

    def test_structured_content_com_lista(self, monkeypatch):
        s = self._sessao(monkeypatch, {"structuredContent": {"result": [{"a": 1}, {"a": 2}]},
                                       "content": [{"type": "text", "text": '{"a": 1}'}]})
        assert s.chamar("run_cypher", query="q") == [{"a": 1}, {"a": 2}]

    def test_structured_content_objeto(self, monkeypatch):
        s = self._sessao(monkeypatch, {"structuredContent": {"total": 77, "dependents": []}})
        assert s.chamar("code_dependents", repo="r") == {"total": 77, "dependents": []}

    def test_sem_structured_varios_blocos_viram_lista(self, monkeypatch):
        s = self._sessao(monkeypatch, {"content": [{"type": "text", "text": '{"a": 1}'},
                                                   {"type": "text", "text": '{"a": 2}'}]})
        assert s.chamar("run_cypher", query="q") == [{"a": 1}, {"a": 2}]
