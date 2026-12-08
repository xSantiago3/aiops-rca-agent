# test_alerts_extra.py
import types

from rca_agent import alerts


class TestToProblem:
    def test_mapeia_display_id(self):
        # to_problem usa display_id como problem_id
        rec = {"display_id": "P-1", "event.name": "n", "event.category": "ERROR", "event.status": "OPEN"}
        assert alerts.to_problem(rec).problem_id == "P-1"

    def test_titulo_vem_do_event_name(self):
        # o título vem de event.name
        assert alerts.to_problem({"display_id": "P-1", "event.name": "Backoff"}).title == "Backoff"

    def test_usa_nome_da_entidade(self):
        # a entidade afetada usa o NOME real (affected_entity_names), não o id
        p = alerts.to_problem({"display_id": "P-1", "affected_entity_ids": ["SERVICE-1"],
                               "affected_entity_names": ["example.com"]})
        assert p.affected_entities[0].name == "example.com"

    def test_horario_convertido_para_brt(self):
        # event.start em UTC (22:31) é exibido no fuso -3 (BRT) = 19:31
        p = alerts.to_problem({"display_id": "P-1", "event.start": "2026-07-08T22:31:00.000Z"})
        assert p.start_time.hour == 19


class TestAffectedIds:
    def test_extrai_ids(self):
        # _affected_ids lê affected_entity_ids
        assert alerts._affected_ids({"affected_entity_ids": ["E-1", "E-2"]}) == ["E-1", "E-2"]

    def test_sem_ids(self):
        # sem entidades, devolve lista vazia
        assert alerts._affected_ids({}) == []


class TestEnrich:
    @staticmethod
    def _patch_depth(monkeypatch, **over):
        # depth com todas as coletas DESLIGADAS por padrão (evita rede); ligue o que o teste precisa
        depth = types.SimpleNamespace(
            fetch_logs=False, fetch_traces=False, fetch_infra=False, fetch_changes=False,
            fetch_traces_detail=False, fetch_exceptions=False, fetch_baseline=False,
            baseline_days=7, max_traces=8,
            max_spans=10, window_padding_min=15, window_max_hours=3,
        )
        for k, v in over.items():
            setattr(depth, k, v)
        monkeypatch.setattr(
            alerts, "get_config",
            lambda: types.SimpleNamespace(alerts=types.SimpleNamespace(depth=depth)),
        )

    def test_sempre_inclui_problem(self, monkeypatch):
        # _enrich sempre inclui o problem no contexto (mesmo sem coletas)
        self._patch_depth(monkeypatch)
        rec = {"display_id": "P-1"}
        assert alerts._enrich(rec)["problem"] == rec

    def test_anexa_error_logs(self, monkeypatch):
        # com depth.fetch_logs, anexa os logs de ERRO coletados (chave 'error_logs')
        self._patch_depth(monkeypatch, fetch_logs=True)
        monkeypatch.setattr(alerts.dynatrace_api, "fetch_error_logs", lambda tf, limit, **kw: [{"l": 1}])
        monkeypatch.setattr(alerts.dynatrace_api, "fetch_events", lambda ids, tf, limit: [])
        assert alerts._enrich({"affected_entity_ids": ["E-1"]})["error_logs"] == [{"l": 1}]

    def test_service_health_para_servico(self, monkeypatch):
        # entidade SERVICE-* + fetch_infra anexa a saúde do serviço
        self._patch_depth(monkeypatch, fetch_infra=True)
        chamadas = []

        def _sh(ids, tf, **kw):
            chamadas.append(kw)
            return {"failures": {"max": 9}}

        monkeypatch.setattr(alerts.dynatrace_api, "fetch_service_health", _sh)
        assert alerts._enrich({"affected_entity_ids": ["SERVICE-1"]})["service_health"] == {"failures": {"max": 9}}
        # a regua le este coletor: falha dele tem de chegar como falha, nao como "vazio"
        assert chamadas == [{"estrito": True}]


class TestWindow:
    @staticmethod
    def _patch(monkeypatch):
        depth = types.SimpleNamespace(window_padding_min=15, window_max_hours=3)
        monkeypatch.setattr(
            alerts, "get_config",
            lambda: types.SimpleNamespace(alerts=types.SimpleNamespace(depth=depth)),
        )

    def test_janela_ativa_usa_timestamps(self, monkeypatch):
        # problem ACTIVE com event.start gera janela absoluta from:"..."
        self._patch(monkeypatch)
        tf, _ = alerts._window({"event.start": "2026-07-08T22:31:00.000Z", "event.status": "ACTIVE"})
        assert tf.startswith('from:"')

    def test_sem_start_usa_janela_relativa(self, monkeypatch):
        # sem event.start válido, cai na janela relativa now()-Nh
        self._patch(monkeypatch)
        tf, _ = alerts._window({})
        assert tf.startswith("from:now()-")


