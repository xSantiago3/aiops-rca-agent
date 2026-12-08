"""O deploy que explica o alerta e o da namespace ONDE o servico falhou.

Caso tipico de blue/green: o mesmo Deployment roda uma versao em app (onde o alerta aconteceu),
outra mais nova em app-green (deploy de hoje, 15h) e uma terceira -- de OUTRO repo -- em
app-blue. Sem o filtro, o deploy de green das 15h viraria "a causa" do alerta de app.
"""
import types

from rca_agent import alerts

_NS = {"sales-graphql-app": {"app"}}


def _linha(ns, versao, chave="workload"):
    return {chave: "sales-graphql-app", "ns": ns, "versao": versao}


class TestNaNamespaceDoAlerta:
    def test_fica_so_a_namespace_do_alerta(self):
        linhas = [_linha("app-green", "3.63.0"), _linha("app", "3.61.2"), _linha("app-blue", "2.67.10")]
        assert alerts._na_namespace_do_alerta(linhas, _NS, "workload") == [_linha("app", "3.61.2")]

    def test_sem_linha_na_namespace_certa_mantem_tudo(self):
        """Cortar tudo apagaria o unico sinal de deploy que existe."""
        linhas = [_linha("app-green", "3.63.0")]
        assert alerts._na_namespace_do_alerta(linhas, _NS, "workload") == linhas

    def test_workload_sem_namespace_conhecida_passa(self):
        linhas = [{"workload": "dep-app", "ns": "x", "versao": "1"}, _linha("app", "3.61.2")]
        assert alerts._na_namespace_do_alerta(linhas, _NS, "workload") == linhas

    def test_sem_mapa_nao_mexe(self):
        linhas = [_linha("a", "1"), _linha("b", "2")]
        assert alerts._na_namespace_do_alerta(linhas, {}, "workload") == linhas

    def test_recent_deploys_usa_owner(self):
        linhas = [_linha("app-green", "3.63.0", "owner"), _linha("app", "3.61.2", "owner")]
        assert alerts._na_namespace_do_alerta(linhas, _NS, "owner") == [_linha("app", "3.61.2", "owner")]


class TestNoEnrich:
    def _depth(self, monkeypatch):
        depth = types.SimpleNamespace(
            fetch_logs=False, fetch_traces=False, fetch_infra=False, fetch_changes=True,
            fetch_traces_detail=False, fetch_exceptions=False, fetch_baseline=False,
            baseline_days=7, max_traces=8, max_spans=10, window_padding_min=15, window_max_hours=3,
            deploy_window_hours=168, deploy_proximity_hours=2.0, recurrence_days=30,
        )
        monkeypatch.setattr(alerts, "get_config",
                            lambda: types.SimpleNamespace(alerts=types.SimpleNamespace(depth=depth)))

    def test_deploy_context_so_da_namespace_do_alerta(self, monkeypatch):
        self._depth(monkeypatch)
        d = alerts.dynatrace_api
        monkeypatch.setattr(d, "fetch_service_k8s",
                            lambda ids, tf: [{"workload": "sales-graphql-app", "namespace": "app", "c": 10}])
        monkeypatch.setattr(d, "fetch_deploy_context", lambda wl, ps, window_hours=168: [
            {"workload": "sales-graphql-app", "ns": "app-green", "versao": "3.63.0", "evento": "troca"},
            {"workload": "sales-graphql-app", "ns": "app", "versao": "3.61.2", "evento": "estavel"},
        ])
        for nome in ("fetch_recent_deploys", "fetch_k8s_events", "fetch_changes", "fetch_business_impact",
                     "fetch_failure_payloads", "fetch_failed_trace_ids"):
            if hasattr(d, nome):
                monkeypatch.setattr(d, nome, lambda *a, **k: [])
        ctx = alerts._enrich({"display_id": "P-1000005", "event.start": "2026-10-14T12:15:35Z",
                              "affected_entity_ids": ["SERVICE-1"], "affected_entity_names": ["sales-graphql-app"]})
        assert [(x["ns"], x["versao"], x["papel"]) for x in ctx["deploy_context"]] == [("app", "3.61.2", "afetado")]
