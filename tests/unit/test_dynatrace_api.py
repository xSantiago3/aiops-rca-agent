# test_dynatrace_api.py
import types
from datetime import datetime, timedelta, timezone

import pytest

from rca_agent.tools import dynatrace_api
from rca_agent.tools.base import ToolError


@pytest.fixture(autouse=True)
def _clear_token_cache():
    # O cache mora em _BEARERS (por CREDENCIAL), não em _token — limpa antes/depois p/ isolar.
    # Deixou de ser @lru_cache: lru_cache não tem prazo e o JWT do SSO expira.
    #
    # Isto não é higiene opcional: sem o clear, `test_token_falha_levanta` recebe o JWT que
    # `test_token_sucesso` deixou no cache (mesma credencial `dt0s02.ID.SEC`) e NÃO levanta.
    # O teste do erro passaria a testar o sucesso, em silêncio.
    dynatrace_api._bearer_cache_clear()
    yield
    dynatrace_api._bearer_cache_clear()


def _cfg(url="https://t.example", token="dt0s02.ID.SEC", dt_client_secret=""):
    # dt_client_secret = credencial do TIME (entrega). Vazia por default: a maioria dos testes
    # olha a INVESTIGAÇÃO, que usa o token do cliente.
    return types.SimpleNamespace(
        settings=types.SimpleNamespace(dynatrace_env_url=url, dynatrace_api_token=token,
                                       dt_client_secret=dt_client_secret)
    )


class TestEntityFilter:
    def test_monta_filtro_in(self):
        # _entity_filter gera 'in(field, array("a", "b"))'
        assert dynatrace_api._entity_filter(["a", "b"], "dt.source_entity") == \
            'in(dt.source_entity, array("a", "b"))'

    def test_limita_a_dez_ids(self):
        # usa no máximo 10 ids (20 aspas)
        ids = [str(i) for i in range(20)]
        assert dynatrace_api._entity_filter(ids, "f").count('"') == 20


class TestCfg:
    def test_faltando_credencial_levanta(self, monkeypatch):
        # _cfg exige env_url e token no .env
        monkeypatch.setattr(dynatrace_api, "get_config", lambda: _cfg(url="", token=""))
        with pytest.raises(ToolError):
            dynatrace_api._cfg()


class TestSafeDql:
    def test_degrada_em_toolerror(self, monkeypatch):
        # _safe_dql devolve [] quando o dql falha (ex.: falta de escopo)
        def _boom(_q):
            raise ToolError("403")
        monkeypatch.setattr(dynatrace_api, "dql", _boom)
        assert dynatrace_api._safe_dql("fetch logs") == []


class TestFetchHelpers:
    def test_fetch_error_logs_delega_ao_dql(self, monkeypatch):
        # fetch_error_logs devolve os logs de ERRO coletados (janela, sem filtro de entidade)
        monkeypatch.setattr(dynatrace_api, "dql", lambda q: [{"loglevel": "ERROR"}])
        assert dynatrace_api.fetch_error_logs("from:now()-2h")[0]["loglevel"] == "ERROR"

    def test_fetch_events_sem_entidades(self):
        # fetch_events retorna [] quando não há entidades
        assert dynatrace_api.fetch_events([]) == []

    def test_fetch_spans_sem_entidades(self):
        # fetch_spans retorna [] sem entidades
        assert dynatrace_api.fetch_spans([]) == []

    def test_fetch_service_health_sem_ids(self):
        # fetch_service_health retorna {} sem serviços
        assert dynatrace_api.fetch_service_health([]) == {}

    def test_fetch_service_health_resume_series(self, monkeypatch):
        # golden signals: resume a série de failures (max)
        monkeypatch.setattr(dynatrace_api, "dql", lambda q: [{"failures": [0.0, 10.0, 5.0]}])
        assert dynatrace_api.fetch_service_health(["SERVICE-1"], "from:now()-2h")["failures"]["max"] == 10.0

    def test_fetch_host_health_sem_ids(self):
        # fetch_host_health retorna {} sem hosts
        assert dynatrace_api.fetch_host_health([]) == {}

    def test_fetch_host_health_resume_cpu(self, monkeypatch):
        # saúde de host: resume a série de CPU (max)
        monkeypatch.setattr(dynatrace_api, "dql", lambda q: [{"cpu": [10.0, 90.0], "memory": [50.0]}])
        assert dynatrace_api.fetch_host_health(["HOST-1"], "from:now()-2h")["cpu"]["max"] == 90.0

    def test_fetch_spans_delega_ao_dql(self, monkeypatch):
        # fetch_spans devolve os records do dql quando há entidades
        monkeypatch.setattr(dynatrace_api, "dql", lambda q: [{"span.name": "GET /"}])
        assert dynatrace_api.fetch_spans(["SERVICE-1"], "from:now()-2h")[0]["span.name"] == "GET /"

    def test_fetch_events_delega_ao_dql(self, monkeypatch):
        # fetch_events devolve os records do dql quando há entidades
        monkeypatch.setattr(dynatrace_api, "dql", lambda q: [{"event.name": "x"}])
        assert dynatrace_api.fetch_events(["E-1"], "from:now()-2h")[0]["event.name"] == "x"

    def test_fetch_change_events_delega_ao_dql(self, monkeypatch):
        # fetch_change_events devolve o que o dql retornar (best-effort)
        monkeypatch.setattr(dynatrace_api, "dql", lambda q: [{"event.type": "CUSTOM_DEPLOYMENT"}])
        assert dynatrace_api.fetch_change_events("from:now()-2h")[0]["event.type"] == "CUSTOM_DEPLOYMENT"