class TestNamespaceAndDuration:
    def test_namespace_de_lista(self):
        # _namespace extrai o namespace k8s (vem como lista no problem)
        assert alerts._namespace({"k8s.namespace.name": ["app"]}) == "app"

    def test_namespace_ausente(self):
        # sem namespace, devolve None
        assert alerts._namespace({}) is None

    def test_dur_ms_converte_ns(self):
        # _dur_ms converte nanossegundos do span p/ ms legível
        assert alerts._dur_ms(7636000) == "7.64 ms"

    def test_duration_label_active(self):
        # problem ACTIVE devolve tempo decorrido ("...min")
        assert "min" in alerts._duration_label({"event.status": "ACTIVE",
                                                "event.start": "2026-07-14T00:00:00.000Z"})

    def test_duration_label_fechado_vazio(self):
        # problem fechado não mostra "ativo há"
        assert alerts._duration_label({"event.status": "CLOSED",
                                       "event.start": "2026-07-14T00:00:00.000Z"}) == ""


class TestEndpointLabel:
    def test_prefere_failing_request(self):
        # usa método + endpoint real da requisição que falhou (não o genérico 'POST')
        ctx = {"failing_requests": [{"http.request.method": "POST", "endpoint.name": "/quote/x/bestPrice"}]}
        assert alerts._endpoint_label(ctx) == "POST /quote/x/bestPrice"

    def test_fallback_span_name(self):
        # sem failing_requests, cai no span.name do breakdown
        assert alerts._endpoint_label({"span_breakdown": [{"span.name": "GET /y"}]}) == "GET /y"

    def test_vazio(self):
        # sem dados, devolve ''
        assert alerts._endpoint_label({}) == ""


class TestExcLabel:
    def test_com_funcao(self):
        assert alerts._exc_label({"code.namespace": "NS", "code.function": "fn"}) == "NS.fn"

    def test_sem_funcao(self):
        # sem função, mostra só o namespace (não 'NS.None')
        assert alerts._exc_label({"code.namespace": "NS", "code.function": None}) == "NS"


class TestHeuristicHeadline:
    def test_populado_com_servico_falhas_e_endpoint(self):
        # a hipótese degradada sintetiza serviço + falhas/% + endpoint real
        rec = {"event.name": "Failure rate increase", "event.category": "ERROR"}
        ctx = {"affected_entities": [{"id": "SERVICE-1", "name": "svc"}],
               "service_health": {"failures": {"max": 50}, "requests": {"max": 1000}},
               "failing_requests": [{"http.request.method": "POST", "endpoint.name": "/x"}]}
        assert "svc: Failure rate increase — 50 falhas em 1.000 req" in alerts._heuristic_headline(rec, ctx)


class TestMetricsSemServico:
    def test_availability_traz_metricas_do_evento(self):
        # alerta SEM serviço (availability/custom-device) ainda traz métricas dos campos do evento Davis
        rec = {"event.category": "AVAILABILITY", "dt.davis.impact_level": ["Infrastructure"],
               "root_cause_entity_name": "10.0.0.5:5432",
               "dt.davis.event_ids": ["a", "b", "c"], "event.status": "OPEN"}
        ctx = {"affected_entities": [
            {"id": "CUSTOM_DEVICE-1", "name": "pg", "type": "dt.entity.sql:postgres_instance"}]}
        assert len(alerts._build_metrics(rec, ctx)) >= 5


class TestBuildExceptions:
    def test_formata_tipo_curto_contagem_e_mensagem(self):
        # exception_events -> "N× ClasseCurta — mensagem" (sem o pacote no tipo)
        ctx = {"exception_events": [
            {"exception.type": "org.springframework.jdbc.CannotGetJdbcConnectionException",
             "exception.message": "Connection is not available", "count": 12}]}
        assert alerts._build_exceptions(ctx) == [
            "12× CannotGetJdbcConnectionException — Connection is not available"]

    def test_sem_exception_events_lista_vazia(self):
        assert alerts._build_exceptions({}) == []

    def test_causa_antes_de_wrapper(self):
        # a CAUSA real (NPE) vem ANTES do wrapper de framework, mesmo com contagem menor
        ctx = {"exception_events": [
            {"exception.type": "org.glassfish.jersey.server.internal.process.MappableException",
             "exception.message": "wrap", "count": 100},
            {"exception.type": "java.lang.NullPointerException", "exception.message": "null", "count": 5}]}
        assert alerts._build_exceptions(ctx)[0].endswith("NullPointerException — null")


