"""Consultas estruturadas ao graph-mcp: o que mudou, quem depende, quem mexeu -- em JSON, no card.

Dados sintéticos no formato que o graph-mcp devolve: `acme.cross.bff.graphql.app` tem dezenas
de repos dependentes; na semana, alguns commits, parte deles bumps de versão do pipeline; e em
app roda uma versão ANTERIOR aos commits recentes -- eles NÃO estão lá.
"""
import json

import pytest

from rca_agent import alerts
from rca_agent.models import Diagnosis, DynatraceProblem
from rca_agent.tools import kbgraph, kbgraph_mcp, teams

CROSS = "acme.cross.bff.graphql.app"
_REPO_CHANGES = {"repo": CROSS, "janela_dias": 7, "total_commits": 5, "total_prs": 0, "pull_requests": [],
                 "nota": "correlação com incidente é TEMPORAL", "commits": [
                     {"commit": "a1b2c3d4e5", "quando": "2026-10-15T14:10:34", "autor": "Automation Service",
                      "mensagem": "Version Update to -> 3.64.0 [skip ci]"},
                     {"commit": "b2c3d4e5f6", "quando": "2026-10-14T21:19:57", "autor": "Dev Exemplo",
                      "mensagem": "#1000001 - PRB0000001 - Ajuste dos testes unitários"},
                     {"commit": "c3d4e5f6a7", "quando": "2026-10-14T20:32:16", "autor": "Automation Service",
                      "mensagem": "Version Update to -> 3.61.3 [skip ci]"},
                     {"commit": "d4e5f6a7b8", "quando": "2026-10-14T20:25:07", "autor": "Dev Exemplo",
                      "mensagem": "#1000001 - PRB0000001 - Correção da exibição de um valor no resumo"}]}
_DEPENDENTS = {"repo": CROSS, "total": 77, "dependents": [
    {"repo": "portal.shop.bff.simulation.app", "via_endpoints": 17, "via_feign": None},
    {"repo": "portal.online-shop.bff.simulation.app", "via_endpoints": 16, "via_feign": None}]}
_ESTAVEL = {"workload": "sales-graphql-app", "ns": "app", "versao": "3.61.2", "evento": "estavel",
            "desde": "2026-08-26T00:50:32.000000000Z", "idade_h": 1209.0, "papel": "afetado"}


class TestEndereco:
    @pytest.mark.parametrize("api, mcp", [
        ("http://graph-api.tenant-a.svc.cluster.local", "http://graph-mcp.tenant-a.svc.cluster.local:8081/mcp"),
        ("http://graph-api.tenant-c.svc.cluster.local:80/", "http://graph-mcp.tenant-c.svc.cluster.local:8081/mcp"),
        ("http://outro-servico.ns.svc.cluster.local", ""),
        ("", ""),
    ])
    def test_derivado_do_graph_api_url(self, monkeypatch, api, mcp):
        monkeypatch.setattr(kbgraph_mcp, "base_url", lambda: api.rstrip("/"))
        assert kbgraph_mcp.url() == mcp


class _Resp:
    def __init__(self, corpo, sid=None):
        self._c, self.headers = corpo, {"mcp-session-id": sid} if sid else {}
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False
    def read(self):
        return self._c.encode()