class TestScopedErrorLogs:
    def test_namespace_escopa_query(self, monkeypatch):
        # com namespace, a query filtra por k8s.namespace.name (corrige a contaminação global)
        cap = {}
        monkeypatch.setattr(dynatrace_api, "_safe_dql", lambda q: cap.update(q=q) or [])
        dynatrace_api.fetch_error_logs("from:now()-2h", namespace="app")
        assert 'k8s.namespace.name == "app"' in cap["q"]

    def test_entity_ids_escopa_por_source_entity(self, monkeypatch):
        # sem namespace mas com entidades, escopa por dt.source_entity
        cap = {}
        monkeypatch.setattr(dynatrace_api, "_safe_dql", lambda q: cap.update(q=q) or [])
        dynatrace_api.fetch_error_logs("from:now()-2h", entity_ids=["AZURE_WEB_APP-1"])
        assert "in(dt.source_entity, array(" in cap["q"]

    def test_global_dedup_por_assinatura(self, monkeypatch):
        # fallback global deduplica logs de mesma assinatura (nenhum workflow domina)
        logs = [{"content": "same", "azure.resource.name": "R"},
                {"content": "same", "azure.resource.name": "R"},
                {"content": "diff", "azure.resource.name": "R"}]
        monkeypatch.setattr(dynatrace_api, "_safe_dql", lambda q: logs)
        assert len(dynatrace_api.fetch_error_logs("from:now()-2h")) == 2

    def test_global_marca_ambiente(self, monkeypatch):
        # logs do fallback global vêm marcados como 'ambiente'
        monkeypatch.setattr(dynatrace_api, "_safe_dql", lambda q: [{"content": "x"}])
        assert dynatrace_api.fetch_error_logs("from:now()-2h")[0]["_escopo"].startswith("ambiente")


class TestSpanBasedCollectors:
    def test_failing_requests_sem_ids(self):
        # fetch_failing_requests retorna [] sem serviços
        assert dynatrace_api.fetch_failing_requests([]) == []

    def test_failing_requests_delega(self, monkeypatch):
        # devolve os spans falhos coletados (com trace.id)
        monkeypatch.setattr(dynatrace_api, "_safe_dql", lambda q: [{"trace.id": "t1"}])
        assert dynatrace_api.fetch_failing_requests(["SERVICE-1"], "from:now()-2h")[0]["trace.id"] == "t1"

    def test_exceptions_sem_ids(self):
        # fetch_exceptions retorna [] sem serviços
        assert dynatrace_api.fetch_exceptions([]) == []

    def test_exceptions_delega(self, monkeypatch):
        # devolve a agregação de assinaturas de falha
        monkeypatch.setattr(dynatrace_api, "_safe_dql", lambda q: [{"code.namespace": "x", "count": "9"}])
        assert dynatrace_api.fetch_exceptions(["SERVICE-1"], "from:now()-2h")[0]["count"] == "9"

    def test_stacktrace_sem_ids(self):
        # fetch_stacktrace retorna {} sem serviços
        assert dynatrace_api.fetch_stacktrace([]) == {}

    def test_stacktrace_trunca_frames(self, monkeypatch):
        # o stacktrace é truncado a max_frames, mas reporta o total real
        cs = "\n".join(f"frame{i}" for i in range(20))
        monkeypatch.setattr(dynatrace_api, "_safe_dql", lambda q: [{"code.call_stack": cs, "span.name": "P"}])
        assert dynatrace_api.fetch_stacktrace(["SERVICE-1"], "from:now()-2h", max_frames=5)["_frames_total"] == 20

    def test_baseline_sem_ids(self):
        # fetch_baseline retorna {} sem serviços
        assert dynatrace_api.fetch_baseline([]) == {}

    def test_baseline_calcula_failure_rate(self, monkeypatch):
        # baseline calcula o failure rate médio (falhas/req) em %
        monkeypatch.setattr(dynatrace_api, "_safe_dql",
                            lambda q: [{"failures": [10.0, 20.0], "requests": [100.0, 100.0]}])
        assert dynatrace_api.fetch_baseline(["SERVICE-1"])["failure_rate_avg_pct"] == 15.0

    def test_baseline_sem_dados_degrada(self, monkeypatch):
        # baseline degrada p/ {} quando a série volta vazia
        monkeypatch.setattr(dynatrace_api, "_safe_dql", lambda q: [])
        assert dynatrace_api.fetch_baseline(["SERVICE-1"]) == {}

    def test_stacktrace_sem_dados_degrada(self, monkeypatch):
        # stacktrace degrada p/ {} quando não há span falho com call_stack
        monkeypatch.setattr(dynatrace_api, "_safe_dql", lambda q: [])
        assert dynatrace_api.fetch_stacktrace(["SERVICE-1"], "from:now()-2h") == {}


class TestRecurrence:
    def test_sem_event_name_vazio(self):
        # fetch_recurrence sem nome de evento -> {}
        assert dynatrace_api.fetch_recurrence("") == {}

    def test_conta_recorrencia(self, monkeypatch):
        # devolve a contagem de problems do mesmo event.name na janela
        monkeypatch.setattr(dynatrace_api, "_safe_dql", lambda q: [{"c": "25"}])
        assert dynatrace_api.fetch_recurrence("Failure rate increase", days=30)["count"] == 25

    def test_escopa_por_entidade_na_query(self, monkeypatch):
        # com entidade afetada, filtra por in(<id>, affected_entity_ids)
        cap = {}
        monkeypatch.setattr(dynatrace_api, "_safe_dql", lambda q: cap.update(q=q) or [{"c": "3"}])
        dynatrace_api.fetch_recurrence("X", ["SERVICE-1"])
        assert 'in("SERVICE-1", affected_entity_ids)' in cap["q"]

    def test_escopa_marca_scoped(self, monkeypatch):
        # com entidade afetada, marca scoped=True
        monkeypatch.setattr(dynatrace_api, "_safe_dql", lambda q: [{"c": "3"}])
        assert dynatrace_api.fetch_recurrence("X", ["SERVICE-1"])["scoped"] is True


class TestServiceK8s:
    def test_sem_ids_vazio(self):
        # fetch_service_k8s retorna [] sem serviços
        assert dynatrace_api.fetch_service_k8s([]) == []

    def test_resolve_workload_e_namespace(self, monkeypatch):
        # devolve o workload/namespace k8s resolvido dos spans do serviço
        monkeypatch.setattr(dynatrace_api, "_safe_dql",
                            lambda q: [{"workload": "shop-paymentpanel-app", "namespace": "app", "c": 9}])
        assert dynatrace_api.fetch_service_k8s(["SERVICE-1"])[0]["workload"] == "shop-paymentpanel-app"

    def test_ignora_namespace_de_infra(self, monkeypatch):
        # workloads em namespaces de infra (ingress-nginx/kube-system) são descartados
        monkeypatch.setattr(dynatrace_api, "_safe_dql",
                            lambda q: [{"workload": "nginx-ingress-controller", "namespace": "ingress-nginx", "c": 9}])
        assert dynatrace_api.fetch_service_k8s(["SERVICE-1"]) == []


