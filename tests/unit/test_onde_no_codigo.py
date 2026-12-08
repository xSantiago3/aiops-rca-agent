"""🧭 Onde no código: o card do Teams aponta repo, classe.método e arquivo:linha, com link no ADO.

O formato foi conferido num ADO real: o caminho no repo, a branch master e a linha do método -- o
mesmo ponto que o card do self-healing cita, só que no card do Teams, minutos antes. Os nomes
abaixo são sintéticos.
"""
import json
import types

import pytest

from rca_agent import alerts
from rca_agent.models import Diagnosis, DynatraceProblem
from rca_agent.tools import kbgraph, teams

CROSS = "acme.cross.bff.graphql.app"
_ACHADO = {"id": "f", "name": "listOrdersInCore", "fqcn": "com.example.app.query.services.ProposalService",
           "file": f"{CROSS}/main/java/com/my-org/app/query/services/ProposalService.java",
           "repo": CROSS, "line": 260, "end_line": 283}
_FORK = dict(_ACHADO, id="g", repo="portal.catalog.bff.graphql.app",
             file="portal.catalog.bff.graphql.app/main/java/com/my-org/app/query/services/ProposalService.java",
             line=95, end_line=121)


@pytest.fixture(autouse=True)
def _destino(monkeypatch):
    monkeypatch.setattr(kbgraph, "_cache_ado", {"quando": 0.0, "destino": None})
    monkeypatch.setattr(kbgraph, "get_config",
                        lambda: types.SimpleNamespace(settings=types.SimpleNamespace(graph_api_url="http://g")))
    monkeypatch.setattr(kbgraph, "_get", lambda rota, p: {"ado_org": "my-org", "ado_project": "Demo Project"}
                        if rota == "health" else [])


class TestQualCodigoEntra:
    def test_repo_da_imagem_escolhe_entre_os_forks(self):
        ctx = {"kbgraph": {"code_for_failure": [_FORK, _ACHADO], "code_for_failure_repos": [CROSS, "portal.catalog.bff.graphql.app"]},
               "repo_resolvido": {"repo": CROSS, "como": "imagem", "ns": "app"}}
        out = alerts._build_codigo(ctx)
        assert [(c["repo"], c["linha"]) for c in out] == [(CROSS, 260)]
        assert out[0]["caminho"] == "/src/main/java/com/my-org/app/query/services/ProposalService.java"
        assert out[0]["classe"] == "ProposalService" and out[0]["metodo"] == "listOrdersInCore"
        assert "imagem do deploy (app)" in out[0]["como"]

    def test_forks_sem_repo_resolvido_NAO_entram(self):
        """Mostrar o arquivo do fork errado é pior que não mostrar."""
        ctx = {"kbgraph": {"code_for_failure": [_FORK, _ACHADO], "code_for_failure_repos": [CROSS, "x"]}}
        assert alerts._build_codigo(ctx) == []

    def test_repo_PROVAVEL_nao_decide(self):
        ctx = {"kbgraph": {"code_for_failure": [_FORK, _ACHADO], "code_for_failure_repos": [CROSS, "x"]},
               "repo_resolvido": {"repo": CROSS, "como": "imagem-sufixo", "provavel": True}}
        assert alerts._build_codigo(ctx) == []

    def test_um_repo_so_entra_dizendo_por_que(self):
        out = alerts._build_codigo({"kbgraph": {"code_for_failure": [_ACHADO]}})
        assert out[0]["repo"] == CROSS and "único repo" in out[0]["como"]

    def test_achado_sem_repo_nao_entra(self):
        """Grafo antigo não devolve `repo`: sem ele não há como afirmar o repositório."""
        sem = {k: v for k, v in _ACHADO.items() if k != "repo"}
        assert alerts._build_codigo({"kbgraph": {"code_for_failure": [sem]}}) == []

    def test_no_maximo_tres(self):
        muitos = [dict(_ACHADO, id=str(i), name=f"m{i}") for i in range(6)]
        assert len(alerts._build_codigo({"kbgraph": {"code_for_failure": muitos}})) == 3


