"""A entrega ao self-healing: o gate, o payload e o que NUNCA pode acontecer.

CONTEXTO: os self-healings deployados já ficaram dias sem ser chamados -- log só com sondas.
O pipeline injetava `SELFHEALING_WEBHOOK_URL`, `_ENABLED` e `_AUTH_TOKEN`, e nenhum código
Python lia. Estes testes existem para que a ligação não volte a ficar no chão sem ninguém
perceber.

O teste que mais importava aqui já foi `test_regua_nao_avaliada_ENVIA`. A política mudou
(FinOps): só o ACIONÁVEL vai. O risco que aquele teste cobria -- régua que não carrega desliga
o self-healing em silêncio -- agora é de uma verificação pós-deploy e do rótulo de `enviar`.
"""
from __future__ import annotations

import pytest

from rca_agent.models import AffectedEntity, Criticidade, Diagnosis, DynatraceProblem
from rca_agent.tools import selfheal


def _problem(**kw) -> DynatraceProblem:
    base = dict(problem_id="P-1", title="Failure rate increase", status="OPEN",
                affected_entities=[AffectedEntity(entity_id="SERVICE-A", name="svc-a",
                                                  type="SERVICE", tags=["env:prd"])])
    base.update(kw)
    return DynatraceProblem(**base)


def _acionavel() -> Diagnosis:
    return Diagnosis(hypothesis="x", criticidade=Criticidade(nivel="ERRO", regra=4))


class TestGate:
    """Quem vira card e quem não vira."""

    def test_regua_nao_avaliada_NAO_envia(self):
        """FinOps: perto de metade do que chegava ao self-healing era não avaliada, a várias
        chamadas de LLM cada. Agora só o acionável vai; a não avaliada continua indo ao Teams."""
        assert selfheal.vale_enviar(Diagnosis(hypothesis="x")) is False

    def test_rotulo_da_nao_avaliada_diz_o_motivo(self, monkeypatch):
        """Régua que não carrega para o self-healing em silêncio. O rótulo que vai ao log do
        webhook é o que deixa isso visível sem abrir o pod."""
        monkeypatch.setattr(selfheal, "enabled", lambda: True)
        d = Diagnosis(hypothesis="x", criticidade_motivo="regua_indisponivel")
        assert selfheal.enviar(_problem(), d) == "nao avaliada (regua_indisponivel)"

    @pytest.mark.parametrize("nivel", ["CRITICO", "ERRO"])
    def test_acionavel_envia(self, nivel):
        d = Diagnosis(hypothesis="x", criticidade=Criticidade(nivel=nivel, regra=4))
        assert selfheal.vale_enviar(d) is True

    @pytest.mark.parametrize("nivel", ["ATENCAO", "INFO"])
    def test_nao_acionavel_nao_envia(self, nivel):
        """Só recusamos quando a régua MEDIU e disse que não é acionável -- aí há informação."""
        d = Diagnosis(hypothesis="x", criticidade=Criticidade(nivel=nivel, regra=9))
        assert selfheal.vale_enviar(d) is False