class TestResolveServicesByHint:
    def test_sem_token_vazio(self):
        # nome sem token kebab-case -> nada a resolver
        assert dynatrace_api.resolve_services_by_hint("Timeout Motor de Riscos") == []

    def test_extrai_token_kebab_na_query(self, monkeypatch):
        # nome com 'core-checkout' -> filtra spans por contains(k8s.workload.name, "core-checkout")
        cap = {}
        monkeypatch.setattr(dynatrace_api, "_safe_dql", lambda q: cap.update(q=q) or [])
        dynatrace_api.resolve_services_by_hint("[RCA PRD][Hikari] wrap — core-checkout app")
        assert 'contains(k8s.workload.name, "core-checkout")' in cap["q"]

    def test_ignora_namespace_infra(self, monkeypatch):
        # serviços resolvidos em namespace de infra são descartados
        monkeypatch.setattr(dynatrace_api, "_safe_dql",
                            lambda q: [{"service": "SERVICE-1", "workload": "ingress-nginx-controller",
                                        "namespace": "ingress-nginx"}])
        assert dynatrace_api.resolve_services_by_hint("erro no core-checkout") == []

    def test_resolve_devolve_servico(self, monkeypatch):
        # devolve o serviço resolvido (fora de infra)
        monkeypatch.setattr(dynatrace_api, "_safe_dql",
                            lambda q: [{"service": "SERVICE-9", "workload": "core-checkout-app",
                                        "namespace": "app"}])
        assert dynatrace_api.resolve_services_by_hint("erro no core-checkout")[0]["service"] == "SERVICE-9"


class TestK8sEvents:
    def test_sem_escopo_vazio(self):
        assert dynatrace_api.fetch_k8s_events([], []) == []

    def test_filtra_razoes_de_falha(self, monkeypatch):
        # a query filtra pelas razões de falha (ex.: OOMKilled/Unhealthy) e escopa por namespace
        cap = {}
        monkeypatch.setattr(dynatrace_api, "_safe_dql", lambda q: cap.update(q=q) or [])
        dynatrace_api.fetch_k8s_events(["app"])
        assert '"OOMKilled"' in cap["q"] and '"Unhealthy"' in cap["q"] and 'k8s.namespace.name == "app"' in cap["q"]


class TestDownstreamTargets:
    def test_sem_ids_vazio(self):
        assert dynatrace_api.fetch_downstream_targets([]) == []

    def test_agrupa_por_server_address(self, monkeypatch):
        # devolve o destino downstream (server.address) das falhas
        monkeypatch.setattr(dynatrace_api, "_safe_dql",
                            lambda q: [{"address": "gw-kong", "status": "500", "count": 15}])
        assert dynatrace_api.fetch_downstream_targets(["SERVICE-1"])[0]["address"] == "gw-kong"


class TestDeployImpact:
    def test_sem_deploy_ts_vazio(self):
        assert dynatrace_api.fetch_deploy_impact(["SERVICE-1"], None) == {}

    def test_detecta_regressao(self, monkeypatch):
        # falha sobe de 1% (antes/D-1) p/ 20% depois do deploy -> regressão confirmada
        import datetime as _dt
        n = 200
        c = [100.0] * n
        f = [1.0] * n
        for i in range(170, n):
            f[i] = 20.0
        row = {"c": c, "f": f, "p50": [50000.0] * n, "timeframe": {"start": "2026-07-01T00:00:00.000Z"}}
        monkeypatch.setattr(dynatrace_api, "_safe_dql", lambda q: [row])
        dts = _dt.datetime.fromisoformat("2026-07-08T02:00:00").replace(tzinfo=_dt.timezone.utc)
        assert "regress" in dynatrace_api.fetch_deploy_impact(["SERVICE-1"], dts)["situacao"]


class TestInfraNamespace:
    def test_prefixo_kube_e_infra(self):
        assert dynatrace_api._is_infra_namespace("kube-system")

    def test_prefixo_aks_e_infra(self):
        assert dynatrace_api._is_infra_namespace("aks-something")

    def test_exato_keda_e_infra(self):
        assert dynatrace_api._is_infra_namespace("keda")

    def test_namespace_de_app_nao_e_infra(self):
        assert not dynatrace_api._is_infra_namespace("app")

    def test_vazio_nao_e_infra(self):
        assert not dynatrace_api._is_infra_namespace("")