class TestSessao:
    def _servidor(self, monkeypatch, resultado, sse=True):
        vistos = []

        def urlopen(req, timeout=None):
            corpo = json.loads(req.data.decode())
            vistos.append((corpo.get("method"), req.headers.get("Mcp-session-id")))
            if corpo["method"] == "initialize":
                return _Resp('{"jsonrpc":"2.0","id":0,"result":{}}', sid="S1")
            if corpo["method"] == "notifications/initialized":
                return _Resp("")
            msg = json.dumps({"jsonrpc": "2.0", "id": corpo["id"], "result": resultado})
            return _Resp(f"event: message\ndata: {msg}\n\n" if sse else msg)

        monkeypatch.setattr(kbgraph_mcp, "base_url", lambda: "http://graph-api.ns.svc.cluster.local")
        monkeypatch.setattr(kbgraph_mcp.urllib.request, "urlopen", urlopen)
        return vistos

    def test_uma_sessao_para_varias_tools(self, monkeypatch):
        vistos = self._servidor(monkeypatch, {"content": [{"type": "text", "text": json.dumps(_DEPENDENTS)}]})
        s = kbgraph_mcp.Sessao()
        assert s.chamar("code_dependents", repo=CROSS)["total"] == 77
        s.chamar("code_dependents", repo=CROSS)
        assert [m for m, _ in vistos] == ["initialize", "notifications/initialized", "tools/call", "tools/call"]
        assert all(sid == "S1" for m, sid in vistos[1:]), "a sessao do initialize vale para as seguintes"

    def test_json_sem_sse_tambem(self, monkeypatch):
        self._servidor(monkeypatch, {"content": [{"type": "text", "text": '{"total": 3}'}]}, sse=False)
        assert kbgraph_mcp.Sessao().chamar("code_dependents", repo="r") == {"total": 3}

    def test_tool_com_erro_levanta(self, monkeypatch):
        self._servidor(monkeypatch, {"isError": True, "content": [{"type": "text", "text": "boom"}]})
        with pytest.raises(kbgraph_mcp.GrafoIndisponivel):
            kbgraph_mcp.Sessao().chamar("repo_changes", repo="r")

    def test_timeout_e_lido_como_timeout(self, monkeypatch):
        monkeypatch.setattr(kbgraph_mcp, "base_url", lambda: "http://graph-api.ns.svc.cluster.local")

        def estoura(req, timeout=None):
            raise TimeoutError("read timed out")

        monkeypatch.setattr(kbgraph_mcp.urllib.request, "urlopen", estoura)
        with pytest.raises(kbgraph_mcp.GrafoIndisponivel) as exc:
            kbgraph_mcp.Sessao().chamar("repo_changes", repo="r")
        assert alerts._classifica_falha(exc.value) == "timeout"


class TestEnxuga:
    def test_tira_os_commits_de_maquina(self):
        out = alerts._enxuga_mudancas(_REPO_CHANGES)
        assert [c["commit"] for c in out["commits"]] == ["b2c3d4e5f6", "d4e5f6a7b8"]

    def test_so_maquina_e_vazio(self):
        so = dict(_REPO_CHANGES, commits=[_REPO_CHANGES["commits"][0]])
        assert alerts._enxuga_mudancas(so) == {}

    def test_impacto(self):
        assert alerts._enxuga_impacto(_DEPENDENTS)["total"] == 77
        assert alerts._enxuga_impacto({"total": 0}) == {}


class TestTextosDoCard:
    def _ctx(self, **kw):
        base = {"deploy_context": [_ESTAVEL], "mudancas_codigo": alerts._enxuga_mudancas(_REPO_CHANGES),
                "impacto_codigo": alerts._enxuga_impacto(_DEPENDENTS)}
        base.update(kw)
        return base

    def test_commits_depois_da_versao_em_producao_NAO_sao_o_que_mudou(self):
        # a versao e a idade ficam na linha "🚀 Deploy"; esta diz so o que ela nao diz
        texto = alerts._build_mudou(self._ctx())
        assert texto == "2 commit(s) recente(s) no repo **ainda não** estão em app"
        assert "PRB0000001" not in texto, "commit que nao esta em producao nao entra como 'o que mudou'"

    def test_deploy_recente_mostra_o_que_entrou(self):
        troca = dict(_ESTAVEL, evento="troca", desde="2026-10-14T22:00:00Z", idade_h=3.0)
        texto = alerts._build_mudou(self._ctx(deploy_context=[troca]))
        assert texto == "entrou no deploy 3.61.2: “#1000001 - PRB0000001 - Ajuste dos testes unitários” — Dev Exemplo"

    def test_nao_repete_a_linha_do_deploy(self):
        """"🚀 Deploy" e "🧾 O que mudou" chegaram a dizer os dois "3.61.2 ... ha 51d"."""
        texto = alerts._build_mudou(self._ctx())
        assert "3.61.2" not in texto and "51d" not in texto and "50d" not in texto

    def test_versao_estavel_sem_commit_novo_nao_tem_o_que_dizer(self):
        ctx = self._ctx(mudancas_codigo={})
        assert alerts._build_mudou(ctx) == ""

    def test_sem_deploy_diz_que_nao_sabe(self):
        texto = alerts._build_mudou(self._ctx(deploy_context=[]))
        assert texto == "2 commit(s) no repo em 7 dias (sem dado de deploy para dizer se estão em produção)"

    def test_nada_nada(self):
        assert alerts._build_mudou({}) == ""

    def test_impacto(self):
        assert alerts._build_impacto(self._ctx()) == (
            "**77** repo(s) dependem deste · mais acoplados: portal.shop.bff.simulation.app (17), "
            "portal.online-shop.bff.simulation.app (16)")

    def test_quem(self):
        assert alerts._build_quem(self._ctx()) == "Dev Exemplo (2×, 14/10)"

    def test_no_card_as_tres_linhas(self):
        ctx = self._ctx()
        d = Diagnosis(hypothesis="h", mudou=alerts._build_mudou(ctx), impacto=alerts._build_impacto(ctx),
                      quem=alerts._build_quem(ctx))
        p = DynatraceProblem(problem_id="P-1", title="t", severity="ERROR", status="OPEN")
        texto = json.dumps(teams.build_card(p, d), ensure_ascii=False)
        for rotulo in ("🧾 **O que mudou** — ", "📣 **Impacto** — ", "👥 **Quem mexeu por último** — "):
            assert rotulo in texto