class TestPayload:
    def test_titulo_vazio_nao_derruba(self):
        """`title` é o único obrigatório do outro lado, com `min_length=1`: vazio daria 422.

        Perder o card por título vazio seria um jeito bobo de falhar, ainda mais porque o
        título vem do Dynatrace e não é nosso.
        """
        tip = selfheal._tip(_problem(title=""), Diagnosis(hypothesis=""))
        assert tip["title"]

    def test_entidade_vai_com_tipo_e_id(self):
        """`entity_type` é o que deixa o self-healing separar serviço de host -- e "afeta
        alguma entidade SERVICE" foi o sinal mais forte da validação contra o ServiceNow."""
        tip = selfheal._tip(_problem(), Diagnosis(hypothesis="x"))
        assert tip["affected_entities"] == [
            {"name": "svc-a", "entity_type": "SERVICE", "entity_id": "SERVICE-A"}]
        assert tip["affected_services"] == ["svc-a"]

    def test_veredito_da_regua_vai_inteiro(self):
        """Inclusive os `ajustes`: são eles que explicam POR QUE este virou card."""
        crit = Criticidade(nivel="ERRO", regra=4, taxa=100.0,
                           ajustes=["+1 servico sustenta jornada: Pagamentos"])
        tip = selfheal._tip(_problem(), Diagnosis(hypothesis="x", criticidade=crit))
        assert tip["evidence"]["criticidade"]["nivel"] == "ERRO"
        assert tip["evidence"]["criticidade"]["ajustes"] == crit.ajustes
        assert tip["severity"] == "ERRO"

    def test_campos_vazios_nao_entram(self):
        """Payload sem ruído: o outro lado tolera ausência, e campo vazio só polui o card."""
        tip = selfheal._tip(_problem(), Diagnosis(hypothesis="x"))
        assert all(v not in (None, "", [], {}) for v in tip.values())


class TestNaoDerruba:
    def test_desligado_nao_faz_io(self, monkeypatch):
        """Sem URL, `enviar` devolve rótulo e NÃO tenta rede -- o alerta já foi ao Teams."""
        monkeypatch.setattr(selfheal, "url", lambda: "")
        assert selfheal.enviar(_problem(), Diagnosis(hypothesis="x")) == "desligado"

    def test_erro_de_rede_nao_levanta(self, monkeypatch):
        """A regra do módulo: toda exceção morre aqui.

        Um self-healing fora do ar não pode derrubar o `_process` e fazer um alerta JÁ
        ENTREGUE parecer que falhou.
        """
        monkeypatch.setattr(selfheal, "enabled", lambda: True)
        monkeypatch.setattr(selfheal, "url", lambda: "http://x.invalid/webhook")

        def explode(*a, **k):
            raise OSError("sem rota")

        monkeypatch.setattr(selfheal.urllib.request, "urlopen", explode)
        assert selfheal.enviar(_problem(), _acionavel()) == "falhou"

    def test_enabled_exige_url_E_interruptor(self, monkeypatch):
        monkeypatch.setattr(selfheal, "url", lambda: "http://x/webhook")
        cfg = type("C", (), {"selfhealing_enabled": "false"})()
        monkeypatch.setattr(selfheal, "_cfg", lambda: cfg)
        assert selfheal.enabled() is False
        cfg.selfhealing_enabled = "true"
        assert selfheal.enabled() is True