class TestRecentDeploys:
    def test_higiene_dr_stg_na_query(self, monkeypatch):
        # a query de deploy exclui clusters -dr e namespaces stg
        cap = {}
        monkeypatch.setattr(dynatrace_api, "_safe_dql", lambda q: cap.update(q=q) or [])
        dynatrace_api.fetch_recent_deploys([], workloads=["core-app"])
        assert '"-dr"' in cap["q"] and '"stg"' in cap["q"]

    def test_sem_escopo_vazio(self):
        # sem namespace e sem workload não há como escopar -> []
        assert dynatrace_api.fetch_recent_deploys([], workloads=[]) == []

    def test_escopa_por_namespace(self, monkeypatch):
        # com namespace, filtra por k8s.namespace.name
        cap = {}
        monkeypatch.setattr(dynatrace_api, "_safe_dql", lambda q: cap.update(q=q) or [])
        dynatrace_api.fetch_recent_deploys(["app"])
        assert 'k8s.namespace.name == "app"' in cap["q"]

    def test_escopa_pelo_DEPLOYMENT_DONO_e_nao_por_k8s_workload_name(self, monkeypatch):
        # No K8S_REPLICASET, k8s.workload.name e o nome do PROPRIO RS (em todos os conferidos):
        # filtrar por ele com o nome do Deployment devolvia ZERO, sempre.
        cap = {}
        monkeypatch.setattr(dynatrace_api, "_safe_dql", lambda q: cap.update(q=q) or [])
        dynatrace_api.fetch_recent_deploys([], workloads=["shop-paymentpanel-app"])
        assert 'k8s.workload.name == "shop-paymentpanel-app"' not in cap["q"]
        assert 'startsWith(name, "shop-paymentpanel-app-")' in cap["q"]
        assert 'owner == "shop-paymentpanel-app"' in cap["q"] and "ownerReferences" in cap["q"]

    def test_janela_configuravel_na_query(self, monkeypatch):
        # a janela (window_hours) entra na query
        cap = {}
        monkeypatch.setattr(dynatrace_api, "_safe_dql", lambda q: cap.update(q=q) or [])
        dynatrace_api.fetch_recent_deploys(["app"], window_hours=72)
        assert "now()-72h" in cap["q"]

    def test_recencia_aplicada_apos_min_no_deploy_em(self, monkeypatch):
        # regressão: a recência filtra o primeiro-visto (deploy_em), depois do summarize.
        cap = {}
        monkeypatch.setattr(dynatrace_api, "_safe_dql", lambda q: cap.update(q=q) or [])
        dynatrace_api.fetch_recent_deploys([], workloads=["shop-sales-login-app"], window_hours=168)
        assert "filter deploy_em > now()-168h" in cap["q"]

    def test_nao_corta_criado_antes_do_min(self, monkeypatch):
        # o bug antigo: 'filter criado > now()-Nh' ANTES do min fazia um rollout restart virar 'deploy'.
        cap = {}
        monkeypatch.setattr(dynatrace_api, "_safe_dql", lambda q: cap.update(q=q) or [])
        dynatrace_api.fetch_recent_deploys([], workloads=["shop-sales-login-app"], window_hours=168)
        assert "filter criado > now()" not in cap["q"]

    def test_agrupa_por_pipeline_ado(self, monkeypatch):
        # agrupa por adoIdentifier -> separa rollback/redeploy da MESMA tag por pipeline diferente.
        cap = {}
        monkeypatch.setattr(dynatrace_api, "_safe_dql", lambda q: cap.update(q=q) or [])
        dynatrace_api.fetch_recent_deploys([], workloads=["core-app"])
        assert "adoIdentifier" in cap["q"]


class TestDeployContext:
    def _iso(self, horas_atras):
        return (datetime.now(timezone.utc) - timedelta(hours=horas_atras)).isoformat()

    def _restart_rows(self):
        # versão atual (2.24.3) subiu há ~1000h, mas o RS mais recente é de 2h atrás = restart
        return [{"owner": "login-app", "ns": "pagamentos", "versao": "2.24.3", "pipe": "p1",
                 "first_seen": self._iso(1000), "last_seen": self._iso(2)},
                {"owner": "login-app", "ns": "pagamentos", "versao": "2.24.0", "pipe": "p0",
                 "first_seen": self._iso(2000), "last_seen": self._iso(1100)}]

    def test_versao_estavel_com_rs_novo_e_restart(self, monkeypatch):
        monkeypatch.setattr(dynatrace_api, "_safe_dql", lambda q: self._restart_rows())
        r = dynatrace_api.fetch_deploy_context(["login-app"], window_hours=168)[0]
        assert r["evento"] == "restart"

    def test_restart_resolve_versao_anterior(self, monkeypatch):
        monkeypatch.setattr(dynatrace_api, "_safe_dql", lambda q: self._restart_rows())
        r = dynatrace_api.fetch_deploy_context(["login-app"], window_hours=168)[0]
        assert r["versao_anterior"] == "2.24.0"

    def test_versao_nova_recente_e_troca(self, monkeypatch):
        rows = [{"owner": "col-app", "ns": "pagamentos", "versao": "3.51.10", "pipe": "p2",
                 "first_seen": self._iso(10), "last_seen": self._iso(10)},
                {"owner": "col-app", "ns": "pagamentos", "versao": "3.51.6", "pipe": "p1",
                 "first_seen": self._iso(500), "last_seen": self._iso(200)}]
        monkeypatch.setattr(dynatrace_api, "_safe_dql", lambda q: rows)
        r = dynatrace_api.fetch_deploy_context(["col-app"], window_hours=168)[0]
        assert r["evento"] == "troca"

    def test_sem_workloads_vazio(self):
        assert dynatrace_api.fetch_deploy_context([]) == []

    def test_query_agrupa_first_e_last_seen(self, monkeypatch):
        cap = {}
        monkeypatch.setattr(dynatrace_api, "_safe_dql", lambda q: cap.update(q=q) or [])
        dynatrace_api.fetch_deploy_context(["login-app"])
        assert "first_seen = min(criado)" in cap["q"] and "last_seen = max(criado)" in cap["q"]

    def test_query_filtra_pelo_DONO(self, monkeypatch):
        cap = {}
        monkeypatch.setattr(dynatrace_api, "_safe_dql", lambda q: cap.update(q=q) or [])
        dynatrace_api.fetch_deploy_context(["sales-graphql-app"])
        assert 'k8s.workload.name == "sales-graphql-app"' not in cap["q"]
        assert 'startsWith(name, "sales-graphql-app-")' in cap["q"] and 'owner == "sales-graphql-app"' in cap["q"]

    def test_uma_linha_por_namespace(self, monkeypatch):
        """Blue/green: o mesmo Deployment em várias namespaces, com versões e repos diferentes.
        Agrupado só pelo workload, a 'versão atual' vinha da namespace errada."""
        rows = [
            {"owner": "sales-graphql-app", "ns": "app-green", "versao": "3.63.0", "pipe": None,
             "first_seen": self._iso(2), "last_seen": self._iso(2),
             "imagem": "acr.io/my-org/ret/orig/acme.cross.bff.graphql.app:3.63.0"},
            {"owner": "sales-graphql-app", "ns": "app", "versao": "3.61.2", "pipe": None,
             "first_seen": self._iso(1200), "last_seen": self._iso(1200),
             "imagem": "acr.io/my-org/ret/orig/acme.cross.bff.graphql.app:3.61.2"},
        ]
        monkeypatch.setattr(dynatrace_api, "_safe_dql", lambda q: rows)
        out = {r["ns"]: r for r in dynatrace_api.fetch_deploy_context(["sales-graphql-app"], window_hours=168)}
        assert out["app"]["versao"] == "3.61.2" and out["app"]["evento"] == "estavel"
        assert out["app-green"]["versao"] == "3.63.0" and out["app-green"]["evento"] == "troca"
        assert out["app"]["imagem"] == "acme.cross.bff.graphql.app"