class TestBuildSpans:
    def test_formata_span_falho(self):
        ctx = {"failing_requests": [{"trace.id": "0123456789abcdefx", "endpoint.name": "POST /x",
                                     "http.response.status_code": "500", "duration": "559000000",
                                     "server.address": "gw-kong"}]}
        assert "POST /x" in alerts._build_spans(ctx)[0]

    def test_sem_failing_requests_vazio(self):
        assert alerts._build_spans({}) == []


class TestBuildDeploys:
    def test_flag_deploy_perto_do_alerta(self):
        # deploy 30 min antes de o problem abrir -> marca "⚠️ 30min antes"
        rec = {"event.start": "2026-07-17T10:00:00.000Z"}
        ctx = {"recent_deploys": [{"owner": "core-app", "versao": "1.2.3",
                                   "deploy_em": "2026-07-17T09:30:00.000Z"}]}
        assert alerts._build_deploys(rec, ctx)[0].startswith("⚠️ 30min antes")

    def test_sem_recent_deploys_vazio(self):
        assert alerts._build_deploys({}, {}) == []


class TestBuildDeployImpact:
    def test_formata_regressao(self):
        ctx = {"deploy_impact": {"workload": "core-checkout-app", "versao": "9.77.4",
                                 "situacao": "regressão confirmada (erro + latência)",
                                 "erro_d1": 0.16, "erro_depois": 0.39, "piora_p50_pct": 688.8}}
        s = alerts._build_deploy_impact(ctx)
        assert s.startswith("core-checkout-app 9.77.4: regressão confirmada") and "falha" in s and "p50 +689" in s

    def test_sem_impacto_vazio(self):
        assert alerts._build_deploy_impact({}) == ""


class TestBuildDeployVerdict:
    def test_restart_diz_nao_e_deploy_novo(self):
        # versão estável + restart recente -> veredito honesto de que NÃO houve deploy novo
        ctx = {"deploy_context": [{"papel": "afetado", "versao": "2.24.3", "evento": "restart",
                                   "idade_h": 1099.0, "versao_anterior": "2.24.0"}]}
        assert "não é deploy novo" in alerts._build_deploy_verdict(ctx)

    def test_estavel_diz_improvavel(self):
        ctx = {"deploy_context": [{"papel": "afetado", "versao": "2.24.3", "evento": "estavel",
                                   "idade_h": 1099.0}]}
        assert "improvável como causa" in alerts._build_deploy_verdict(ctx)

    def test_troca_com_regressao_cita_impacto(self):
        ctx = {"deploy_context": [{"papel": "afetado", "versao": "9.77.4", "evento": "troca",
                                   "versao_anterior": "9.77.0", "gap_h": 0.2}],
               "deploy_impact": {"workload": "core-checkout-app", "versao": "9.77.4",
                                 "situacao": "regressão confirmada (latência)", "piora_p50_pct": 38.9}}
        s = alerts._build_deploy_verdict(ctx)
        assert s.startswith("troca 9.77.0→9.77.4") and "regressão confirmada" in s

    def test_troca_apos_o_alerta_nao_e_causa(self):
        # deploy com gap negativo (subiu DEPOIS do alerta) -> rotula 'APÓS o alerta'
        ctx = {"deploy_context": [{"papel": "afetado", "versao": "2.0", "evento": "troca",
                                   "versao_anterior": "1.9", "gap_h": -5.0}]}
        assert "APÓS o alerta" in alerts._build_deploy_verdict(ctx)

    def test_dependencia_com_troca_e_sinalizada(self):
        ctx = {"deploy_context": [
            {"papel": "afetado", "versao": "2.24.3", "evento": "estavel", "idade_h": 1099.0},
            {"papel": "dependencia", "workload": "shop-core-x", "versao": "1.3", "evento": "troca"}]}
        assert "dependência shop-core-x trocou p/ 1.3" in alerts._build_deploy_verdict(ctx)

    def test_sem_contexto_vazio(self):
        assert alerts._build_deploy_verdict({}) == ""


class TestBuildBusinessImpact:
    def test_queda_vira_linha_com_percentual(self):
        ctx = {"business_impact": {"situacao": "queda de negócio confirmada", "variacao_pct": -87.0,
                                   "tipos": ["simulacao", "proposta"]}}
        s = alerts._build_business_impact(ctx)
        assert s.startswith("queda de negócio confirmada") and "-87" in s

    def test_sem_impacto_nao_vira_linha(self):
        # 'sem impacto observável' NÃO vira linha (evita insinuar que não houve impacto num incidente de erro)
        ctx = {"business_impact": {"situacao": "sem impacto de negócio observável", "variacao_pct": 5.0}}
        assert alerts._build_business_impact(ctx) == ""

    def test_vazio(self):
        assert alerts._build_business_impact({}) == ""