class TestHandoffCorreto:
    """Os campos que iam ERRADOS (`selfheal.py` antes desta mudança)."""

    def test_downstream_NAO_vai_como_upstream(self):
        """No contrato, `upstream_services` são os serviços A MONTANTE. Ia a lista de downstream."""
        d = Diagnosis(hypothesis="x", downstream=["gw-kong 504 ×12", "core-x 500 ×3"])
        tip = selfheal._tip(_problem(), d, {})
        assert "upstream_services" not in tip
        assert tip["called_dependency"] == "gw-kong 504 ×12"
        assert tip["evidence"]["downstream"] == ["gw-kong 504 ×12", "core-x 500 ×3"]

    def test_recorrencia_de_30d_e_a_do_davis(self):
        d = Diagnosis(hypothesis="x", recurrence_series=[{"day": "d", "count": 2}] * 7)
        tip = selfheal._tip(_problem(), d, {"recurrence": {"count": 42, "days": 30, "scoped": True}})
        assert tip["recurrence"] == {"occurrence_count": 42, "window": "30d"}

    def test_so_a_serie_leva_a_janela_da_serie(self):
        """Antes: soma de 7 dias rotulada '30d'."""
        d = Diagnosis(hypothesis="x", recurrence_series=[{"day": "d", "count": 2}] * 7)
        assert selfheal._tip(_problem(), d, {})["recurrence"] == {"occurrence_count": 14, "window": "7d"}

    def test_veredito_improvavel_NAO_e_deploy_suspeito(self):
        """Antes era `bool(deploy_verdict)`: verdadeiro com o veredito dizendo 'improvável'."""
        d = Diagnosis(hypothesis="x", deploy_verdict="2.4.1 em produção há 9d, sem deploy recente — improvável como causa")
        ctx = {"deploy_context": [{"papel": "afetado", "evento": "estavel", "versao": "2.4.1", "gap_h": 216}]}
        tip = selfheal._tip(_problem(), d, ctx)
        assert tip["deployment_suspected"] is False
        assert tip["deployment_version"] == "2.4.1"

    def test_troca_de_versao_perto_do_alerta_e_suspeito(self):
        ctx = {"deploy_context": [{"papel": "afetado", "evento": "troca", "versao": "2.5.0",
                                   "gap_h": 1.0, "desde": "2026-10-14T12:00:00+00:00"}]}
        tip = selfheal._tip(_problem(), Diagnosis(hypothesis="x"), ctx)
        assert tip["deployment_suspected"] is True
        assert tip["deployment_at"] == "2026-10-14T12:00:00+00:00"

    def test_regressao_confirmada_e_suspeito_mesmo_longe(self):
        ctx = {"deploy_context": [{"papel": "afetado", "evento": "troca", "versao": "2.5.0", "gap_h": 30}],
               "deploy_impact": {"situacao": "regressão confirmada"}}
        assert selfheal._tip(_problem(), Diagnosis(hypothesis="x"), ctx)["deployment_suspected"] is True

    def test_sem_dado_de_deploy_nao_afirma_nada(self):
        assert "deployment_suspected" not in selfheal._tip(_problem(), Diagnosis(hypothesis="x"), {})