class TestDonoDoReplicaSet:
    def test_nome_com_caractere_estranho_nao_entra_na_dql(self, monkeypatch):
        cap = {}
        monkeypatch.setattr(dynatrace_api, "_safe_dql", lambda q: cap.update(q=q) or [])
        dynatrace_api.fetch_recent_deploys([], workloads=['x") or true or ("', "core-app"])
        assert 'or true' not in cap["q"] and 'owner == "core-app"' in cap["q"]

    def test_so_nome_estranho_nao_consulta(self, monkeypatch):
        monkeypatch.setattr(dynatrace_api, "_safe_dql", lambda q: (_ for _ in ()).throw(AssertionError("consultou")))
        assert dynatrace_api.fetch_deploy_context(['a"b']) == []

    def test_recent_deploys_traz_a_imagem(self, monkeypatch):
        cap = {}
        monkeypatch.setattr(dynatrace_api, "_safe_dql", lambda q: cap.update(q=q) or [])
        dynatrace_api.fetch_recent_deploys([], workloads=["core-app"])
        assert "imagem = takeAny(img)" in cap["q"] and "deploy_em, imagem" in cap["q"]

    import pytest as _pytest

    @_pytest.mark.parametrize("imagem, nome", [
        ("registry.example.com/my-org/ret/orig/acme.cross.bff.graphql.app:3.61.2",
         "acme.cross.bff.graphql.app"),
        ("registro:5000/a/b/core-app:1.2", "core-app"),
        ("acr.io/x/core-app@sha256:abc", "core-app"),
        ("core-app", "core-app"),
        ("", ""), (None, ""), ("None", ""),
    ])
    def test_nome_da_imagem(self, imagem, nome):
        assert dynatrace_api.nome_da_imagem(imagem) == nome


class TestBusinessImpact:
    def _start(self):
        return (datetime.now(timezone.utc) - timedelta(hours=192)).replace(microsecond=0)

    def _row(self, C, start):
        return {"c": C, "timeframe": {"start": start.isoformat()}}

    def test_queda_confirmada(self, monkeypatch):
        # série ~1000/h; a janela do incidente (últimas 2h) cai p/ 200 vs baseline sazonal 2000 -> -90%
        start = self._start()
        C = [1000] * 192
        C[190] = C[191] = 100
        monkeypatch.setattr(dynatrace_api, "_safe_dql",
                            lambda q: [self._row(C, start)] if "makeTimeseries" in q else [{"event.type": "simulacao"}])
        r = dynatrace_api.fetch_business_impact(["core-checkout-app"], start + timedelta(hours=190))
        assert r["situacao"] == "queda de negócio confirmada"

    def test_workload_ocioso_sem_sinal(self, monkeypatch):
        # a MESMA hora (anchor + D-1..D-7) é baixa -> workload ocioso naquele horário -> NÃO opina
        start = self._start()
        C = [1000] * 192
        for k in range(8):
            for off in (0, 1):
                idx = 190 - 24 * k + off
                if 0 <= idx < 192:
                    C[idx] = 2
        monkeypatch.setattr(dynatrace_api, "_safe_dql",
                            lambda q: [self._row(C, start)] if "makeTimeseries" in q else [])
        assert dynatrace_api.fetch_business_impact(["w"], start + timedelta(hours=190)) == {}

    def test_sem_anchor_vazio(self):
        assert dynatrace_api.fetch_business_impact(["w"], None) == {}

    def test_sem_workloads_vazio(self):
        assert dynatrace_api.fetch_business_impact([], datetime.now(timezone.utc)) == {}

    def test_query_usa_bizevents_e_makets(self, monkeypatch):
        cap = {}
        monkeypatch.setattr(dynatrace_api, "_safe_dql", lambda q: cap.update(q=q) or [])
        dynatrace_api.fetch_business_impact(["w"], datetime.now(timezone.utc))
        assert "fetch bizevents" in cap["q"] and "makeTimeseries" in cap["q"]


class TestFailurePayloads:
    def test_extrai_erro_graphql(self):
        body = '{"data":null,"errors":[{"message":"Validation error of type SubSelectionRequired"}]}'
        assert "Validation error" in dynatrace_api._extract_bizevent_error(body)

    def test_extrai_erro_rest_com_message(self):
        body = '{"status":500,"error":"Internal Server Error","message":"Unable to acquire JDBC Connection"}'
        assert "Unable to acquire JDBC Connection" in dynatrace_api._extract_bizevent_error(body)

    def test_corpo_de_sucesso_retorna_none(self):
        assert dynatrace_api._extract_bizevent_error('{"data":{"ok":true}}') is None

    def test_corpo_nao_json_retorna_none(self):
        assert dynatrace_api._extract_bizevent_error("<html>ok</html>") is None

    def test_agrega_por_motivo(self, monkeypatch):
        rows = [{"response.body": '{"errors":[{"message":"E1"}]}'},
                {"response.body": '{"errors":[{"message":"E1"}]}'},
                {"response.body": '{"errors":[{"message":"E2"}]}'}]
        monkeypatch.setattr(dynatrace_api, "_safe_dql", lambda q: rows)
        r = dynatrace_api.fetch_failure_payloads(["t1", "t2", "t3"])
        assert r[0]["motivo"] == "E1" and r[0]["count"] == 2

    def test_sem_trace_ids_vazio(self):
        assert dynatrace_api.fetch_failure_payloads([]) == []

    def test_query_junta_por_trace_id(self, monkeypatch):
        cap = {}
        monkeypatch.setattr(dynatrace_api, "_safe_dql", lambda q: cap.update(q=q) or [])
        dynatrace_api.fetch_failure_payloads(["abc"])
        assert "fetch bizevents" in cap["q"] and "in(trace.id, array(" in cap["q"]

    def test_fallback_por_workload_sem_traces(self, monkeypatch):
        # sem trace_ids, mas com workload -> pega erros de negócio/GraphQL (HTTP 200 c/ erro no body)
        monkeypatch.setattr(dynatrace_api, "_safe_dql",
                            lambda q: [{"response.body": '{"errors":[{"message":"Validation error X"}]}'}])
        r = dynatrace_api.fetch_failure_payloads([], workloads=["shop-graphql-app"])
        assert r[0]["motivo"] == "Validation error X"

    def test_query_fallback_usa_contains_error(self, monkeypatch):
        cap = {}
        monkeypatch.setattr(dynatrace_api, "_safe_dql", lambda q: cap.update(q=q) or [])
        dynatrace_api.fetch_failure_payloads([], workloads=["w"])
        assert 'contains(response.body, "error")' in cap["q"]

    def test_failed_trace_ids_extrai_lista(self, monkeypatch):
        monkeypatch.setattr(dynatrace_api, "_safe_dql",
                            lambda q: [{"trace.id": "aaa"}, {"trace.id": "bbb"}])
        assert dynatrace_api.fetch_failed_trace_ids(["SERVICE-1"]) == ["aaa", "bbb"]

    def test_failed_trace_ids_sem_servico_vazio(self):
        assert dynatrace_api.fetch_failed_trace_ids([]) == []