class TestBuildFailurePayloads:
    def test_formata_motivo_com_contagem(self):
        ctx = {"failure_payloads": [{"motivo": "Unable to acquire JDBC Connection", "count": 8}]}
        assert alerts._build_failure_payloads(ctx)[0] == "8× Unable to acquire JDBC Connection"

    def test_vazio(self):
        assert alerts._build_failure_payloads({}) == []


class TestEscalationLoop:
    def test_merge_injeta_observacao_em_coletor_vazio(self):
        extra = {"escalated": [{"tool": "exceptions", "observacao": [{"x": 1}]}], "tools_used": ["exceptions"]}
        assert alerts._merge_escalation({"problem": {}}, extra)["exceptions"] == [{"x": 1}]

    def test_merge_nao_sobrescreve_existente(self):
        extra = {"escalated": [{"tool": "exceptions", "observacao": [{"novo": 2}]}], "tools_used": ["exceptions"]}
        assert alerts._merge_escalation({"exceptions": [{"orig": 1}]}, extra)["exceptions"] == [{"orig": 1}]

    def test_loop_early_stop_sem_ganho_de_confianca(self, monkeypatch):
        # confiança não melhora entre rodadas -> para após 1 rodada (2 chamadas de LLM: inicial + 1 re-síntese)
        from rca_agent.models import Diagnosis
        import rca_agent.agents.investigation_subagent as sub
        calls = {"n": 0}
        monkeypatch.setattr(alerts, "_enrich", lambda rec: {"problem": rec, "affected_entities": []})

        def fake_llm(ctx):
            calls["n"] += 1
            return Diagnosis(hypothesis="x", confidence=0.2)
        monkeypatch.setattr(alerts, "_diagnose_llm", fake_llm)
        monkeypatch.setattr(alerts, "_should_escalate", lambda d, c: True)
        monkeypatch.setattr(sub, "run_investigation",
                            lambda rec, ctx, max_calls=None: {"escalated": [{"tool": "spans", "observacao": [1]}],
                                                              "tools_used": ["spans"]})
        alerts.diagnose_with_context({"event.name": "x"})
        assert calls["n"] == 2


class TestBuildK8sEvents:
    def test_formata(self):
        ctx = {"k8s_events": [{"reason": "OOMKilled", "objeto": "pod-x", "count": 3, "mensagem": "Memory limit"}]}
        s = alerts._build_k8s_events(ctx)[0]
        assert s.startswith("OOMKilled · pod-x · 3×") and "Memory limit" in s

    def test_vazio(self):
        assert alerts._build_k8s_events({}) == []


class TestBuildDownstream:
    def test_formata_com_excecao_do_callee(self):
        ctx = {"downstream": [{"address": "gw-kong", "status": "500", "count": 15,
                               "callee_exception": "PSQLException: timeout"}]}
        s = alerts._build_downstream(ctx)[0]
        assert s.startswith("gw-kong · HTTP 500 · 15×") and "PSQLException" in s

    def test_vazio(self):
        assert alerts._build_downstream({}) == []

    def test_deploy_antigo_sem_flag_mas_com_idade(self):
        # deploy fora da janela de proximidade: sem ⚠️, mas mostra o workload → versão (referência)
        rec = {"event.start": "2026-07-17T10:00:00.000Z"}
        ctx = {"recent_deploys": [{"owner": "core-checkout-app", "versao": "9.77.0",
                                   "deploy_em": "2026-07-10T00:00:00.000Z"}]}
        linha = alerts._build_deploys(rec, ctx)[0]
        assert linha.startswith("core-checkout-app → 9.77.0") and "⚠️" not in linha

    def test_deploy_proximo_vem_primeiro(self):
        # o deploy temporalmente próximo (⚠️) é ordenado antes do antigo
        rec = {"event.start": "2026-07-17T10:00:00.000Z"}
        ctx = {"recent_deploys": [
                   {"owner": "antigo-app", "versao": "9", "deploy_em": "2026-07-10T00:00:00.000Z"},
                   {"owner": "core-checkout-app", "versao": "1", "deploy_em": "2026-07-17T09:30:00.000Z"}]}
        assert alerts._build_deploys(rec, ctx)[0].startswith("⚠️ 30min antes — core-checkout-app")


