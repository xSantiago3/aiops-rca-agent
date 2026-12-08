# test_eval_rules.py — gate determinístico de qualidade do diagnóstico (anti auto-delegação).
from rca_agent import eval_rules
from rca_agent.models import CausalStep, Diagnosis


class TestSelfDelegation:
    def test_investigar_no_dynatrace_e_delegacao(self):
        a = "Investigar no Dynatrace o breakdown de tempo (service flow/purepaths) do endpoint /token."
        assert eval_rules.is_self_delegation(a) is True

    def test_verificar_metricas_de_infra_e_delegacao(self):
        a = "Verificar métricas de infraestrutura (CPU, memória, GC, thread pool) dos pods."
        assert eval_rules.is_self_delegation(a) is True

    def test_coletar_logs_traces_e_delegacao(self):
        a = "Coletar logs/traces das entidades afetadas na janela."
        assert eval_rules.is_self_delegation(a) is True

    def test_revisar_timeline_no_dynatrace_e_delegacao(self):
        a = "Revisar entidades afetadas e a timeline do problem no Dynatrace."
        assert eval_rules.is_self_delegation(a) is True

    def test_remediacao_nao_e_delegacao(self):
        a = "Aumentar as réplicas do statefulset iam-keycloak de 2 para 4."
        assert eval_rules.is_self_delegation(a) is False

    def test_handoff_ldap_externo_nao_e_delegacao(self):
        a = "Validar a latência do LDAP/AD externo com o time de identidade."
        assert eval_rules.is_self_delegation(a) is False

    def test_handoff_fornecedor_nao_e_delegacao(self):
        a = "Abrir chamado ao fornecedor do IdP para tratar a lentidão do endpoint de token."
        assert eval_rules.is_self_delegation(a) is False

    def test_revisar_config_externa_nao_e_delegacao(self):
        a = "Revisar a configuração do realm app no Keycloak."
        assert eval_rules.is_self_delegation(a) is False

    def test_acao_heuristica_honesta_nao_e_delegacao(self):
        a = "Confirmar a causa raiz pelas evidências acima (diagnóstico automático degradado)."
        assert eval_rules.is_self_delegation(a) is False

    def test_handoff_para_time_de_banco_nao_e_delegacao(self):
        # delegar a análise a QUEM tem o poder (time do banco não-monitorado) é handoff, não auto-delegação
        a = ("Acionar o time responsável pelo banco APPDBPRD para analisar a latência de CONNECT/SELECT, "
             "pois o banco não está sob monitoramento direto deste ambiente.")
        assert eval_rules.is_self_delegation(a) is False

    def test_handoff_para_equipe_backend_sem_visibilidade_nao_e_delegacao(self):
        # o agente declara que o Dynatrace só observa o ingress (sem visibilidade interna) -> handoff válido
        a = ("Solicitar à equipe responsável pelo backend a análise do erro recorrente, pois o Dynatrace "
             "aqui só observa o ingress e não tem visibilidade interna desse serviço.")
        assert eval_rules.is_self_delegation(a) is False


class TestDetectSelfDelegation:
    def test_conta_todas_as_acoes_delegadoras(self):
        acts = ["Investigar no Dynatrace os logs.", "Aumentar réplicas.", "Verificar CPU no Dynatrace."]
        assert len(eval_rules.detect_self_delegation(acts)) == 2

    def test_lista_vazia_nao_gera_achado(self):
        assert eval_rules.detect_self_delegation([]) == []

    def test_achado_tem_severidade_error(self):
        f = eval_rules.detect_self_delegation(["Investigar no Dynatrace os spans."])[0]
        assert f.severity == "error"


