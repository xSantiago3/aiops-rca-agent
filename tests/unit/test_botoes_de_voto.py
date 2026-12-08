"""Botões de voto do card (👍 / 👎 / 🔕): só com o endereço do grafo que o NAVEGADOR alcança."""
import types
import urllib.parse

import pytest

from rca_agent.models import Diagnosis, DynatraceProblem
from rca_agent.tools import teams


def _cfg(url):
    return types.SimpleNamespace(settings=types.SimpleNamespace(graph_public_url=url))


def _card(monkeypatch, url, pid="P-1000005"):
    monkeypatch.setattr(teams, "get_config", lambda: _cfg(url))
    p = DynatraceProblem(problem_id=pid, title="t", severity="ERROR", status="OPEN", url="https://dt/p/1")
    return teams.build_card(p, Diagnosis(hypothesis="h"))


def test_tres_botoes_para_a_confirmacao_no_grafo(monkeypatch):
    card = _card(monkeypatch, "https://portal.example.com/grafo/tenant-a/")
    votos = [a for a in card["actions"] if "/api/feedback?" in a.get("url", "")]
    assert [a["title"] for a in votos] == ["👍 Causa certa", "👎 Causa errada", "🔕 Ruído"]
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(votos[1]["url"]).query)
    assert votos[1]["url"].startswith("https://portal.example.com/grafo/tenant-a/api/feedback?")
    assert q == {"problem": ["P-1000005"], "voto": ["errado"]}


def test_sem_endereco_publico_sem_botao(monkeypatch):
    """Link para rota que o usuário não alcança é pior que botão nenhum."""
    card = _card(monkeypatch, "")
    assert [a["title"] for a in card["actions"]] == ["🔗 Abrir no Dynatrace"]


@pytest.mark.parametrize("pid", ["", "P-1", "X-1000009", "P-1 or 1"])
def test_problem_sem_formato_sem_botao(monkeypatch, pid):
    card = _card(monkeypatch, "https://g/grafo/x", pid=pid)
    assert not any("/api/feedback" in a.get("url", "") for a in card["actions"])


def test_config_le_GRAPH_PUBLIC_URL(monkeypatch):
    from rca_agent.config import Settings
    monkeypatch.setenv("GRAPH_PUBLIC_URL", "https://g/grafo/tenant-a")
    assert Settings().graph_public_url == "https://g/grafo/tenant-a"