class TestCalibratedConfidence:
    def test_rasa_sem_mecanismo_teto_baixo(self):
        # 0-1 sinal, sem mecanismo -> confiança do LLM (0.9) é limitada a <=0.5
        assert alerts._calibrated_confidence(0.9, {}) <= 0.5

    def test_rica_com_mecanismo_mantem(self):
        # 5+ sinais incl. exceção real -> sem teto, mantém a do LLM
        ctx = {s: {"x": 1} for s in ("service_health", "spans", "span_breakdown", "baseline", "exceptions")}
        assert alerts._calibrated_confidence(0.9, ctx) == 0.9

    def test_sem_mecanismo_teto_06(self):
        # média (3 sinais) SEM mecanismo concreto -> teto 0.6
        ctx = {"service_health": {"x": 1}, "baseline": {"y": 1}, "recurrence": {"count": 3}}
        assert alerts._calibrated_confidence(0.9, ctx) == 0.6


class TestPrioritizedPayload:
    def test_mantem_alto_valor_dropa_baixo(self):
        # com budget apertado, deploy_impact (alta prioridade) fica e spans (baixa, enorme) é dropado
        public = {"spans": ["x" * 5000], "deploy_impact": {"situacao": "regressão"}, "problem": {"id": "P-1"}}
        out = alerts._prioritized_payload(public, 200)
        assert "deploy_impact" in out and "regress" in out

    def test_json_valido(self):
        import json as _json
        out = alerts._prioritized_payload({"problem": {"id": "P-1"}}, 32000)
        assert _json.loads(out)["problem"]["id"] == "P-1"


class TestEvidenceDepth:
    def test_rasa_sem_sinais(self):
        # sem sinais de evidência coletados -> profundidade rasa (0 sinais)
        assert alerts._evidence_depth({}) == "rasa (0 sinais)"

    def test_media_dois_a_quatro(self):
        # 2 a 4 sinais -> média
        ctx = {"service_health": {"x": 1}, "baseline": {"y": 1}}
        assert alerts._evidence_depth(ctx).startswith("média")

    def test_rica_cinco_ou_mais(self):
        # 5+ sinais -> rica
        ctx = {s: {"x": 1} for s in ("service_health", "spans", "span_breakdown",
                                     "failing_requests", "exceptions")}
        assert alerts._evidence_depth(ctx) == "rica (5 sinais)"

    def test_singular_um_sinal(self):
        # 1 sinal usa "sinal" no singular
        assert alerts._evidence_depth({"host_health": {"cpu": 1}}) == "rasa (1 sinal)"


class TestExceptionOrigin:
    def test_wrapper_reconhecido(self):
        assert alerts.dynatrace_api.is_wrapper_exception(
            "org.springframework.web.filter.OncePerRequestFilter")

    def test_causa_nao_e_wrapper(self):
        assert not alerts.dynatrace_api.is_wrapper_exception("java.lang.NullPointerException")

    def test_root_cause_pega_ultimo_caused_by(self):
        cs = "top\nCaused by: a.B: x\n at f\nCaused by: c.D: raiz\n at g"
        assert alerts.dynatrace_api._root_cause_from_stack(cs) == "c.D: raiz"


class TestBuildInvestigation:
    _CTX = {
        "affected_entities": [{"id": "SERVICE-1", "name": "svc", "type": "dt.entity.service"}],
        "failing_requests": [{"trace.id": "t1", "server.address": "kong",
                              "endpoint.name": "/x", "http.response.status_code": "500",
                              "duration": "7636000"}],
        "error_logs": [{"content": "x", "_escopo": "ambiente"}],  # evita depender de get_config
        "recipe": "error_rate", "window": {},
    }
    _REC = {"event.name": "Failure rate increase", "event.category": "ERROR", "event.status": "OPEN"}

    def test_trace_ids_das_requisicoes_falhas(self):
        # a trilha reporta os trace.ids das requisições falhas inspecionadas
        assert alerts._build_investigation(self._REC, self._CTX).trace_ids == ["t1"]

    def test_services_inclui_downstream(self):
        # os destinos downstream (server.address) entram na lista de serviços analisados
        assert "kong (downstream)" in alerts._build_investigation(self._REC, self._CTX).services

    def test_steps_nao_vazio(self):
        # a trilha tem passo a passo (o "como foi investigado")
        assert alerts._build_investigation(self._REC, self._CTX).steps

    def test_contexto_rico_cobre_todos_os_passos(self):
        # com todos os sinais presentes, a trilha monta um passo por camada coletada
        ctx = {
            "affected_entities": [{"id": "SERVICE-1", "name": "svc", "type": "dt.entity.service"}],
            "window": {"from": "A", "to": "B"}, "recipe": "error_rate",
            "service_health": {"failures": {"max": 64}, "response_time": {"max": 24010},
                               "requests": {"max": 64}},
            "span_breakdown": [{"span.name": "POST /*", "p90": 15269563, "failures": 11}],
            "exceptions": [{"code.namespace": "NS", "code.function": "fn",
                            "http.response.status_code": "500", "count": "11"}],
            "stacktrace": {"code.namespace": "NS", "code.function": "fn",
                           "_frames_total": 36, "endpoint.name": "/x"},
            "failing_requests": [{"trace.id": "t1", "server.address": "kong", "endpoint.name": "/x",
                                  "http.response.status_code": "500", "duration": "7636000"}],
            "host_health": {"cpu": {"max": 98}, "memory": {"max": 80}},
            "baseline": {"days": 7, "failure_rate_avg_pct": 96.9, "failures": {"avg": 149}},
            "changes": [{"x": 1}], "error_logs": [{"content": "x", "_escopo": "ambiente"}],
            "escalated_investigation": {"tools_used": ["spans", "baseline"]},
        }
        assert len(alerts._build_investigation(self._REC, ctx).steps) >= 9


