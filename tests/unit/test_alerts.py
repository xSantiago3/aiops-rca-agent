"""Testes da Fase 1 (spec: ALERTS-config + TOOL-teams). Puros — sem rede.

ONDE MEXER: ao mudar alerts.yaml/roteamento ou o layout do card, atualize aqui.
"""

from __future__ import annotations  # anotações de tipo adiantadas

import json  # serializar o card nos asserts
import sys  # para injetar um httpx falso
import types  # idem

import pytest  # para asserts de exceção (failover)

from rca_agent.config import get_config  # config (alerts.yaml)
from rca_agent.models import (  # schemas usados nos testes
    AffectedEntity,
    Diagnosis,
    DynatraceProblem,
    Evidence,
)
from rca_agent.tools import teams  # módulo sob teste


def test_alerts_config_carrega():  # alerts.yaml carrega com fontes e destinos
    cfg = get_config()
    assert cfg.alerts.dynatrace_sources          # há ao menos 1 fonte Dynatrace
    assert cfg.alerts.teams_targets              # há ao menos 1 destino Teams
    assert cfg.get_dynatrace_source("prod-cluster")  # acha a fonte pelo nome


def test_routing_default():  # routing {} deve cair no destino default
    cfg = get_config()
    alvo = cfg.alerts.route({"management_zone": "Qualquer"})  # atributos quaisquer
    assert alvo.name == "sre-geral"              # cai na regra default


def test_build_card_tem_conteudo():  # o Adaptive Card reúne título, causa raiz e link
    prob = DynatraceProblem(
        problem_id="P-1", title="Latência alta no checkout", severity="PERFORMANCE", status="OPEN",
        affected_entities=[AffectedEntity(name="svc-pagamentos", type="SERVICE")],
        url="https://dt.example/#problems/problemdetails;pid=P-1",
    )
    diag = Diagnosis(
        hypothesis="Fila de pagamentos saturada", confidence=0.82,
        evidence=[Evidence(source="dynatrace", ref="P-1", summary="latência do serviço subiu 5x")],
        recommended_actions=["Escalar os consumidores da fila"],
    )
    card = teams.build_card(prob, diag)
    assert card["type"] == "AdaptiveCard"                                   # é um Adaptive Card
    assert "Latência alta" in json.dumps(card, ensure_ascii=False)          # título presente (aninhado no header)
    assert card["actions"][0]["url"].startswith("https://dt.example")       # botão p/ Dynatrace


def test_send_dry_run_nao_envia():  # com dry-run, não envia (só preview)
    prob = DynatraceProblem(problem_id="P-2", title="teste")
    diag = Diagnosis(hypothesis="hip", confidence=0.5)
    res = teams.send("sre-geral", prob, diag, dry_run=True)
    assert res.dry_run is True and res.sent is False


def test_send_real_faz_post(monkeypatch):  # sem dry-run, faz POST no webhook (httpx falso)
    # isola do store real de dedupe (.state/dedupe.db): sem isso, execuções repetidas
    # acumulam o problem "P-3" e o GATE 2 (throttle diário) faz o teste falhar intermitente
    monkeypatch.setattr(teams.dedupe, "count_today", lambda problem: 0)
    monkeypatch.setattr(teams.dedupe, "record", lambda problem: None)
    monkeypatch.setenv("TEAMS_SRE_URL", "https://fake.local/webhook")  # webhook resolvido do env
    monkeypatch.setattr(get_config().alerts.teams, "backend", "webhook")  # força webhook (o alerts.yaml pode usar outro backend)
    chamadas = {}
    fake_httpx = types.ModuleType("httpx")

    def _post(url, json=None, timeout=None):  # dublê de httpx.post
        chamadas["url"] = url
        chamadas["json"] = json

        class _R:  # resposta simulada
            status_code = 202
            text = "Accepted"

        return _R()

    fake_httpx.post = _post
    monkeypatch.setitem(sys.modules, "httpx", fake_httpx)  # teams.send fará 'import httpx' e pegará este

    prob = DynatraceProblem(problem_id="P-3", title="z")
    diag = Diagnosis(hypothesis="w", confidence=0.9)
    res = teams.send("sre-geral", prob, diag, dry_run=False)

    assert res.sent is True and res.dry_run is False
    assert chamadas["url"] == "https://fake.local/webhook"          # postou na URL do webhook
    assert chamadas["json"]["type"] == "message"                    # envelope do Workflows
    assert chamadas["json"]["attachments"][0]["contentType"] == "application/vnd.microsoft.card.adaptive"


