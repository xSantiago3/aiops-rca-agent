"""O repo do alerta sai da IMAGEM que roda na namespace do alerta -- e restringe a busca de código.

O caso: o mesmo `ProposalService#listOrdersInCore` existe em 3 forks no grafo; o
Deployment `sales-graphql-app` não diz qual. Na namespace do alerta (app) roda
`.../acme.cross.bff.graphql.app:3.61.2` -- o repo certo. Os nomes abaixo são sintéticos, no
formato dos de produção (prefixo legado de imagem, forks com sufixo, repos homônimos).
"""
import types

import pytest

from rca_agent import alerts
from rca_agent.tools import kbgraph

REPOS = [
    "acme.cross.bff.graphql.app", "portal.catalog.bff.graphql.app",
    "portal.catalog-branch.bff.graphql.app", "portal.catalog.api.domains.app",
    "acme.cross.core.proposal-b2b.app",
    "devops.ret.core.messenger.app", "acme.cross.core.messenger.app",
]


def _cfg(url="http://g"):
    return types.SimpleNamespace(settings=types.SimpleNamespace(graph_api_url=url))


class TestRepoPelaImagem:
    def test_nome_identico(self):
        assert kbgraph.repo_pela_imagem("acme.cross.bff.graphql.app", REPOS) == {
            "repo": "acme.cross.bff.graphql.app", "como": "imagem"}

    def test_so_pontuacao_diferente(self):
        assert kbgraph.repo_pela_imagem("portal-catalog-api-domains.app", REPOS) == {
            "repo": "portal.catalog.api.domains.app", "como": "imagem-normalizada"}

    def test_prefixo_legado_por_sufixo_e_PROVAVEL(self):
        assert kbgraph.repo_pela_imagem("ret-rca-core-proposal-b2b.app", REPOS) == {
            "repo": "acme.cross.core.proposal-b2b.app", "como": "imagem-sufixo", "provavel": True}

    def test_dois_candidatos_nao_escolhe(self):
        """`ret-my-org-core-messenger.app` termina igual a 2 repos do grafo."""
        assert kbgraph.repo_pela_imagem("ret-my-org-core-messenger.app", REPOS) == {}

    def test_normalizado_ambiguo_nao_escolhe(self):
        assert kbgraph.repo_pela_imagem("a.b.app", ["a-b.app", "a.b-app"]) == {}

    def test_sufixo_curto_nao_casa(self):
        assert kbgraph.repo_pela_imagem("ret-rca-app.app", ["x.y.app.app"]) == {}

    def test_infra_nao_casa(self):
        assert kbgraph.repo_pela_imagem("kafdrop", REPOS) == {}

    def test_vazio(self):
        assert kbgraph.repo_pela_imagem("", REPOS) == {}
        assert kbgraph.repo_pela_imagem("x", []) == {}


class TestCacheDeRepos:
    @pytest.fixture(autouse=True)
    def _limpa(self, monkeypatch):
        monkeypatch.setattr(kbgraph, "_cache_repos", {"quando": 0.0, "nomes": []})
        monkeypatch.setattr(kbgraph, "get_config", lambda: _cfg())

    def test_cacheia_por_uma_hora(self, monkeypatch):
        chamadas = []
        monkeypatch.setattr(kbgraph, "_get", lambda rota, p: chamadas.append(rota) or [{"name": "r1"}])
        assert kbgraph.repos_do_grafo() == ["r1"] and kbgraph.repos_do_grafo() == ["r1"]
        assert chamadas == ["repos"]

    def test_falha_NAO_fica_no_cache(self, monkeypatch):
        respostas = [kbgraph._FALHOU, [{"name": "r1"}]]
        monkeypatch.setattr(kbgraph, "_get", lambda rota, p: respostas.pop(0))
        assert kbgraph.repos_do_grafo() == []
        assert kbgraph.repos_do_grafo() == ["r1"]