class TestEnrichExtras:
    @staticmethod
    def _patch_depth(monkeypatch, **over):
        depth = types.SimpleNamespace(
            fetch_logs=False, fetch_traces=False, fetch_infra=False, fetch_changes=False,
            fetch_traces_detail=False, fetch_exceptions=False, fetch_baseline=False,
            baseline_days=7, max_traces=8, max_spans=10, window_padding_min=15, window_max_hours=3,
        )
        for k, v in over.items():
            setattr(depth, k, v)
        monkeypatch.setattr(alerts, "get_config",
                            lambda: types.SimpleNamespace(alerts=types.SimpleNamespace(depth=depth)))

    def test_recipe_error_roda_failing_requests(self, monkeypatch):
        # 'Failure rate increase' (recipe error_rate) + fetch_traces_detail -> coleta failing_requests
        self._patch_depth(monkeypatch, fetch_traces_detail=True)
        monkeypatch.setattr(alerts.dynatrace_api, "fetch_failing_requests",
                            lambda ids, tf, limit: [{"trace.id": "t"}])
        rec = {"affected_entity_ids": ["SERVICE-1"], "event.name": "Failure rate increase",
               "event.category": "ERROR"}
        assert alerts._enrich(rec)["failing_requests"][0]["trace.id"] == "t"

    def test_recipe_resource_nao_roda_failing_requests(self, monkeypatch):
        # 'CPU Saturation' (recipe resource) NÃO coleta failing_requests mesmo com o toggle ligado
        self._patch_depth(monkeypatch, fetch_traces_detail=True)
        rec = {"affected_entity_ids": ["SERVICE-1"], "event.name": "CPU Saturation",
               "event.category": "RESOURCE_CONTENTION"}
        assert "failing_requests" not in alerts._enrich(rec)


class TestDiagnoseLlm:
    @staticmethod
    def _patch_cfg(monkeypatch):
        monkeypatch.setattr(alerts, "get_config", lambda: types.SimpleNamespace(
            alerts=types.SimpleNamespace(
                depth=types.SimpleNamespace(context_char_budget=32000),
                teams=types.SimpleNamespace(language="pt-BR"))))

    def test_parseia_resposta(self, monkeypatch):
        # _diagnose_llm parseia o JSON do modelo em Diagnosis
        from rca_agent import llm
        self._patch_cfg(monkeypatch)
        monkeypatch.setattr(llm, "invoke_chat", lambda msgs: types.SimpleNamespace(
            content='{"hypothesis":"h","confidence":0.7,"drilldown":[{"camada":"c","detalhe":"d"}]}'))
        assert alerts._diagnose_llm({"problem": {"event.name": "x"}, "_focus": "F"}).hypothesis == "h"

    def test_injeta_focus_no_system(self, monkeypatch):
        # o focus do recipe é injetado no prompt de sistema
        from rca_agent import llm
        self._patch_cfg(monkeypatch)
        cap = {}
        monkeypatch.setattr(llm, "invoke_chat", lambda msgs: cap.update(sys=msgs[0][1]) or
                            types.SimpleNamespace(content='{"hypothesis":"h","confidence":0.5,"drilldown":[]}'))
        alerts._diagnose_llm({"problem": {}, "_focus": "FOCO-XYZ"})
        assert "FOCO-XYZ" in cap["sys"]

    def test_nao_vaza_chaves_privadas(self, monkeypatch):
        # chaves privadas (_focus) não vão no payload de dados enviado ao modelo
        from rca_agent import llm
        self._patch_cfg(monkeypatch)
        cap = {}
        monkeypatch.setattr(llm, "invoke_chat", lambda msgs: cap.update(user=msgs[1][1]) or
                            types.SimpleNamespace(content='{"hypothesis":"h","confidence":0.5,"drilldown":[]}'))
        alerts._diagnose_llm({"problem": {"event.name": "x"}, "_focus": "SEGREDO"})
        assert "SEGREDO" not in cap["user"]