# --------------------------------------------------------------------------- #
# Failover de LLM (primário -> reserva -> heurística)
# --------------------------------------------------------------------------- #
def _cfg_stub(com_reserva: bool):  # config mínima p/ exercitar invoke_chat sem tocar no .env real
    chat = types.SimpleNamespace(provider="azure_openai", model="gpt-4o")
    fb = types.SimpleNamespace(provider="anthropic", model="claude") if com_reserva else None
    return types.SimpleNamespace(llm=types.SimpleNamespace(chat=chat, chat_fallback=fb))


class _Falha:  # LLM que sempre falha
    def invoke(self, _messages):
        raise RuntimeError("LLM fora do ar")


class _Ok:  # LLM que responde um JSON
    def __init__(self, content='{"ok": 1}'):
        self.content = content

    def invoke(self, _messages):
        return types.SimpleNamespace(content=self.content)


def test_invoke_chat_usa_reserva_quando_primario_falha(monkeypatch):
    from rca_agent import llm
    monkeypatch.setattr(llm, "get_config", lambda: _cfg_stub(com_reserva=True))
    monkeypatch.setattr(llm, "get_chat_model", lambda: _Falha())
    monkeypatch.setattr(llm, "get_chat_model_fallback", lambda: _Ok('{"fonte": "reserva"}'))

    resp = llm.invoke_chat([("user", "x")])
    assert resp.content == '{"fonte": "reserva"}'   # a reserva respondeu


def test_invoke_chat_levanta_quando_todos_falham(monkeypatch):
    from rca_agent import llm
    monkeypatch.setattr(llm, "get_config", lambda: _cfg_stub(com_reserva=True))
    monkeypatch.setattr(llm, "get_chat_model", lambda: _Falha())
    monkeypatch.setattr(llm, "get_chat_model_fallback", lambda: _Falha())

    with pytest.raises(RuntimeError):
        llm.invoke_chat([("user", "x")])


def test_diagnose_cai_na_heuristica_sem_llm(monkeypatch):
    from rca_agent import alerts, llm
    # nenhum LLM disponível: invoke_chat sempre levanta
    def _boom(_messages):
        raise RuntimeError("sem LLM")
    monkeypatch.setattr(llm, "invoke_chat", _boom)
    # isola o teste da rede: o foco é o fallback heurístico, não a coleta
    monkeypatch.setattr(alerts, "_enrich", lambda rec: {"problem": rec})

    rec = {"event.name": "Falha no checkout", "event.category": "ERROR",
           "event.status": "OPEN", "display_id": "P-9"}
    d = alerts.diagnose(rec)
    assert "Falha no checkout" in d.hypothesis   # veio da heurística
    assert d.drilldown                            # heurística sempre monta o drilldown de causa raiz


# --------------------------------------------------------------------------- #
# Parse robusto da resposta do LLM (provider-agnóstico)
# --------------------------------------------------------------------------- #
def test_parse_json_robusto():
    from rca_agent.alerts import _parse_json
    assert _parse_json('{"a": 1}')["a"] == 1                              # JSON puro
    assert _parse_json('```json\n{"a": 2}\n```')["a"] == 2                # com cerca de código
    assert _parse_json('Claro! Segue:\n{"a": 3}\nEspero ter ajudado.')["a"] == 3  # prosa em volta
    assert _parse_json('{"msg": "use {chaves} literais", "n": 4}')["n"] == 4      # chaves dentro de string


# --------------------------------------------------------------------------- #
# Coerção do diagnóstico (robusta a variações de formato entre modelos)
# --------------------------------------------------------------------------- #
def test_coerce_acao_como_objeto_vira_string():
    from rca_agent.alerts import _coerce_diagnosis
    # GPT-5.x às vezes embrulha ações em {'action': ...} — deve virar string
    out = _coerce_diagnosis({"recommended_actions": [{"action": "reiniciar pod"}]})
    assert out["recommended_actions"] == ["reiniciar pod"]


def test_coerce_evidencia_string_vira_dict():
    from rca_agent.alerts import _coerce_diagnosis
    # evidência como string simples deve virar {source, ref, summary}
    out = _coerce_diagnosis({"evidence": ["CPU em 98%"]})
    assert out["evidence"][0]["summary"] == "CPU em 98%"


def test_coerce_confidence_texto_vira_float():
    from rca_agent.alerts import _coerce_diagnosis
    # confidence como texto deve virar float no intervalo 0..1
    assert _coerce_diagnosis({"confidence": "0.8"})["confidence"] == 0.8


def test_coerce_hypothesis_lista_vira_string():
    from rca_agent.alerts import _coerce_diagnosis
    # hypothesis como lista deve ser unida em uma string
    out = _coerce_diagnosis({"hypothesis": ["causa A", "causa B"]})
    assert out["hypothesis"] == "causa A; causa B"
