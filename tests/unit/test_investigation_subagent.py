# test_investigation_subagent.py — investigação escalonada (tool-use limitado) + gate _should_escalate.
import types

from rca_agent import alerts
from rca_agent.agents import investigation_subagent as inv
from rca_agent.models import Diagnosis


def _rec():
    return {"display_id": "P-1", "event.name": "Response time degradation",
            "event.category": "SLOWDOWN", "event.status": "CLOSED",
            "event.start": "2026-07-14T10:00:00", "affected_entity_ids": ["SERVICE-1"]}


def _context():
    return {"problem": _rec(), "affected_entities": [{"id": "SERVICE-1", "name": "svc", "type": "SERVICE"}]}


def _scripted(responses):
    """generate_fn injetável: devolve as ações em sequência; ao esgotar, sinaliza done."""
    seq = list(responses)

    def _gen(_state):
        return seq.pop(0) if seq else {"done": True}

    return _gen


class TestLoopComTeto:
    def test_respeita_max_calls(self, monkeypatch):
        # gerador nunca para -> o laço encerra pelo teto (max_calls)
        monkeypatch.setattr(inv.dynatrace_api, "fetch_change_events", lambda tf: [])
        gen = _scripted([{"tool": "changes"}, {"tool": "changes"}, {"tool": "changes"}])
        out = inv.run_investigation(_rec(), _context(), generate_fn=gen, max_calls=2)
        assert len(out["escalated"]) == 2

    def test_para_em_done(self):
        # done imediato -> nada coletado -> devolve {}
        out = inv.run_investigation(_rec(), _context(), generate_fn=_scripted([{"done": True}]), max_calls=3)
        assert out == {}

    def test_max_calls_zero_nao_investiga(self):
        out = inv.run_investigation(_rec(), _context(), generate_fn=_scripted([{"tool": "changes"}]), max_calls=0)
        assert out == {}


class TestDispatch:
    def test_mapeia_tool_para_fetch(self, monkeypatch):
        # a tool escolhida chama o fetch_* correspondente e a observação entra no resultado
        monkeypatch.setattr(inv.dynatrace_api, "fetch_service_health", lambda sids, tf: {"failures": {"max": 9}})
        gen = _scripted([{"tool": "service_health", "args": {"service_ids": ["SERVICE-1"]}}])
        out = inv.run_investigation(_rec(), _context(), generate_fn=gen, max_calls=1)
        assert out["escalated"][0]["observacao"] == {"failures": {"max": 9}}

    def test_tool_desconhecida_degrada_sem_quebrar(self):
        gen = _scripted([{"tool": "nao_existe"}])
        out = inv.run_investigation(_rec(), _context(), generate_fn=gen, max_calls=1)
        assert out["escalated"][0]["observacao"] == {"_desconhecida": "nao_existe"}

    def test_registra_tools_used(self, monkeypatch):
        monkeypatch.setattr(inv.dynatrace_api, "fetch_change_events", lambda tf: [{"deploy": 1}])
        out = inv.run_investigation(_rec(), _context(), generate_fn=_scripted([{"tool": "changes"}]), max_calls=1)
        assert out["tools_used"] == ["changes"]


class TestGuardedDql:
    def test_recusa_query_nao_readonly(self):
        r = inv._guarded_dql("delete from x", 'from:"a", to:"b"')
        assert "_recusado" in r

    def test_recusa_sem_janela(self):
        r = inv._guarded_dql("fetch logs | limit 5", 'from:"a", to:"b"')
        assert "_recusado" in r

    def test_aceita_fetch_com_janela(self, monkeypatch):
        # com prefixo read-only + from: presente, delega ao dql (mockado)
        monkeypatch.setattr(inv.dynatrace_api, "dql", lambda q, poll_attempts=12: [{"ok": 1}])
        r = inv._guarded_dql('fetch logs, from:"a", to:"b" | limit 5', 'from:"a", to:"b"')
        assert r == [{"ok": 1}]


class TestShouldEscalate:
    def _patch_cfg(self, monkeypatch, enabled=True, threshold=0.5):
        depth = types.SimpleNamespace(escalate_on_low_confidence=enabled, escalate_confidence_threshold=threshold)
        cfg = types.SimpleNamespace(alerts=types.SimpleNamespace(depth=depth))
        monkeypatch.setattr(alerts, "get_config", lambda: cfg)

    def test_confianca_baixa_escala(self, monkeypatch):
        self._patch_cfg(monkeypatch)
        assert alerts._should_escalate(Diagnosis(hypothesis="x", confidence=0.4), {}) is True

    def test_confianca_alta_com_sinais_nao_escala(self, monkeypatch):
        self._patch_cfg(monkeypatch)
        ctx = {"affected_entities": [{"id": "SERVICE-1"}], "service_health": {"failures": {"max": 1}}}
        assert alerts._should_escalate(Diagnosis(hypothesis="x", confidence=0.9), ctx) is False

    def test_desabilitado_nunca_escala(self, monkeypatch):
        self._patch_cfg(monkeypatch, enabled=False)
        assert alerts._should_escalate(Diagnosis(hypothesis="x", confidence=0.1), {}) is False

    def test_servico_sem_sinais_escala_mesmo_com_confianca_alta(self, monkeypatch):
        self._patch_cfg(monkeypatch)
        ctx = {"affected_entities": [{"id": "SERVICE-1"}]}  # serviço afetado, sem breakdown/health
        assert alerts._should_escalate(Diagnosis(hypothesis="x", confidence=0.9), ctx) is True