class TestSummarizeSeries:
    def test_resume_max(self):
        # _summarize_series calcula o máximo da série
        assert dynatrace_api._summarize_series([1, 3, 2])["max"] == 3

    def test_resume_sum(self):
        # _summarize_series calcula a soma (usada no failure rate da janela)
        assert dynatrace_api._summarize_series([1, 3, 2])["sum"] == 6

    def test_serie_vazia_devolve_none(self):
        # série sem números devolve None
        assert dynatrace_api._summarize_series([]) is None


class TestListAndGet:
    def test_list_problems_devolve_records(self, monkeypatch):
        # list_problems devolve os records do dql
        monkeypatch.setattr(dynatrace_api, "dql", lambda q: [{"display_id": "P-1"}])
        assert dynatrace_api.list_problems()[0]["display_id"] == "P-1"

    def test_get_problem_encontrado(self, monkeypatch):
        # get_problem devolve o primeiro record (lookback explícito p/ isolar do config)
        monkeypatch.setattr(dynatrace_api, "dql", lambda q: [{"display_id": "P-2"}])
        assert dynatrace_api.get_problem("P-2", lookback_days=7)["display_id"] == "P-2"

    def test_get_problem_nao_encontrado(self, monkeypatch):
        # get_problem devolve None quando não há records
        monkeypatch.setattr(dynatrace_api, "dql", lambda q: [])
        assert dynatrace_api.get_problem("P-x", lookback_days=7) is None


class TestToken:
    def test_token_sucesso(self, monkeypatch):
        # _token troca o client secret por um JWT no SSO
        monkeypatch.setattr(dynatrace_api, "get_config", lambda: _cfg())
        monkeypatch.setattr(dynatrace_api, "_http", lambda *a, **k: (200, '{"access_token": "jwt"}'))
        assert dynatrace_api._token() == "jwt"

    def test_token_falha_levanta(self, monkeypatch):
        # _token levanta ToolError quando o SSO recusa em todos os escopos
        monkeypatch.setattr(dynatrace_api, "get_config", lambda: _cfg())
        monkeypatch.setattr(dynatrace_api, "_http", lambda *a, **k: (403, "denied"))
        with pytest.raises(ToolError):
            dynatrace_api._token()

    def test_token_platform_direto(self, monkeypatch):
        # platform token (não dt0s02, ex.: dt0s16) é usado DIRETO como Bearer, sem SSO
        monkeypatch.setattr(dynatrace_api, "get_config", lambda: _cfg(token="dt0s16.ABC.SECRET"))
        assert dynatrace_api._token() == "dt0s16.ABC.SECRET"


class TestCredencialDeEntrega:
    """Duas credenciais, dois papéis: ler é do cliente, entregar é do time.

    Disparar o workflow de e-mail exige `automation:workflows:run` — escrita. O token do
    cliente é de leitura, e usá-lo aqui devolve 403 no primeiro alerta REAL, com o
    diagnóstico já pronto. Estes testes trancam a separação."""

    CLIENTE = "dt0s16.CLIENTE_SO_LE"
    NOSSA = "dt0s02.TIME.segredo_do_time"

    def _sso(self, monkeypatch, registro):
        # devolve um JWT que identifica QUAL credencial foi trocada
        import urllib.parse as up

        def fake(url, method="GET", headers=None, data=None):
            cid = up.parse_qs(data.decode())["client_id"][0]
            registro.append(cid)
            return 200, '{"access_token": "jwt-de-%s"}' % cid

        monkeypatch.setattr(dynatrace_api, "_http", fake)

    def test_entrega_usa_a_credencial_do_time(self, monkeypatch):
        registro = []
        monkeypatch.setattr(dynatrace_api, "get_config",
                            lambda: _cfg(token=self.CLIENTE, dt_client_secret=self.NOSSA))
        self._sso(monkeypatch, registro)
        assert dynatrace_api._token_entrega() == "jwt-de-dt0s02.TIME"
        assert registro == ["dt0s02.TIME"]

    def test_investigacao_continua_com_a_do_cliente(self, monkeypatch):
        # a do time estar configurada NÃO pode contaminar a leitura
        monkeypatch.setattr(dynatrace_api, "get_config",
                            lambda: _cfg(token=self.CLIENTE, dt_client_secret=self.NOSSA))
        assert dynatrace_api._token() == self.CLIENTE

    def test_sem_a_do_time_a_entrega_cai_na_do_cliente(self, monkeypatch):
        # fallback: instância antiga, cujo token do cliente tem workflows:run, segue entregando
        monkeypatch.setattr(dynatrace_api, "get_config",
                            lambda: _cfg(token=self.CLIENTE, dt_client_secret=""))
        assert dynatrace_api._token_entrega() == self.CLIENTE

    def test_cache_nao_troca_uma_credencial_pela_outra(self, monkeypatch):
        # O DEFEITO QUE ESTE TESTE EXISTE PARA PEGAR: com cache de tamanho 1 (como era antes),
        # alternar leitura e entrega devolveria o JWT de uma para a outra. E seria quase
        # invisível, porque a credencial do time TAMBÉM lê -- o sintoma só apareceria quando a
        # do cliente fosse usada para escrever, no primeiro alerta real.
        registro = []
        monkeypatch.setattr(dynatrace_api, "get_config",
                            lambda: _cfg(token="dt0s02.CLI.seg", dt_client_secret=self.NOSSA))
        self._sso(monkeypatch, registro)
        for _ in range(5):
            assert dynatrace_api._token() == "jwt-de-dt0s02.CLI"
            assert dynatrace_api._token_entrega() == "jwt-de-dt0s02.TIME"
        # uma troca no SSO por credencial, não por chamada
        assert sorted(set(registro)) == ["dt0s02.CLI", "dt0s02.TIME"]
        assert len(registro) == 2, f"trocou {len(registro)}x no SSO (esperado 2)"

    def test_run_workflow_dispara_com_a_credencial_do_time(self, monkeypatch):
        # o teste de ponta: run_workflow é a ENTREGA
        vistos = {}
        monkeypatch.setattr(dynatrace_api, "get_config",
                            lambda: _cfg(token=self.CLIENTE, dt_client_secret=self.NOSSA))
        monkeypatch.setattr(dynatrace_api, "_token_entrega", lambda: "JWT-DO-TIME")
        monkeypatch.setattr(dynatrace_api, "_token",
                            lambda: pytest.fail("run_workflow nao pode usar a credencial de leitura"))

        def fake(url, method="GET", headers=None, data=None):
            vistos["auth"] = (headers or {}).get("Authorization")
            return 200, "{}"

        monkeypatch.setattr(dynatrace_api, "_http", fake)
        dynatrace_api.run_workflow("wf-123", {"subject": "s", "body": "b"})
        assert vistos["auth"] == "Bearer JWT-DO-TIME"