class TestDiagnoseHeuristicRico:
    def test_monta_camadas_dos_novos_sinais(self):
        # o heurístico (sem LLM) monta camadas p/ falhas/exceptions/baseline já coletados — nunca delega
        ctx = {
            "service_health": {"response_time": {"max": 24010}, "failures": {"max": 64}},
            "span_breakdown": [{"span.name": "POST /*", "p90": 15269563, "failures": 11}],
            "failing_requests": [{"trace.id": "t1", "endpoint.name": "/x", "http.response.status_code": "500"}],
            "exceptions": [{"code.namespace": "NS", "code.function": "fn",
                            "http.response.status_code": "500", "count": "11"}],
            "host_health": {"cpu": {"max": 98}},
            "service_infra": {"cpu": {"max": 50}, "gc": {"max": 4}},
            "baseline": {"days": 7, "failure_rate_avg_pct": 96.9},
            "changes": [{"x": 1}],
        }
        rec = {"event.name": "Failure rate increase", "event.category": "ERROR", "event.status": "OPEN"}
        d = alerts._diagnose_heuristic(rec, ctx)
        assert any(s.camada == "Baseline" for s in d.drilldown)


class TestBuildMetrics:
    def test_usuarios_afetados(self):
        # usuários afetados do problem viram métrica
        m = alerts._build_metrics({"dt.davis.affected_users_count": 270}, {})
        assert m["Usuários afetados"] == "270"

    def test_volume_de_requisicoes(self):
        # volume de requisições (pico) vem do service_health
        ctx = {"service_health": {"requests": {"max": 344.0}}}
        assert alerts._build_metrics({}, ctx)["Requisições (pico/intervalo)"] == "344"

    def test_cpu_de_host(self):
        # CPU máx do host vira métrica com %
        ctx = {"host_health": {"cpu": {"max": 98.0}}}
        assert alerts._build_metrics({}, ctx)["CPU (máx)"] == "98%"

    def test_failure_rate_janela(self):
        # failure rate da janela = falhas.sum / req.sum
        ctx = {"service_health": {"failures": {"sum": 200.0, "max": 40.0},
                                  "requests": {"sum": 1000.0, "max": 110.0}},
               "baseline": {"days": 7, "failure_rate_avg_pct": 10.0}}
        assert alerts._build_metrics({}, ctx)["Failure rate (janela)"] == "20%"

    def test_desvio_vs_baseline(self):
        # desvio = rate_janela / baseline (× o normal) — análise comparativa
        ctx = {"service_health": {"failures": {"sum": 200.0, "max": 40.0},
                                  "requests": {"sum": 1000.0, "max": 110.0}},
               "baseline": {"days": 7, "failure_rate_avg_pct": 10.0}}
        assert alerts._build_metrics({}, ctx)["Desvio (janela vs baseline)"] == "2× o normal"

    def test_baseline_metrica(self):
        # baseline de N dias vira métrica própria
        ctx = {"baseline": {"days": 7, "failure_rate_avg_pct": 10.0}}
        assert alerts._build_metrics({}, ctx)["Baseline 7d"] == "10%"

    def test_total_de_requisicoes(self):
        # TOTAL de requisições da janela = soma, não o pico
        ctx = {"service_health": {"requests": {"sum": 1000.0, "max": 110.0}}}
        assert alerts._build_metrics({}, ctx)["Total de requisições (janela)"] == "1.000"

    def test_requisicoes_afetadas(self):
        # QUANTAS afetadas = requisições que falharam na janela (soma)
        ctx = {"service_health": {"failures": {"sum": 200.0, "max": 40.0}}}
        assert alerts._build_metrics({}, ctx)["Requisições afetadas (janela)"] == "200"

    def test_recorrencia_escopada(self):
        # VOLUME DE RECORRÊNCIA: N× em Md quando escopada à entidade
        ctx = {"recurrence": {"count": 25, "days": 30, "scoped": True}}
        assert alerts._build_metrics({}, ctx)["Recorrência"] == "25× em 30d (mesma entidade)"

    def test_recorrencia_primeira_vez(self):
        # recorrência de 1 = "1ª vez em Md"
        ctx = {"recurrence": {"count": 1, "days": 30, "scoped": True}}
        assert alerts._build_metrics({}, ctx)["Recorrência"] == "1ª vez em 30d"