class TestBuscaRestritaAoRepo:
    _FORKS = [
        {"id": "a", "name": "m", "fqcn": "com.x.S", "repo": "acme.cross.bff.graphql.app", "line": 260},
        {"id": "b", "name": "m", "fqcn": "com.x.S", "repo": "portal.catalog.bff.graphql.app", "line": 95},
        {"id": "c", "name": "m", "fqcn": "com.x.S", "repo": "portal.catalog-branch.bff.graphql.app", "line": 98},
    ]

    def _grafo(self, monkeypatch, resposta):
        monkeypatch.setattr(kbgraph, "get_config", lambda: _cfg())
        vistas = []
        monkeypatch.setattr(kbgraph, "_get", lambda rota, p: vistas.append((rota, dict(p))) or list(resposta))
        return vistas

    def test_so_o_repo_do_alerta_fica(self, monkeypatch):
        vistas = self._grafo(monkeypatch, self._FORKS)
        out = kbgraph.code_context(["com.x.S.m"], repo="acme.cross.bff.graphql.app")
        assert [n["id"] for n in out["code_for_failure"]] == ["a"]
        assert "code_for_failure_repos" not in out, "com o repo resolvido nao ha candidatos"
        assert vistas[0][1]["repo"] == "acme.cross.bff.graphql.app", "o grafo novo filtra no servidor"

    def test_achado_sem_campo_repo_fica(self, monkeypatch):
        """Grafo antigo nao devolve `repo`: nao ha com o que comparar."""
        self._grafo(monkeypatch, [{"id": "x", "name": "m", "fqcn": "com.x.S"}])
        assert kbgraph.code_context(["com.x.S.m"], repo="r")["code_for_failure"][0]["id"] == "x"

    def test_sem_repo_continua_marcando_candidatos(self, monkeypatch):
        self._grafo(monkeypatch, self._FORKS)
        assert len(kbgraph.code_context(["com.x.S.m"])["code_for_failure_repos"]) == 3

    def test_busca_por_nome_tambem_restrita(self, monkeypatch):
        vistas = self._grafo(monkeypatch, [])
        kbgraph.code_context([], [], ["sales-graphql-app"], repo="acme.cross.bff.graphql.app")
        busca = [p for rota, p in vistas if rota == "search"]
        assert busca and busca[0]["repo"] == "acme.cross.bff.graphql.app"

    def test_pistas_usa_o_repo_resolvido(self, monkeypatch):
        self._grafo(monkeypatch, self._FORKS)
        ctx = {"exceptions": [{"code.namespace": "com.x.S", "code.function": "m"}],
               "repo_resolvido": {"repo": "acme.cross.bff.graphql.app", "como": "imagem"}}
        out = kbgraph.pistas_do_contexto(ctx, [])
        assert [n["id"] for n in out["code_for_failure"]] == ["a"]

    def test_repo_PROVAVEL_nao_restringe(self, monkeypatch):
        """Por sufixo de nome e' provavel; um repo errado aqui esconderia o certo."""
        self._grafo(monkeypatch, self._FORKS)
        ctx = {"exceptions": [{"code.namespace": "com.x.S", "code.function": "m"}],
               "repo_resolvido": {"repo": "portal.catalog.bff.graphql.app", "como": "imagem-sufixo", "provavel": True}}
        assert len(kbgraph.pistas_do_contexto(ctx, [])["code_for_failure"]) == 3


class TestNoEnrich:
    """Um alerta de ponta a ponta no `_enrich`: as 3 namespaces do Deployment (blue/green), os
    spans dizendo app, e o repo que sai da imagem de app."""

    def _depth(self, monkeypatch):
        depth = types.SimpleNamespace(
            fetch_logs=False, fetch_traces=False, fetch_infra=False, fetch_changes=True,
            fetch_traces_detail=False, fetch_exceptions=False, fetch_baseline=False,
            baseline_days=7, max_traces=8, max_spans=10, window_padding_min=15, window_max_hours=3,
            deploy_window_hours=168, deploy_proximity_hours=2.0, recurrence_days=30,
        )
        monkeypatch.setattr(alerts, "get_config",
                            lambda: types.SimpleNamespace(alerts=types.SimpleNamespace(depth=depth)))
        monkeypatch.setattr(kbgraph, "get_config", lambda: _cfg())
        d = alerts.dynatrace_api
        monkeypatch.setattr(d, "fetch_service_k8s",
                            lambda ids, tf: [{"workload": "sales-graphql-app", "namespace": "app", "c": 600}])
        monkeypatch.setattr(d, "fetch_deploy_context", lambda wl, ps, window_hours=168: [
            {"workload": "sales-graphql-app", "ns": "app-green", "versao": "3.63.0", "evento": "troca",
             "imagem": "acme.cross.bff.graphql.app"},
            {"workload": "sales-graphql-app", "ns": "app", "versao": "3.61.2", "evento": "estavel",
             "imagem": "acme.cross.bff.graphql.app"},
            {"workload": "sales-graphql-app", "ns": "app-blue", "versao": "2.67.10", "evento": "estavel",
             "imagem": "ret-rca-sales-graphql.app"},
        ])
        for nome in ("fetch_recent_deploys", "fetch_k8s_events", "fetch_changes", "fetch_business_impact",
                     "fetch_failure_payloads", "fetch_failed_trace_ids"):
            if hasattr(d, nome):
                monkeypatch.setattr(d, nome, lambda *a, **k: [])
        monkeypatch.setattr(kbgraph, "_cache_repos", {"quando": 0.0, "nomes": []})

    _REC = {"display_id": "P-1000005", "event.start": "2026-10-14T12:15:35Z", "event.name": "Failure rate increase",
            "affected_entity_ids": ["SERVICE-1"], "affected_entity_names": ["sales-graphql-app"]}

    def test_repo_sai_da_imagem_da_namespace_do_alerta(self, monkeypatch):
        self._depth(monkeypatch)
        monkeypatch.setattr(kbgraph, "repos_do_grafo", lambda: REPOS)
        visto = {}
        monkeypatch.setattr(kbgraph, "pistas_do_contexto",
                            lambda ctx, nomes: visto.update(rr=ctx.get("repo_resolvido")) or {})
        ctx = alerts._enrich(self._REC)
        assert ctx["repo_resolvido"] == {"repo": "acme.cross.bff.graphql.app", "como": "imagem",
                                         "imagem": "acme.cross.bff.graphql.app",
                                         "workload": "sales-graphql-app", "ns": "app"}
        assert visto["rr"]["repo"] == "acme.cross.bff.graphql.app", "o casamento exato ja recebe o repo"

    def test_grafo_fora_nao_pede_a_lista_de_repos(self, monkeypatch):
        self._depth(monkeypatch)
        kbgraph.marcar_fora()                     # uma falha de rede recente com o grafo
        monkeypatch.setattr(kbgraph, "repos_do_grafo", lambda: pytest.fail("grafo fora: nao pede a lista"))
        ctx = alerts._enrich(self._REC)
        assert "repo_resolvido" not in ctx
