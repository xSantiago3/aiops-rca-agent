# test_dedupe.py
import types

import pytest

from rca_agent import dedupe
from rca_agent.models import AffectedEntity, DynatraceProblem


def _problem(sev="ERROR", ent="SERVICE-1"):
    return DynatraceProblem(
        problem_id="P-1", title="t", severity=sev, status="ACTIVE",
        affected_entities=[AffectedEntity(entity_id=ent, name="svc")],
    )


@pytest.fixture(autouse=True)
def _mem_backend(monkeypatch):
    # backend em memória + store limpo por teste (não toca sqlite/.state)
    dedupe._MEM.clear()
    cfg = types.SimpleNamespace(alerts=types.SimpleNamespace(
        dedupe=types.SimpleNamespace(backend="memory", daily_limit=3, path=".state/x.db")))
    monkeypatch.setattr(dedupe, "get_config", lambda: cfg)
    yield
    dedupe._MEM.clear()


class TestDedupe:
    def test_conta_zero_no_inicio(self):
        # sem registros, a contagem do dia é zero
        assert dedupe.count_today(_problem()) == 0

    def test_record_incrementa(self):
        # cada record incrementa o contador do (serviço + tipo) no dia
        p = _problem()
        dedupe.record(p)
        dedupe.record(p)
        assert dedupe.count_today(p) == 2

    def test_chave_separa_por_tipo(self):
        # mesmo serviço, tipos de erro diferentes -> contadores independentes
        dedupe.record(_problem(sev="ERROR"))
        assert dedupe.count_today(_problem(sev="SLOWDOWN")) == 0

    def test_chave_separa_por_servico(self):
        # tipos iguais, serviços diferentes -> contadores independentes
        dedupe.record(_problem(ent="SERVICE-1"))
        assert dedupe.count_today(_problem(ent="SERVICE-2")) == 0

    def test_sqlite_backend_incrementa(self, monkeypatch, tmp_path):
        # backend sqlite: record grava e count lê do arquivo
        db = str(tmp_path / "dedupe.db")
        cfg = types.SimpleNamespace(alerts=types.SimpleNamespace(
            dedupe=types.SimpleNamespace(backend="sqlite", daily_limit=3, path=db)))
        monkeypatch.setattr(dedupe, "get_config", lambda: cfg)
        p = _problem()
        dedupe.record(p)
        assert dedupe.count_today(p) == 1


class TestCorrelacaoEntreCategorias:
    """#7: a chave inclui a CATEGORIA, entao CPU saturado + lentidao + taxa de falha no MESMO
    servico contam como tres alertas e viram tres cards -- sendo um incidente so. Atras de flag
    porque ligar MUDA o que chega no Teams, e isso e decisao de operacao."""

    @staticmethod
    def _problema(sev, eid="SERVICE-1"):
        import types
        return types.SimpleNamespace(
            affected_entities=[types.SimpleNamespace(entity_id=eid, name="svc")],
            severity=sev)

    @staticmethod
    def _patch(monkeypatch, correlaciona):
        import types
        cfg = types.SimpleNamespace(alerts=types.SimpleNamespace(dedupe=types.SimpleNamespace(
            backend="memory", path="", reprocess_on_state_change=False, daily_limit=3,
            correlaciona_categorias=correlaciona, janela_incidente_min=15)))
        monkeypatch.setattr(dedupe, "get_config", lambda: cfg)

    def test_desligado_separa_por_categoria(self, monkeypatch):
        self._patch(monkeypatch, False)
        assert dedupe._key(self._problema("RESOURCE_CONTENTION")) \
            != dedupe._key(self._problema("SLOWDOWN"))          # comportamento de hoje, preservado

    def test_ligado_junta_as_categorias_do_mesmo_servico(self, monkeypatch):
        self._patch(monkeypatch, True)
        assert dedupe._key(self._problema("RESOURCE_CONTENTION")) \
            == dedupe._key(self._problema("SLOWDOWN"))          # um incidente, um orcamento

    def test_ligado_ainda_separa_servicos_diferentes(self, monkeypatch):
        self._patch(monkeypatch, True)
        assert dedupe._key(self._problema("SLOWDOWN")) \
            != dedupe._key(self._problema("SLOWDOWN", eid="SERVICE-2"))

    def test_config_sem_a_flag_nao_quebra(self, monkeypatch):
        # alerts.yaml antigo / config simulada sem o campo: cai no comportamento de hoje
        import types
        cfg = types.SimpleNamespace(alerts=types.SimpleNamespace(dedupe=types.SimpleNamespace(
            backend="memory", path="", reprocess_on_state_change=False, daily_limit=3)))
        monkeypatch.setattr(dedupe, "get_config", lambda: cfg)
        assert dedupe._key(self._problema("RESOURCE_CONTENTION")) \
            != dedupe._key(self._problema("SLOWDOWN"))