class TestLink:
    def test_link_na_master_com_as_linhas(self):
        url = kbgraph.link_da_linha(CROSS, "/src/main/java/A.java", 260, 283)
        assert url.startswith(f"https://dev.azure.com/my-org/Demo%20Project/_git/{CROSS}?")
        for parte in ("path=%2Fsrc%2Fmain%2Fjava%2FA.java", "version=GBmaster", "line=260", "lineEnd=283", "_a=contents"):
            assert parte in url

    def test_sem_destino_sem_link(self, monkeypatch):
        monkeypatch.setattr(kbgraph, "_get", lambda rota, p: kbgraph._FALHOU)
        assert kbgraph.link_da_linha(CROSS, "/src/a.java", 1) == ""

    def test_destino_em_cache_e_falha_fora_do_cache(self, monkeypatch):
        chamadas = []
        respostas = [kbgraph._FALHOU, {"ado_org": "o", "ado_project": "p"}]
        monkeypatch.setattr(kbgraph, "_get", lambda rota, p: chamadas.append(rota) or respostas.pop(0))
        assert kbgraph.destino_ado() is None
        assert kbgraph.destino_ado() == ("https://dev.azure.com/o", "p")
        assert kbgraph.destino_ado() == ("https://dev.azure.com/o", "p")
        assert chamadas == ["health", "health"]

    @pytest.mark.parametrize("arquivo, caminho", [
        (f"{CROSS}/main/java/A.java", "/src/main/java/A.java"),
        (f"{CROSS}/test/java/ATest.java", "/src/test/java/ATest.java"),
        (f"{CROSS}/pom.xml", "/pom.xml"),
        ("outro/main/java/A.java", "/outro/main/java/A.java"),
        ("", ""),
    ])
    def test_caminho_no_repo(self, arquivo, caminho):
        assert kbgraph.caminho_no_repo(arquivo, CROSS) == caminho


def _problem():
    return DynatraceProblem(problem_id="P-1000005", title="Failure rate increase", severity="ERROR",
                            status="OPEN", url="https://dt/problem/1")


class TestNoCard:
    def _card(self, codigo):
        return teams.build_card(_problem(), Diagnosis(hypothesis="h", codigo=codigo))

    def test_secao_visivel_com_link_e_botao(self):
        codigo = alerts._build_codigo({"kbgraph": {"code_for_failure": [_ACHADO]},
                                       "repo_resolvido": {"repo": CROSS, "como": "imagem", "ns": "app"}})
        card = self._card(codigo)
        texto = json.dumps(card, ensure_ascii=False)
        assert "🧭 Onde no código" in texto
        assert "**ProposalService.listOrdersInCore** — [ProposalService.java:260–283](https://dev.azure.com/" in texto
        assert f"repo `{CROSS}` · pela imagem do deploy (app)" in texto
        botoes = [a["title"] for a in card["actions"]]
        assert botoes == ["🔗 Abrir no Dynatrace", "📄 Abrir o código"]

    def test_logo_abaixo_da_investigacao(self):
        codigo = alerts._build_codigo({"kbgraph": {"code_for_failure": [_ACHADO]}})
        body = self._card(codigo)["body"]
        i = next(n for n, b in enumerate(body) if "Investigação inicial" in json.dumps(b, ensure_ascii=False))
        assert "Onde no código" in json.dumps(body[i + 1], ensure_ascii=False)

    def test_sem_codigo_sem_secao_e_sem_botao(self):
        card = self._card([])
        assert "Onde no código" not in json.dumps(card, ensure_ascii=False)
        assert [a["title"] for a in card["actions"]] == ["🔗 Abrir no Dynatrace"]


class TestDiagnosticoLevaOCodigo:
    def test_diagnose_with_context_preenche(self, monkeypatch):
        ctx = {"kbgraph": {"code_for_failure": [_ACHADO]}, "coleta": {}}
        monkeypatch.setattr(alerts, "_enrich", lambda rec: dict(ctx))
        monkeypatch.setattr(alerts, "_diagnose_llm", lambda c: Diagnosis(hypothesis="h", confidence=0.5))
        monkeypatch.setattr(alerts, "_should_escalate", lambda d, c: False)
        monkeypatch.setattr(alerts, "_avaliar_criticidade", lambda rec, c: None)
        monkeypatch.setattr(alerts, "_registrar_decisao", lambda d, c: None)
        d, _ = alerts.diagnose_with_context({"display_id": "P-1"})
        assert d.codigo and d.codigo[0]["linha"] == 260