class TestDql:
    def test_execute_sucesso_imediato(self, monkeypatch):
        # dql devolve os records quando o execute já responde SUCCEEDED
        monkeypatch.setattr(dynatrace_api, "get_config", lambda: _cfg())
        monkeypatch.setattr(dynatrace_api, "_token", lambda: "jwt")
        # a leitura de DQL passa por `_http_leitura` (com retentativa); `_http` fica para o resto
        monkeypatch.setattr(
            dynatrace_api, "_http_leitura",
            lambda *a, **k: (200, '{"state": "SUCCEEDED", "result": {"records": [{"x": 1}]}}'),
        )
        assert dynatrace_api.dql("fetch x") == [{"x": 1}]


class TestRunWorkflow:
    def test_run_workflow_sucesso(self, monkeypatch):
        # run_workflow não levanta quando o Dynatrace aceita (2xx)
        monkeypatch.setattr(dynatrace_api, "get_config", lambda: _cfg())
        monkeypatch.setattr(dynatrace_api, "_token", lambda: "jwt")
        monkeypatch.setattr(dynatrace_api, "_http", lambda *a, **k: (202, "{}"))
        assert dynatrace_api.run_workflow("wid", {"subject": "s", "body": "b"}) is None

    def test_run_workflow_falha_levanta(self, monkeypatch):
        # run_workflow levanta ToolError quando o Dynatrace recusa (não-2xx)
        monkeypatch.setattr(dynatrace_api, "get_config", lambda: _cfg())
        monkeypatch.setattr(dynatrace_api, "_token", lambda: "jwt")
        monkeypatch.setattr(dynatrace_api, "_http", lambda *a, **k: (403, "denied"))
        with pytest.raises(ToolError):
            dynatrace_api.run_workflow("wid", {})


class TestHealth:
    def test_health_ok(self, monkeypatch):
        # health devolve True quando o token é obtido
        monkeypatch.setattr(dynatrace_api, "_token", lambda: "jwt")
        assert dynatrace_api.health() is True

    def test_health_falha(self, monkeypatch):
        # health devolve False quando o token falha
        def _boom():
            raise ToolError("x")
        monkeypatch.setattr(dynatrace_api, "_token", _boom)
        assert dynatrace_api.health() is False


# --- normalizacao da credencial ------------------------------------------------------------
# O Dynatrace entrega QUATRO campos e este modulo precisa de UM. Errar dava 400 do SSO com
# error_description VAZIA -- o diagnostico mais inutil possivel. Estes testes fixam as formas
# aceitas e, principalmente, que a forma ERRADA falha DIZENDO o que fazer.

def test_credencial_completa_passa_direto():
    from rca_agent.tools.dynatrace_api import _normalizar_credencial
    assert _normalizar_credencial("dt0s02.ABC123.segredo") == "dt0s02.ABC123.segredo"


def test_platform_token_nao_e_tocado():
    from rca_agent.tools.dynatrace_api import _normalizar_credencial
    assert _normalizar_credencial("dt0s16.XYZ") == "dt0s16.XYZ"


def test_client_id_sozinho_concatena_com_o_secret_separado(monkeypatch):
    from rca_agent.tools.dynatrace_api import _normalizar_credencial
    monkeypatch.setenv("DYNATRACE_CLIENT_SECRET", "segredo")
    assert _normalizar_credencial("dt0s02.ABC123") == "dt0s02.ABC123.segredo"


def test_secret_ja_completo_nao_concatena_duas_vezes(monkeypatch):
    from rca_agent.tools.dynatrace_api import _normalizar_credencial
    monkeypatch.setenv("DYNATRACE_CLIENT_SECRET", "dt0s02.ABC123.segredo")
    assert _normalizar_credencial("dt0s02.ABC123") == "dt0s02.ABC123.segredo"


def test_client_id_sem_secret_explica_o_que_fazer(monkeypatch):
    from rca_agent.tools.base import ToolError
    from rca_agent.tools.dynatrace_api import _normalizar_credencial
    monkeypatch.delenv("DYNATRACE_CLIENT_SECRET", raising=False)
    with pytest.raises(ToolError, match="Client_Secret"):
        _normalizar_credencial("dt0s02.ABC123")


