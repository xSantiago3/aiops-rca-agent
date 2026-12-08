# test_no_self_delegation.py — regressão: o agente NUNCA delega ao humano o que ele investiga sozinho.
# Guarda determinística (sem rede/LLM): (1) goldens de referência e (2) o fallback heurístico REAL.
import glob
import json
import os

import pytest

from rca_agent import alerts, eval_rules

_FIXTURES = sorted(glob.glob(os.path.join(os.path.dirname(__file__), os.pardir, "data", "diagnostico", "*.json")))
_IDS = [os.path.splitext(os.path.basename(p))[0] for p in _FIXTURES]


def _load(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


@pytest.mark.parametrize("path", _FIXTURES, ids=_IDS)
class TestGoldensDeReferencia:
    def test_drilldown_sem_auto_delegacao(self, path):
        snap = _load(path)
        assert eval_rules.detect_drilldown_delegation(snap["diagnosis"]) == []

    def test_sem_regressao_de_erro(self, path):
        snap = _load(path)
        findings = eval_rules.evaluate(snap["diagnosis"], snap.get("context", {}))
        assert not eval_rules.has_regression(findings)


class TestHeuristicoReal:
    def _rec(self):
        return {"display_id": "P-1", "event.name": "CPU saturation",
                "event.category": "RESOURCE_CONTENTION", "event.status": "OPEN",
                "affected_entity_ids": ["HOST-1"]}

    def _context(self):
        return {"host_health": {"cpu": {"min": 40, "max": 98, "avg": 80, "last": 95, "points": 18}}}

    def test_nao_delega_investigacao_no_drilldown(self):
        d = alerts._diagnose_heuristic(self._rec(), self._context())
        assert eval_rules.detect_drilldown_delegation(d) == []

    def test_cita_dado_ja_coletado_no_drilldown(self):
        d = alerts._diagnose_heuristic(self._rec(), self._context())
        assert any("CPU" in s.detalhe for s in d.drilldown)

    def test_sem_contexto_ainda_nao_delega(self):
        d = alerts._diagnose_heuristic(self._rec(), None)
        assert eval_rules.detect_drilldown_delegation(d) == []