class TestStatusPorColetor:
    """#2: antes desta mudanca um coletor vazio simplesmente DESAPARECIA do contexto, e o LLM
    recebia igual "a consulta rodou e nao achou nada" e "a consulta nem rodou / falhou por
    permissao". A primeira autoriza dizer "nao houve X"; a segunda, nao. O mapa `coleta`
    carrega essa diferenca."""

    @staticmethod
    def _patch_depth(monkeypatch, **over):
        depth = types.SimpleNamespace(
            fetch_logs=False, fetch_traces=False, fetch_infra=False, fetch_changes=False,
            fetch_traces_detail=False, fetch_exceptions=False, fetch_baseline=False,
            baseline_days=7, max_traces=8, max_spans=10,
            window_padding_min=15, window_max_hours=3,
        )
        for k, v in over.items():
            setattr(depth, k, v)
        monkeypatch.setattr(
            alerts, "get_config",
            lambda: types.SimpleNamespace(alerts=types.SimpleNamespace(depth=depth)),
        )

    def test_coleta_sempre_presente_no_contexto(self, monkeypatch):
        self._patch_depth(monkeypatch)
        ctx = alerts._enrich({"display_id": "P-1"})
        assert isinstance(ctx.get("coleta"), dict) and ctx["coleta"]

    def test_marca_desligado_o_que_nem_foi_pedido(self, monkeypatch):
        self._patch_depth(monkeypatch)                     # tudo desligado
        coleta = alerts._enrich({"display_id": "P-1"})["coleta"]
        for sinal in ("spans", "error_logs", "baseline", "failing_requests"):
            assert coleta[sinal] == "desligado", sinal

    def test_distingue_ok_de_vazio(self, monkeypatch):
        self._patch_depth(monkeypatch, fetch_logs=True)
        monkeypatch.setattr(alerts.dynatrace_api, "fetch_error_logs", lambda tf, limit, **kw: [{"l": 1}])
        monkeypatch.setattr(alerts.dynatrace_api, "fetch_events", lambda ids, tf, limit: [])
        ctx = alerts._enrich({"affected_entity_ids": ["E-1"]})
        assert ctx["coleta"]["error_logs"] == "ok"
        assert ctx["coleta"]["events"] == "vazio"          # RODOU e nao achou -> ausencia e FATO
        assert "events" not in ctx                         # continua fora do payload (contexto enxuto)

    def test_falha_de_permissao_nao_vira_vazio(self, monkeypatch):
        self._patch_depth(monkeypatch, fetch_logs=True)

        def _403(_tf, limit, **kw):
            raise RuntimeError("HTTP 403 forbidden: missing scope storage:logs:read")

        monkeypatch.setattr(alerts.dynatrace_api, "fetch_error_logs", _403)
        monkeypatch.setattr(alerts.dynatrace_api, "fetch_events", lambda ids, tf, limit: [])
        coleta = alerts._enrich({"affected_entity_ids": ["E-1"]})["coleta"]
        assert coleta["error_logs"] == "sem_permissao"      # e NAO "vazio"


class TestClassificaFalha:
    def test_permissao(self):
        assert alerts._classifica_falha(RuntimeError("403 Forbidden")) == "sem_permissao"
        assert alerts._classifica_falha(RuntimeError("missing scope spans:read")) == "sem_permissao"

    def test_credencial(self):
        assert alerts._classifica_falha(RuntimeError("401 Unauthorized")) == "sem_credencial"

    def test_timeout(self):
        assert alerts._classifica_falha(TimeoutError("read timed out")) == "timeout"

    def test_resto_e_erro_genérico(self):
        assert alerts._classifica_falha(ValueError("json malformado")) == "erro"


class TestListaDeColetoresNaoApodrece:
    """_COLETORES_POSSIVEIS e escrita a mao e o codigo ganha coletor novo. Sem esta checagem a
    lista apodrece em silencio e o sinal novo some do mapa `coleta` -- exatamente o problema que
    o mapa veio resolver. Ja aconteceu num rebase: o remoto tinha acrescentado coletores
    (`custom_alert`, `entity_metrics`) enquanto a lista era escrita."""

    def test_todo_coletor_do_codigo_esta_na_lista(self):
        import pathlib
        import re as _re
        fonte = pathlib.Path(alerts.__file__).read_text(encoding="utf-8")
        usados = set(_re.findall(r'tasks\["([a-z_]+)"\]', fonte))
        faltando = alerts._coletores_sem_status(usados)
        assert not faltando, (
            "coletor sem status no mapa `coleta`: %s -- acrescente em _COLETORES_POSSIVEIS"
            % sorted(faltando))