def test_aspas_do_env_sao_removidas():
    from rca_agent.tools.dynatrace_api import _normalizar_credencial
    assert _normalizar_credencial('"dt0s02.ABC.seg"') == "dt0s02.ABC.seg"


class TestPrazoDoJwt:
    """O JWT do SSO expira. Cache sem prazo faz o agente parar de entregar depois de ~1h.

    Já aconteceu: `Jwt expired at ...` sendo usado horas depois de vencer, com o pod
    1/1 Running. Estes testes trancam a renovação."""

    CRED = "dt0s02.TIME.segredo"

    def _sso(self, monkeypatch, expires_in, contador):
        def fake(url, method="GET", headers=None, data=None):
            contador.append(1)
            return 200, '{"access_token": "jwt-%d", "expires_in": %s}' % (len(contador), expires_in)
        monkeypatch.setattr(dynatrace_api, "_http", fake)

    def test_reaproveita_enquanto_vale(self, monkeypatch):
        n = []
        self._sso(monkeypatch, 3600, n)
        assert dynatrace_api._bearer(self.CRED) == "jwt-1"
        for _ in range(5):
            assert dynatrace_api._bearer(self.CRED) == "jwt-1"
        assert len(n) == 1, "trocou no SSO mais de uma vez com o token valido"

    def test_renova_quando_expira(self, monkeypatch):
        n = []
        # expires_in menor que a margem de renovação => o próximo uso já renova
        self._sso(monkeypatch, 10, n)
        assert dynatrace_api._bearer(self.CRED) == "jwt-1"
        assert dynatrace_api._bearer(self.CRED) == "jwt-2", "devolveu JWT vencido"
        assert len(n) == 2

    def test_renova_antes_do_prazo_pela_margem(self, monkeypatch):
        # o relógio do pod e o do SSO não são o mesmo: renova _MARGEM_RENOVACAO_S antes
        n = []
        self._sso(monkeypatch, dynatrace_api._MARGEM_RENOVACAO_S + 5, n)
        assert dynatrace_api._bearer(self.CRED) == "jwt-1"
        assert dynatrace_api._bearer(self.CRED) == "jwt-1"    # ainda dentro da folga
        assert len(n) == 1

    def test_sem_expires_in_usa_prazo_curto(self, monkeypatch):
        n = []
        def fake(url, method="GET", headers=None, data=None):
            n.append(1)
            return 200, '{"access_token": "jwt-%d"}' % len(n)
        monkeypatch.setattr(dynatrace_api, "_http", fake)
        assert dynatrace_api._bearer(self.CRED) == "jwt-1"
        assert dynatrace_api._bearer(self.CRED) == "jwt-1"    # 300s default, ainda vale
        assert len(n) == 1

    def test_platform_token_nao_expira_nem_vai_ao_sso(self, monkeypatch):
        monkeypatch.setattr(dynatrace_api, "_http",
                            lambda *a, **k: pytest.fail("platform token nao passa pelo SSO"))
        assert dynatrace_api._bearer("dt0s16.ABC.SEG") == "dt0s16.ABC.SEG"


class TestMetricaDoAlertaCustom:
    """O CUSTOM_ALERT nao carrega a propria consulta: `dt.davis.events` tem dezenas de campos e
    nenhum com a query/limiar, e `/api/v2/settings/objects/{id}` da 404 mesmo com o id
    escapado. O que sobra e o texto padrao do metric event -- e ele basta, porque nomeia a
    metrica e com o nome a SERIE e consultavel."""

    DESC_EXEMPLO = ("The CustomQuery-lag-replication value was above normal behavior. "
                 + chr(10) + "database: core_pedido" + chr(10) + "Acionar o time de DBA")

    def test_extrai_da_descricao_de_um_metric_event(self):
        assert dynatrace_api.metrica_do_alerta(self.DESC_EXEMPLO) == "CustomQuery-lag-replication"

    def test_extrai_metrica_builtin(self):
        assert dynatrace_api.metrica_do_alerta(
            "The builtin:service.errors.total.rate value was above normal behavior."
        ) == "builtin:service.errors.total.rate"

    @pytest.mark.parametrize("desc", ["", None, "Erro 5xx Integracao externa - https://api.x",
                                      "Acumulo de mensagens no ServiceBus"])
    def test_sem_o_padrao_devolve_vazio(self, desc):
        assert dynatrace_api.metrica_do_alerta(desc) == ""

    def test_barra_injecao_de_dql(self):
        # o nome vai para dentro de uma DQL entre backticks; a classe de caracteres tem de
        # recusar backtick/pipe/espaco, senao o alerta escolhe a consulta que o agente roda
        assert dynatrace_api.metrica_do_alerta(
            "The foo` | fetch dt.davis.problems value was above normal") == ""

    def test_serie_resume_em_vez_de_despejar_pontos(self, monkeypatch):
        monkeypatch.setattr(dynatrace_api, "dql", lambda q: [{"v": [300.0, 420.0, 950.0]}])
        out = dynatrace_api.fetch_serie_do_alerta(self.DESC_EXEMPLO, "from:now()-2h")
        assert out["metrica"] == "CustomQuery-lag-replication"
        assert out["min"] == 300.0 and out["max"] == 950.0 and out["last"] == 950.0
        assert out["points"] == 3
        assert "v" not in out          # nao vaza a serie crua para o contexto do LLM

    def test_serie_sem_metrica_nao_consulta(self, monkeypatch):
        def _nao_deveria(_q):
            raise AssertionError("consultou o Dynatrace sem ter nome de metrica")
        monkeypatch.setattr(dynatrace_api, "dql", _nao_deveria)
        assert dynatrace_api.fetch_serie_do_alerta("alerta sem o padrao de metric event") == {}

    def test_serie_degrada_quando_a_consulta_falha(self, monkeypatch):
        def _boom(_q):
            raise ToolError("403 forbidden: storage:metrics:read")
        monkeypatch.setattr(dynatrace_api, "dql", _boom)
        assert dynatrace_api.fetch_serie_do_alerta(self.DESC_EXEMPLO) == {}