class TestCheckStructural:
    def _diag(self, **kw):
        base = dict(hypothesis="fila saturada no checkout", confidence=0.8,
                    drilldown=[CausalStep(camada="Endpoint", detalhe="POST /checkout p90 2570 ms (+532%)")],
                    metrics={"Falhas (pico/intervalo)": "247"})
        base.update(kw)
        return Diagnosis(**base)

    def test_hipotese_vazia_e_erro(self):
        fs = eval_rules.check_structural(self._diag(hypothesis="  "))
        assert any(f.rule == "empty_hypothesis" and f.is_error for f in fs)

    def test_drilldown_vazio_e_erro(self):
        fs = eval_rules.check_structural(self._diag(drilldown=[]))
        assert any(f.rule == "empty_drilldown" and f.is_error for f in fs)

    def test_drilldown_sem_numero_gera_aviso(self):
        d = self._diag(hypothesis="fila saturada", drilldown=[CausalStep(camada="Sintoma", detalhe="lentidão geral")])
        fs = eval_rules.check_structural(d)
        assert any(f.rule == "no_concrete_data" for f in fs)

    def test_metricas_ausentes_com_saude_coletada_gera_aviso(self):
        d = self._diag(metrics={})
        fs = eval_rules.check_structural(d, {"service_health": {"failures": {"max": 1}}})
        assert any(f.rule == "missing_metrics" for f in fs)

    def test_sinaliza_fallback_heuristico(self):
        d = self._diag(hypothesis="X — categoria ERROR [diagnóstico automático degradado]")
        fs = eval_rules.check_structural(d)
        assert any(f.rule == "heuristic_fallback" for f in fs)

    def test_diagnostico_bom_nao_gera_erro(self):
        fs = eval_rules.check_structural(self._diag(), {"service_health": {"failures": {"max": 1}}})
        assert not eval_rules.has_regression(fs)


class TestDrilldownDelegation:
    def _diag(self, detalhe):
        return Diagnosis(hypothesis="x", confidence=0.6, drilldown=[CausalStep(camada="C", detalhe=detalhe)])

    def test_prescreve_investigar_no_dynatrace_e_erro(self):
        d = self._diag("É preciso investigar no Dynatrace o breakdown de tempo do endpoint.")
        assert eval_rules.has_regression(eval_rules.detect_drilldown_delegation(d))

    def test_descricao_normal_nao_e_delegacao(self):
        d = self._diag("Os spans mostram breakdown com SELECT de 4 s por chamada ao banco.")
        assert eval_rules.detect_drilldown_delegation(d) == []

    def test_fronteira_externa_nao_e_delegacao(self):
        d = self._diag("É preciso verificar a latência interna do LDAP externo, fora da nossa visibilidade.")
        assert eval_rules.detect_drilldown_delegation(d) == []

    def test_adjetivo_necessario_sem_verbo_nao_e_delegacao(self):
        # falso-positivo visto num synthetic monitor: "necessário" é adjetivo e "requisições"
        # é substantivo descritivo — sem verbo de investigação, NÃO é prescrição de drilldown.
        d = self._diag("As falhas HTTP entregues pelo ingress impediram que o Portal apresentasse o "
                       "elemento HTML necessário no passo 14; o serviço processou ~852 mil requisições na janela.")
        assert eval_rules.detect_drilldown_delegation(d) == []

    def test_prescricao_sem_verbo_de_investigacao_nao_e_delegacao(self):
        # cue prescritivo + objeto alcançável, mas SEM verbo de investigação -> descritivo, não delega.
        d = self._diag("É necessário o breakdown de latência das requisições observadas na janela.")
        assert eval_rules.detect_drilldown_delegation(d) == []

    def test_prescreve_verificar_metrica_ainda_e_delegacao(self):
        # guarda: prescritivo + VERBO de investigação + objeto alcançável continua reprovando.
        d = self._diag("Recomenda-se analisar a latência e as requisições no Dynatrace para confirmar.")
        assert eval_rules.has_regression(eval_rules.detect_drilldown_delegation(d))


class TestHasRegression:
    def test_true_quando_ha_erro(self):
        fs = [eval_rules.Finding("x", "error", "m")]
        assert eval_rules.has_regression(fs) is True

    def test_false_quando_so_avisos(self):
        fs = [eval_rules.Finding("x", "warning", "m")]
        assert eval_rules.has_regression(fs) is False
