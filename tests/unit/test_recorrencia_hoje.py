# test_recorrencia_hoje.py
"""O grafico de recorrencia nao pode dizer 0 hoje num card de hoje.

Nasceu de um card montado minutos depois de o problem abrir: o agregado do Grail ainda nao
contava a ocorrencia, e o card saiu com "ATIVO HA 6min" ao lado de "hoje = 0", somando uma a
menos que a verdade. A ocorrencia atual e fato: estamos processando o webhook dela.
"""

from rca_agent.tools import dynatrace_api


def _series(monkeypatch, buckets, start="2026-09-01T00:00:00"):
    monkeypatch.setattr(dynatrace_api, "_safe_dql", lambda q: [
        {"c": buckets, "timeframe": {"start": start + ".000000000Z"}, "interval": 86400000000000}])
    return dynatrace_api.fetch_recurrence_series("Alerta X", ["SERVICE-1"], days=8)


class TestOcorrenciaDeHoje:
    def test_ultimo_bucket_zero_vira_um(self, monkeypatch):
        out = _series(monkeypatch, [None, 2.0, 2.0, 1.0, 0.0])
        assert out[-1]["count"] == 1, "o alerta em diagnostico E uma ocorrencia de hoje"

    def test_ultimo_bucket_nulo_vira_um(self, monkeypatch):
        out = _series(monkeypatch, [1.0, 2.0, None])
        assert out[-1]["count"] == 1

    def test_nao_mexe_em_bucket_ja_positivo(self, monkeypatch):
        out = _series(monkeypatch, [1.0, 2.0, 7.0])
        assert out[-1]["count"] == 7, "o valor real do agregado manda quando existe"

    def test_nao_mexe_nos_dias_anteriores(self, monkeypatch):
        out = _series(monkeypatch, [None, 0.0, 2.0, 0.0])
        assert [d["count"] for d in out] == [0, 0, 2, 1],             "dia passado com zero e zero mesmo; so HOJE tem a garantia"

    def test_soma_reflete_a_correcao(self, monkeypatch):
        out = _series(monkeypatch, [None, 2.0, 2.0, 2.0, 3.0, 2.0, 2.0, 1.0, 0.0])
        assert sum(d["count"] for d in out) == 15, "era 14 no card e a verdade era 15"

    def test_serie_vazia_continua_vazia(self, monkeypatch):
        monkeypatch.setattr(dynatrace_api, "_safe_dql", lambda q: [])
        assert dynatrace_api.fetch_recurrence_series("X", ["SERVICE-1"]) == []

    def test_rotulos_seguem_o_timeframe(self, monkeypatch):
        out = _series(monkeypatch, [1.0, 1.0, 1.0])
        assert [d["day"] for d in out] == ["01/09", "02/09", "03/09"]