class TestHandoffCompleto:
    """O que o RCA já coletava e não chegava -- a maioria dos cards do self-healing reclamava."""

    _STACK = ("org.springframework.web.client.ResourceAccessException: I/O error\n"
              "\tat com.example.app.query.commands.CommandProposal.execute(CommandProposal.java:57)\n"
              "\tat com.example.app.query.services.ProposalService.listOrdersInCore(ProposalService.java:263)\n"
              "\tat jdk.internal.reflect.GeneratedMethodAccessor12.invoke(Unknown Source)")

    def _ctx(self, **kw):
        base = {
            "exception_events": [{"exception.type": "org.springframework.web.client.ResourceAccessException",
                                  "exception.message": "I/O error on POST request: Read timed out", "count": 16}],
            "stacktrace": {"code.call_stack": self._STACK,
                           "root_cause": "Caused by: java.net.SocketTimeoutException: Read timed out"},
            "failing_requests": [{"trace.id": "4bf92f3577b34da6a3ce929d0e0e4736", "http.request.method": "post"}],
            "kbgraph": {"code_for_failure": [
                {"id": "f", "name": "listOrdersInCore", "repo": "acme.cross.bff.graphql.app",
                 "file": "acme.cross.bff.graphql.app/main/java/com/my-org/app/query/services/ProposalService.java",
                 "line": 260}]},
        }
        base.update(kw)
        return base

    def test_excecao_com_FQCN_e_mensagem_completa(self):
        d = Diagnosis(hypothesis="x", exceptions=["16× ResourceAccessException — I/O error on POST…"])
        tip = selfheal._tip(_problem(), d, self._ctx())
        assert tip["exception_type"] == "org.springframework.web.client.ResourceAccessException"
        assert tip["exception_message"] == "I/O error on POST request: Read timed out"

    def test_stack_frames_estruturados(self):
        tip = selfheal._tip(_problem(), Diagnosis(hypothesis="x"), self._ctx())
        assert tip["stack_frames"][1] == {"class": "com.example.app.query.services.ProposalService",
                                          "method": "listOrdersInCore", "file": "ProposalService.java",
                                          "line": 263}
        assert tip["stack_frames"][2] == {"class": "jdk.internal.reflect.GeneratedMethodAccessor12",
                                          "method": "invoke", "file": "Unknown Source"}

    def test_causa_de_origem_vira_cadeia(self):
        tip = selfheal._tip(_problem(), Diagnosis(hypothesis="x"), self._ctx())
        assert tip["exception_chain"] == [{"type": "java.net.SocketTimeoutException", "message": "Read timed out"}]

    def test_trace_e_endpoint_que_falhou(self):
        d = Diagnosis(hypothesis="x", failure_signatures=[
            {"service": "s", "endpoint": "—", "status": 500}, {"service": "s", "endpoint": "POST /graphql", "status": 500}])
        tip = selfheal._tip(_problem(), d, self._ctx())
        assert tip["trace_id"] == "4bf92f3577b34da6a3ce929d0e0e4736"
        assert (tip["http_method"], tip["failed_endpoint"]) == ("POST", "/graphql")

    def test_metodo_http_do_trace_quando_o_endpoint_nao_traz(self):
        d = Diagnosis(hypothesis="x", failure_signatures=[{"endpoint": "listOrdersInCore"}])
        tip = selfheal._tip(_problem(), d, self._ctx())
        assert (tip["http_method"], tip["failed_endpoint"]) == ("POST", "listOrdersInCore")

    def test_um_repo_so_vira_repo_com_o_caminho_do_ADO(self):
        """O grafo guarda `<repo>/main/...` (o ZIP do ADO come o `src/`); o self-healing lê no ADO."""
        tip = selfheal._tip(_problem(), Diagnosis(hypothesis="x"), self._ctx())
        assert tip["repo"] == {"repo": "acme.cross.bff.graphql.app", "suspected_paths": [
            "/src/main/java/com/my-org/app/query/services/ProposalService.java"]}

    def test_repos_diferentes_NAO_viram_repo(self):
        """O mesmo FQCN existe em forks; um repo errado faria o self-healing ler o código errado.
        Os candidatos vão em ordem alfabética."""
        kb = {"code_for_failure": [{"repo": "portal.catalog.bff.graphql.app", "file": "b"},
                                   {"repo": "acme.cross.bff.graphql.app", "file": "a"}]}
        tip = selfheal._tip(_problem(), Diagnosis(hypothesis="x"), self._ctx(kbgraph=kb))
        assert "repo" not in tip
        assert tip["evidence"]["repos_candidatos"] == ["acme.cross.bff.graphql.app",
                                                       "portal.catalog.bff.graphql.app"]

    def test_sem_contexto_continua_como_antes(self):
        tip = selfheal._tip(_problem(), Diagnosis(hypothesis="x", exceptions=["1× E — m"]))
        assert tip["exception_message"] == "1× E — m"
        assert "stack_frames" not in tip and "repo" not in tip

    def test_contexto_estranho_nao_custa_o_card(self, monkeypatch):
        """Formato inesperado num campo novo cai para o envio só com o diagnóstico."""
        import json as _json
        monkeypatch.setattr(selfheal, "enabled", lambda: True)
        monkeypatch.setattr(selfheal, "url", lambda: "http://sh")
        monkeypatch.setattr(selfheal, "_cfg", lambda: type("C", (), {})())
        enviado = {}

        class _R:
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def read(self):
                return b'{"status": "accepted", "job_id": "j1"}'

        def falso(req, timeout=None):
            enviado["corpo"] = _json.loads(req.data.decode())
            return _R()

        monkeypatch.setattr(selfheal.urllib.request, "urlopen", falso)
        ctx = {"recurrence": {"count": "não-número"}}
        assert selfheal.enviar(_problem(), _acionavel(), ctx).startswith("ok")
        assert enviado["corpo"]["title"] == "Failure rate increase"