class TestNoEnrich:
    def _base(self, monkeypatch, ctx_extra):
        chamadas = []
        monkeypatch.setattr(kbgraph_mcp, "enabled", lambda: True)

        class _S:
            def chamar(self, tool, **args):
                chamadas.append(tool)
                return _DEPENDENTS if tool == "code_dependents" else _REPO_CHANGES

        monkeypatch.setattr(kbgraph_mcp, "Sessao", _S)
        return chamadas

    def test_com_repo_afirmavel_consulta_as_duas(self, monkeypatch):
        chamadas = self._base(monkeypatch, {})
        out = alerts._grafo_estruturado(CROSS)
        assert chamadas == ["code_dependents", "repo_changes"]
        assert out["impacto_codigo"]["total"] == 77 and len(out["mudancas_codigo"]["commits"]) == 2

    def test_falha_para_na_primeira(self, monkeypatch):
        chamadas = []
        monkeypatch.setattr(kbgraph_mcp, "enabled", lambda: True)

        class _S:
            def chamar(self, tool, **args):
                chamadas.append(tool)
                raise kbgraph_mcp.GrafoIndisponivel("graph-mcp: timeout em 15s")

        monkeypatch.setattr(kbgraph_mcp, "Sessao", _S)
        assert alerts._grafo_estruturado(CROSS) == {}
        assert chamadas == ["code_dependents"]

    def test_enrich_chama_com_o_repo_da_imagem_e_nao_chama_com_grafo_fora(self, monkeypatch):
        from test_repo_pela_imagem import REPOS, TestNoEnrich as Base
        base = Base()
        base._depth(monkeypatch)
        monkeypatch.setattr(kbgraph, "repos_do_grafo", lambda: REPOS)
        monkeypatch.setattr(kbgraph, "pistas_do_contexto", lambda ctx, nomes: {})
        monkeypatch.setattr(kbgraph_mcp, "enabled", lambda: True)
        vistos = []
        monkeypatch.setattr(alerts, "_grafo_estruturado", lambda repo: vistos.append(repo) or {"impacto_codigo": {"total": 1}})
        ctx = alerts._enrich(base._REC)
        assert vistos == [CROSS] and ctx["impacto_codigo"] == {"total": 1}

        kbgraph.marcar_fora()                 # uma falha de rede recente com o grafo
        vistos.clear()
        ctx = alerts._enrich(base._REC)
        assert vistos == [], "grafo em pausa: nao abre sessao MCP"
        assert ctx["coleta"]["grafo"] == "fora"

    def test_grafo_que_cai_no_casamento_exato_nao_abre_o_mcp(self, monkeypatch):
        """O repo SAIU da imagem, e o casamento exato (passo seguinte) perdeu a rede: o MCP, que vem
        depois, nao paga mais 15 s para descobrir o mesmo."""
        from test_repo_pela_imagem import REPOS, TestNoEnrich as Base
        base = Base()
        base._depth(monkeypatch)
        monkeypatch.setattr(kbgraph, "repos_do_grafo", lambda: REPOS)
        monkeypatch.setattr(kbgraph, "pistas_do_contexto", lambda ctx, nomes: kbgraph.marcar_fora() or {})
        monkeypatch.setattr(kbgraph_mcp, "enabled", lambda: True)
        monkeypatch.setattr(alerts, "_grafo_estruturado", lambda repo: pytest.fail("grafo caiu: nao abre sessao MCP"))
        ctx = alerts._enrich(base._REC)
        assert ctx["repo_resolvido"]["repo"] == CROSS, "o repo foi resolvido antes da queda"
        assert ctx["coleta"]["grafo"] == "fora"

    @pytest.mark.parametrize("ctx, consulta", [
        ({"repo_resolvido": {"repo": CROSS, "como": "imagem", "ns": "app"}}, True),
        ({"repo_resolvido": {"repo": CROSS, "como": "imagem-sufixo", "provavel": True}}, False),
        ({}, False),
    ])
    def test_so_com_repo_que_se_pode_afirmar(self, monkeypatch, ctx, consulta):
        assert (alerts._repo_afirmavel(ctx) is not None) is consulta
