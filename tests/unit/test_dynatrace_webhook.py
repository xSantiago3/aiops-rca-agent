"""Testes do webhook inbound do Dynatrace (spec: API-webhook-dynatrace). Puros — sem rede.

O _process (que faz DQL + LLM) é substituído por um dublê; validamos auth, 202 e agendamento.
"""

from __future__ import annotations  # anotações de tipo adiantadas

import types  # stubs de config

from fastapi.testclient import TestClient  # cliente de teste do FastAPI

from rca_agent.api import dynatrace_webhook  # módulo sob teste
from rca_agent.api.main import app  # app com o router registrado

client = TestClient(app)


def _stub_cfg(token: str, header: str = "X-RCA-Token", delay: int = 0):  # config mínima do webhook
    return types.SimpleNamespace(
        settings=types.SimpleNamespace(
            dt_webhook_token=token, webhook_header=header, webhook_delay_seconds=delay
        )
    )


def test_webhook_aceita_e_agenda(monkeypatch):  # 202 + background disparado, sem token exigido
    capturado = {}
    monkeypatch.setattr(dynatrace_webhook, "_process", lambda payload: capturado.update(payload=payload))
    monkeypatch.setattr(dynatrace_webhook, "get_config", lambda: _stub_cfg(""))

    r = client.post("/webhook/dynatrace", json={"display_id": "P-123", "event.status": "ACTIVE"})

    assert r.status_code == 202
    assert r.json()["problem_id"] == "P-123"                 # extraiu o display_id
    assert capturado["payload"]["display_id"] == "P-123"     # a tarefa em background rodou


def test_webhook_401_token_errado(monkeypatch):  # com segredo configurado, token errado = 401
    monkeypatch.setattr(dynatrace_webhook, "_process", lambda payload: None)
    monkeypatch.setattr(dynatrace_webhook, "get_config", lambda: _stub_cfg("segredo"))

    r = client.post("/webhook/dynatrace", json={"display_id": "P-1"},
                    headers={"X-RCA-Token": "errado"})

    assert r.status_code == 401


def test_webhook_token_certo_passa(monkeypatch):  # token correto -> 202
    monkeypatch.setattr(dynatrace_webhook, "_process", lambda payload: None)
    monkeypatch.setattr(dynatrace_webhook, "get_config", lambda: _stub_cfg("segredo"))

    r = client.post("/webhook/dynatrace", json={"display_id": "P-1"},
                    headers={"X-RCA-Token": "segredo"})

    assert r.status_code == 202


def test_webhook_header_por_cliente(monkeypatch):  # header configurável (multi-tenant): X-ClienteD-Token
    monkeypatch.setattr(dynatrace_webhook, "_process", lambda payload: None)
    monkeypatch.setattr(dynatrace_webhook, "get_config",
                        lambda: _stub_cfg("segredo", header="X-ClienteD-Token"))

    r = client.post("/webhook/dynatrace", json={"display_id": "P-1"},
                    headers={"X-ClienteD-Token": "segredo"})

    assert r.status_code == 202


def test_webhook_header_errado_do_outro_cliente(monkeypatch):  # header do cliente errado não autentica
    monkeypatch.setattr(dynatrace_webhook, "_process", lambda payload: None)
    monkeypatch.setattr(dynatrace_webhook, "get_config",
                        lambda: _stub_cfg("segredo", header="X-ClienteD-Token"))

    r = client.post("/webhook/dynatrace", json={"display_id": "P-1"},
                    headers={"X-RCA-Token": "segredo"})  # manda o header padrão p/ a instância de outro cliente

    assert r.status_code == 401


def test_gate_espera_antes_de_processar(monkeypatch):  # delay>0 -> dorme antes de processar
    chamadas = {}
    monkeypatch.setattr(dynatrace_webhook, "_process", lambda payload: chamadas.setdefault("proc", payload))
    monkeypatch.setattr(dynatrace_webhook.time, "sleep", lambda s: chamadas.setdefault("sleep", s))

    dynatrace_webhook._gate_then_process({"display_id": "P-1"}, 600)

    assert chamadas["sleep"] == 600


def test_gate_sem_espera_quando_zero(monkeypatch):  # delay=0 -> não dorme (comportamento antigo)
    chamadas = {}
    monkeypatch.setattr(dynatrace_webhook, "_process", lambda payload: None)
    monkeypatch.setattr(dynatrace_webhook.time, "sleep", lambda s: chamadas.setdefault("sleep", s))

    dynatrace_webhook._gate_then_process({"display_id": "P-1"}, 0)

    assert "sleep" not in chamadas


def test_process_descarta_problem_fechado(monkeypatch):  # fechou na espera -> não diagnostica (sem LLM)
    chamou_diagnose = {}
    monkeypatch.setattr(dynatrace_webhook.dynatrace_api, "get_problem", lambda display_id: {"display_id": "P-1"})
    monkeypatch.setattr(dynatrace_webhook, "to_problem",
                        lambda rec: types.SimpleNamespace(status="CLOSED", problem_id="P-1"))
    monkeypatch.setattr(dynatrace_webhook, "diagnose_with_context", lambda rec: chamou_diagnose.setdefault("x", True))
    monkeypatch.setattr(dynatrace_webhook, "get_config",
                        lambda: types.SimpleNamespace(alerts=types.SimpleNamespace(
                            filters=types.SimpleNamespace(skip_statuses=["CLOSED", "RESOLVED"]))))

    dynatrace_webhook._process({"display_id": "P-1"})

    assert chamou_diagnose == {}


def test_extract_display_id_aninhado():  # aceita evento aninhado em "event"
    assert dynatrace_webhook._extract_display_id({"event": {"display_id": "P-9"}}) == "P-9"
    assert dynatrace_webhook._extract_display_id({"ProblemID": "P-7"}) == "P-7"
    assert dynatrace_webhook._extract_display_id({}) == ""
