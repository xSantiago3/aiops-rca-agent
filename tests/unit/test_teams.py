# test_teams.py
import sys
import types

import pytest

from rca_agent.config import EmailConfig
from rca_agent.models import (
    HEURISTIC_MARKER,
    AffectedEntity,
    CausalStep,
    Criticidade,
    Diagnosis,
    DynatraceProblem,
)
from rca_agent.tools import teams
from rca_agent.tools.base import ToolError


def _problem():
    return DynatraceProblem(
        problem_id="P-9", title="Falha no checkout", severity="ERROR", status="OPEN",
        management_zones=["Pagamentos"], root_cause="rc",
        affected_entities=[AffectedEntity(name="svc-pag", type="SERVICE")],
        url="https://dt.example/problem/1",
    )


def _diag():
    return Diagnosis(
        hypothesis="fila saturada", confidence=0.82,
        drilldown=[CausalStep(camada="Endpoint", detalhe="latência 5x no /checkout")],
    )


def _cfg_stub(backend, dry_run=False, outbox=".", wf_id="", daily_limit=3, subject_tag="",
              teams_targets="", somente_acionavel=True):
    target = types.SimpleNamespace(name="sre-geral", webhook=lambda: "https://hook.local", webhook_env="TEAMS")
    alerts = types.SimpleNamespace(
        get_teams_target=lambda n: target,
        teams=types.SimpleNamespace(backend=backend, outbox_dir=outbox),
        email=types.SimpleNamespace(to=["a@b.com"]),
        filters=types.SimpleNamespace(skip_statuses=["CLOSED", "RESOLVED"],
                                      somente_acionavel=somente_acionavel),
        dedupe=types.SimpleNamespace(daily_limit=daily_limit),
    )
    return types.SimpleNamespace(
        alerts=alerts,
        settings=types.SimpleNamespace(dry_run=dry_run, dt_email_workflow_id=wf_id,
                                       subject_tag=subject_tag,
                                       teams_targets_json=teams_targets),
    )


@pytest.fixture(autouse=True)
def _stub_dedupe(monkeypatch):
    # isola os testes do store real de dedupe (não toca sqlite/.state)
    monkeypatch.setattr(teams.dedupe, "count_today", lambda problem: 0)
    monkeypatch.setattr(teams.dedupe, "record", lambda problem: None)


class TestBuildCard:
    def test_botao_dynatrace(self):
        # build_card inclui o botão de abrir no Dynatrace quando há url
        card = teams.build_card(_problem(), _diag())
        assert card["actions"][0]["url"] == "https://dt.example/problem/1"

    def test_inclui_drilldown(self):
        # a cadeia de drilldown aparece serializada no card (dentro do container oculto)
        assert "latência 5x" in __import__("json").dumps(teams.build_card(_problem(), _diag()), ensure_ascii=False)

    def test_drilldown_tem_botao_toggle(self):
        # o drilldown fica atrás de um botão "Drilldown" (Action.ToggleVisibility)
        dump = __import__("json").dumps(teams.build_card(_problem(), _diag()), ensure_ascii=False)
        assert "Action.ToggleVisibility" in dump

    def test_drilldown_oculto_por_padrao(self):
        # o container do drilldown começa oculto (isVisible=False)
        card = teams.build_card(_problem(), _diag())
        cont = next(b for b in card["body"] if b.get("id") == "drilldown_details")
        assert cont["isVisible"] is False

    def test_severidade_desconhecida_usa_default(self):
        # severidade fora do mapa não quebra (usa accent/🔔)
        prob = _problem()
        prob.severity = "XPTO"
        assert teams.build_card(prob, _diag())["type"] == "AdaptiveCard"

    def test_inclui_secao_metricas(self):
        # quando diagnosis.metrics existe, o card mostra os números (bloco Métricas)
        import json as _json
        d = _diag()
        d.metrics = {"Requisições (pico/intervalo)": "344", "Usuários afetados": "270"}
        assert "Requisições (pico/intervalo)" in _json.dumps(teams.build_card(_problem(), d), ensure_ascii=False)

    def test_inclui_secao_excecoes(self):
        # quando diagnosis.exceptions existe, o card mostra a lista (bloco ⚠️ Exceções)
        import json as _json
        d = _diag()
        d.exceptions = ["12× CannotGetJdbcConnectionException — Connection is not available"]
        assert "CannotGetJdbcConnectionException" in _json.dumps(
            teams.build_card(_problem(), d), ensure_ascii=False)

    def test_inclui_secao_falhas_por_endpoint(self):
        # quando diagnosis.failure_signatures existe, o card mostra a tabela correlacionada
        import json as _json
        d = _diag()
        d.failure_signatures = [{"service": "svc", "endpoint": "POST /x", "status": "500",
                                 "count": 3, "exception": "NullPointerException: null"}]
        assert "Falhas por endpoint" in _json.dumps(teams.build_card(_problem(), d), ensure_ascii=False)

    def test_inclui_secao_spans(self):
        # quando diagnosis.spans existe, o card mostra a seção 'Spans analisados'
        import json as _json
        d = _diag()
        d.spans = ["trace abc123 · POST /x · HTTP 500 · 559 ms · →gw-kong"]
        assert "Spans analisados" in _json.dumps(teams.build_card(_problem(), d), ensure_ascii=False)

    def test_mostra_o_que_NAO_deu_para_ver_no_lugar_da_profundidade(self):
        # "Profundidade da evidência" era métrica interna (quase tudo saía "rica" e o card parecia raso).
        # O card passa a dizer o que o agente tentou e não conseguiu ver.
        import json as _json
        d = _diag()
        d.evidence_depth = "rica (9 sinais)"
        d.lacunas = "logs de erro, spans (timeout)"
        texto = _json.dumps(teams.build_card(_problem(), d), ensure_ascii=False)
        assert "Profundidade da evidência" not in texto
        assert "Sem dado de: logs de erro, spans (timeout)" in texto

    def test_sem_lacuna_sem_linha(self):
        import json as _json
        assert "Sem dado de" not in _json.dumps(teams.build_card(_problem(), _diag()), ensure_ascii=False)

    def test_inclui_secao_deploys(self):
        # quando diagnosis.deploys existe, o card mostra a seção 'Deploys recentes'
        import json as _json
        d = _diag()
        d.deploys = ["⚠️ 8min antes — core-open-sale-app → 1.21.7 (17/07 00:42 UTC)"]
        assert "Deploys recentes" in _json.dumps(teams.build_card(_problem(), d), ensure_ascii=False)


class TestVisualHelpers:
    _SERIE = [{"day": "13/07", "count": 1}, {"day": "14/07", "count": 5}, {"day": "15/07", "count": 2}]

    def test_vbar_vazio(self):
        # série vazia -> sem gráfico
        assert teams._vbar_chart([]) == []

    def test_vbar_uma_coluna_por_dia(self):
        # o ColumnSet tem uma coluna (barra) por dia da série
        cols = next(e for e in teams._vbar_chart(self._SERIE) if e["type"] == "ColumnSet")["columns"]
        assert len(cols) == 3

    def test_vbar_pico_em_vermelho(self):
        # a barra (Container) do maior valor usa style 'attention' (vermelho)
        cols = next(e for e in teams._vbar_chart(self._SERIE) if e["type"] == "ColumnSet")["columns"]
        assert cols[1]["items"][1]["style"] == "attention"

    def test_vbar_contagem_em_cima(self):
        # a contagem do dia aparece como rótulo (TextBlock) na coluna
        cols = next(e for e in teams._vbar_chart(self._SERIE) if e["type"] == "ColumnSet")["columns"]
        assert cols[1]["items"][0]["text"] == "5"

    def test_vbar_data_embaixo(self):
        # a data (dd/mm) aparece embaixo da barra
        cols = next(e for e in teams._vbar_chart(self._SERIE) if e["type"] == "ColumnSet")["columns"]
        assert cols[1]["items"][2]["text"] == "14/07"

    # Os dois testes de `_compare_bars` sairam com a funcao: a barra
    # "janela vs media 7d" foi removida do card -- dois graficos competiam pela mesma
    # atencao e o failure rate da janela ja aparece nos KPIs, em numero.
    def test_nao_ha_mais_barra_comparativa(self):
        assert not hasattr(teams, "_compare_bars"),             "a barra janela-vs-media foi removida; funcao morta e como config morta"
        d = _diag()
        d.metrics = {"Failure rate (janela)": "18.72%", "Baseline 7d": "1.0%"}
        card = teams._card(d) if hasattr(teams, "_card") else None
        if card is not None:
            assert "janela vs média 7d" not in str(card)

    def test_card_versao_1_5(self):
        # o card declara version 1.5 (Teams/Power Automate não renderiza 1.6 -> card não exibido)
        assert teams.build_card(_problem(), _diag())["version"] == "1.5"

    def test_kpi_borda_cantos_em_1_5(self):
        # cantos+borda voltam nos KPIs (funcionam em 1.5; era só a declaração 1.6 que quebrava)
        cont = teams._kpi_row([("X", "1", "good")])["columns"][0]["items"][0]
        assert cont["roundedCorners"] is True and cont["showBorder"] is True

    def test_card_tem_speak_acessibilidade(self):
        # o card define 'speak' (resumo p/ leitores de tela) — aviso de acessibilidade do designer
        assert teams.build_card(_problem(), _diag()).get("speak")

    def test_status_no_subtitulo(self):
        # status vai p/ o subtítulo (sob o título), não mais no FactSet
        header = teams.build_card(_problem(), _diag())["body"][0]
        subtitle = header["columns"][1]["items"][1]["text"]
        assert "OPEN" in subtitle

    def test_afetado_em_uma_linha_sem_id_nem_management_zone(self):
        # o FactSet "Servidores/serviços (com id) + Management zones" virou UMA linha com o nome
        import json as _json
        card = teams.build_card(_problem(), _diag())
        texto = _json.dumps(card, ensure_ascii=False)
        assert "Afetado: **svc-pag**" in texto
        assert "Management zones" not in texto and "Servidores/serviços" not in texto
        assert not any(e.get("type") == "FactSet" and any(f.get("title") == "Status" for f in e.get("facts", []))
                       for e in card["body"])

    def test_kpi_numero_monospace(self):
        # o número do KPI usa fontType Monospace
        num = teams._kpi_row([("X", "1", "good")])["columns"][0]["items"][0]["items"][1]
        assert num["fontType"] == "Monospace"

    def test_kpis_antes_do_factset(self):
        # POSICIONAMENTO: os KPIs (ColumnSet) vêm ANTES do FactSet de metadados no corpo
        d = _diag()
        d.metrics = {"Failure rate (janela)": "7.73%"}
        body = teams.build_card(_problem(), d)["body"]
        idx_kpi = next(i for i, e in enumerate(body)
                       if e.get("type") == "ColumnSet" and e.get("columns", [{}])[0].get("items", [{}])[0].get("type") == "Container")
        idx_meta = next(i for i, e in enumerate(body) if str(e.get("text", "")).startswith("Afetado:"))
        assert idx_kpi < idx_meta

    def test_kpis_pega_failure_rate(self):
        d = _diag()
        d.metrics = {"Failure rate (janela)": "18.72%"}
        assert teams._kpis(d)[0][0] == "Failure rate"

    def test_kpis_no_maximo_quatro(self):
        d = _diag()
        d.metrics = {"Failure rate (janela)": "1%", "Requisições afetadas (janela)": "2",
                     "CPU (máx)": "90%", "Recorrência": "5× em 30d", "Ativo há": "3min"}
        assert len(teams._kpis(d)) <= 4

    def test_card_mostra_kpi(self):
        import json as _json
        d = _diag()
        d.metrics = {"Failure rate (janela)": "18.72%"}
        assert "Failure rate" in _json.dumps(teams.build_card(_problem(), d), ensure_ascii=False)

    def test_card_mostra_grafico_recorrencia(self):
        import json as _json
        d = _diag()
        d.recurrence_series = [{"day": "13/07", "count": 1}, {"day": "14/07", "count": 4}]
        assert "Recorrência por dia" in _json.dumps(teams.build_card(_problem(), d), ensure_ascii=False)


class TestRenderMarkdown:
    def test_inclui_investigacao_inicial(self):
        # a seção do topline agora se chama "Investigação inicial" (era "Causa raiz")
        assert "Investigação inicial" in teams.render_markdown(_problem(), _diag())

    def test_inclui_management_zones(self):
        # com management zones, a linha é inserida
        assert "Management zones" in teams.render_markdown(_problem(), _diag())

    def test_metricas_vem_acima_da_investigacao_inicial(self):
        # Métricas devem aparecer ANTES da "Investigação inicial"
        d = _diag()
        d.metrics = {"Falhas (pico/intervalo)": "44"}
        md = teams.render_markdown(_problem(), d)
        assert md.index("## Métricas") < md.index("## Investigação inicial")


class TestSecoesRemovidas:
    def test_card_sem_secao_investigacao(self):
        # a seção "🔍 Investigação" foi removida do card (trace.ids já vêm no drilldown do LLM)
        import json as _json
        assert "🔍 Investigação" not in _json.dumps(teams.build_card(_problem(), _diag()), ensure_ascii=False)


class TestConfidenceAndImpact:
    def test_confianca_degradada_no_markdown(self):
        # diagnóstico heurístico (marcador) mostra "degradado" no lugar do %
        d = _diag()
        d.hypothesis = f"causa X [{HEURISTIC_MARKER}]"
        assert "degradado" in teams.render_markdown(_problem(), d)

    def test_confianca_normal_mostra_percentual(self):
        # diagnóstico normal (LLM) mostra o percentual de confiança
        assert "82%" in teams.render_markdown(_problem(), _diag())

    def test_card_mostra_metrica_ativo_ha(self):
        # o tempo ativo aparece como métrica (FactSet), não mais como linha solta
        import json as _json
        d = _diag()
        d.metrics = {"Ativo há": "2h 5min", "Usuários afetados": "270"}
        assert "2h 5min" in _json.dumps(teams.build_card(_problem(), d), ensure_ascii=False)


class TestEnvelope:
    def test_envelope_workflows(self):
        # _envelope embrulha o card no formato do Workflows
        env = teams._envelope({"x": 1})
        assert env["attachments"][0]["contentType"] == "application/vnd.microsoft.card.adaptive"


class TestRenderHtml:
    def test_html_tem_titulo(self):
        # o HTML do e-mail inclui o título do problem
        assert "Falha no checkout" in teams._render_html(_problem(), _diag())


class TestWriteOutbox:
    def test_grava_md_e_json(self, tmp_path):
        # _write_outbox grava o .md e o .json e devolve o caminho do .md
        path = teams._write_outbox(str(tmp_path), _problem(), _diag(), teams.build_card(_problem(), _diag()))
        assert path.endswith("P-9.md")

    def test_json_existe(self, tmp_path):
        # o arquivo .json do card é criado
        teams._write_outbox(str(tmp_path), _problem(), _diag(), {"type": "AdaptiveCard"})
        assert (tmp_path / "P-9.json").exists()


class TestSend:
    def test_dry_run_nao_envia(self, monkeypatch):
        # com dry-run (via config), send não envia
        monkeypatch.setattr(teams, "get_config", lambda: _cfg_stub("webhook", dry_run=True))
        res = teams.send("sre-geral", _problem(), _diag())
        assert res.dry_run is True

    def test_backend_file_grava(self, monkeypatch, tmp_path):
        # backend=file grava e marca sent=True
        monkeypatch.setattr(teams, "get_config", lambda: _cfg_stub("file", dry_run=False, outbox=str(tmp_path)))
        res = teams.send("sre-geral", _problem(), _diag())
        assert res.sent is True

    def test_backend_email_chama_send_email(self, monkeypatch):
        # backend=email delega ao _send_email
        monkeypatch.setattr(teams, "get_config", lambda: _cfg_stub("email", dry_run=False))
        chamado = {}
        monkeypatch.setattr(teams, "_send_email", lambda *a, **k: chamado.setdefault("ok", True))
        teams.send("sre-geral", _problem(), _diag())
        assert chamado["ok"] is True

    def test_backend_webhook_faz_post(self, monkeypatch):
        # backend=webhook posta no Teams via httpx (dublê)
        monkeypatch.setattr(teams, "get_config", lambda: _cfg_stub("webhook", dry_run=False))
        fake = types.ModuleType("httpx")
        fake.post = lambda url, json=None, timeout=None: types.SimpleNamespace(status_code=202, text="ok")
        monkeypatch.setitem(sys.modules, "httpx", fake)
        res = teams.send("sre-geral", _problem(), _diag())
        assert res.sent is True

    def test_backend_dynatrace_workflow_roda_wf(self, monkeypatch):
        # backend=dynatrace_workflow dispara o workflow de e-mail do Dynatrace
        monkeypatch.setattr(teams, "get_config",
                            lambda: _cfg_stub("dynatrace_workflow", dry_run=False, wf_id="wid-1"))
        monkeypatch.setattr("rca_agent.tools.dynatrace_api.run_workflow", lambda wid, params: None)
        res = teams.send("sre-geral", _problem(), _diag())
        assert res.sent is True

    def test_dynatrace_workflow_sem_id_levanta(self, monkeypatch):
        # sem DT_EMAIL_WORKFLOW_ID -> erro claro
        monkeypatch.setattr(teams, "get_config",
                            lambda: _cfg_stub("dynatrace_workflow", dry_run=False, wf_id=""))
        with pytest.raises(ToolError):
            teams.send("sre-geral", _problem(), _diag())

    def test_dynatrace_workflow_subject_tem_tag(self, monkeypatch):
        # o SUBJECT_TAG do cliente entra no assunto (separa o gatilho do Power Automate por cliente)
        monkeypatch.setattr(teams, "get_config",
                            lambda: _cfg_stub("dynatrace_workflow", dry_run=False, wf_id="wid-1",
                                              subject_tag="[RCA]"))
        cap = {}
        monkeypatch.setattr("rca_agent.tools.dynatrace_api.run_workflow",
                            lambda wid, params: cap.update(params))
        teams.send("sre-geral", _problem(), _diag())
        assert cap["subject"].startswith("[RCA]")

    def test_dynatrace_workflow_body_tem_marcador(self, monkeypatch):
        # o corpo enviado ao workflow começa com o marcador HTML-safe (card em base64)
        monkeypatch.setattr(teams, "get_config",
                            lambda: _cfg_stub("dynatrace_workflow", dry_run=False, wf_id="wid-1"))
        cap = {}
        monkeypatch.setattr("rca_agent.tools.dynatrace_api.run_workflow",
                            lambda wid, params: cap.update(params))
        teams.send("sre-geral", _problem(), _diag())
        assert cap["body"].startswith("RCA-JSON-START")

    def test_status_closed_nao_entrega(self, monkeypatch):
        # GATE 1: problem com status CLOSED não é entregue
        monkeypatch.setattr(teams, "get_config", lambda: _cfg_stub("file", dry_run=False))
        prob = _problem()
        prob.status = "CLOSED"
        res = teams.send("sre-geral", prob, _diag())
        assert res.sent is False

    def test_throttle_silencia_acima_do_limite(self, monkeypatch):
        # GATE 2: já entregue >= daily_limit hoje -> silencia (não envia)
        monkeypatch.setattr(teams, "get_config", lambda: _cfg_stub("file", dry_run=False, daily_limit=3))
        monkeypatch.setattr(teams.dedupe, "count_today", lambda problem: 3)
        res = teams.send("sre-geral", _problem(), _diag())
        assert res.sent is False

    def test_entrega_real_registra_no_dedupe(self, monkeypatch, tmp_path):
        # entrega real chama dedupe.record (conta p/ o throttle diário)
        monkeypatch.setattr(teams, "get_config",
                            lambda: _cfg_stub("file", dry_run=False, outbox=str(tmp_path)))
        chamado = {}
        monkeypatch.setattr(teams.dedupe, "record", lambda problem: chamado.setdefault("ok", True))
        teams.send("sre-geral", _problem(), _diag())
        assert chamado.get("ok") is True


class TestSendEmailValidation:
    def test_config_incompleta_levanta(self):
        # _send_email exige host/from_addr/to
        with pytest.raises(ToolError):
            teams._send_email(EmailConfig(host="", from_addr="", to=[]), _problem(), _diag())


class TestEnvelopeDoPowerAutomate:
    """O contrato do corpo do e-mail com o fluxo do Power Automate.

    UM bloco base64 entre RCA-JSON-START/END, decodificando para
    {"card": {...}, "targets": [{team, channel, name}]}.

    O fluxo recorta com offset FIXO (`add(indexOf(body,'RCA-JSON-START'),14)`), entao o
    comprimento do marcador faz parte do contrato -- ha teste so para isso.
    """

    @staticmethod
    def _corpo(monkeypatch, targets=""):
        monkeypatch.setattr(teams, "get_config",
                            lambda: _cfg_stub("dynatrace_workflow", dry_run=False, wf_id="w",
                                              teams_targets=targets))
        cap = {}
        monkeypatch.setattr("rca_agent.tools.dynatrace_api.run_workflow",
                            lambda wid, params: cap.update(params))
        teams.send("sre-geral", _problem(), _diag())
        return cap["body"]

    @classmethod
    def _envelope(cls, corpo):
        """Decodifica do jeito que o fluxo decodifica -- inclusive o offset fixo de 14."""
        import base64
        import json as _json
        i = corpo.index(teams._DT_JSON_START) + 14        # o 14 do Power Automate, literal
        j = corpo.index(teams._DT_JSON_END)
        return _json.loads(base64.b64decode(corpo[i:j]).decode("utf-8"))

    def test_marcador_nao_leva_nome_de_cliente(self):
        # produto multi-cliente: o corpo do e-mail de um cliente nao pode trazer o nome de outro.
        # "RCA" e o nome do produto, nao de cliente; o que nao pode aparecer e tenant/cliente/org.
        for m in (teams._DT_JSON_START, teams._DT_JSON_END):
            baixo = m.lower()
            for cliente in ("my-org", "acme", "cliente", "tenant"):
                assert cliente not in baixo, f"{m} carrega nome de cliente"

    def test_marcador_tem_exatamente_14_caracteres(self):
        # o fluxo recorta com add(indexOf(...),14). Outro tamanho => base64 invalido, sem erro
        # que aponte a causa. Se este teste falhar, o numero no Power Automate muda junto.
        assert len(teams._DT_JSON_START) == 14

    def test_marcadores_sao_html_safe(self):
        # o corpo do e-mail e HTML: '<' viraria &lt; e quebraria o recorte
        for m in (teams._DT_JSON_START, teams._DT_JSON_END):
            assert m.replace("-", "").isalnum()

    def test_um_unico_bloco_no_corpo(self, monkeypatch):
        # o fluxo usa indexOf, que acha a PRIMEIRA ocorrencia: um segundo bloco seria ignorado
        # em silencio. Um desenho anterior (card e alvos em blocos separados) nao casava com o fluxo.
        corpo = self._corpo(monkeypatch, '[{"team": "G1", "channel": "19:a@thread.tacv2"}]')
        assert corpo.count(teams._DT_JSON_START) == 1
        assert corpo.count(teams._DT_JSON_END) == 1

    def test_corpo_e_so_o_bloco(self, monkeypatch):
        corpo = self._corpo(monkeypatch)
        assert corpo.startswith(teams._DT_JSON_START)
        assert corpo.endswith(teams._DT_JSON_END)

    def test_card_fica_aninhado_sob_card(self, monkeypatch):
        # ANTES o blob decodificado ERA o card; agora e {"card": ..., "targets": ...}
        env = self._envelope(self._corpo(monkeypatch))
        assert env["card"]["type"] == "AdaptiveCard"

    def test_targets_sempre_presente(self, monkeypatch):
        # chave estavel mesmo sem canal configurado -- ?['targets']?[0] devolve null no fluxo
        assert self._envelope(self._corpo(monkeypatch))["targets"] == []

    def test_alvo_valido_entra(self, monkeypatch):
        alvo = '[{"team": "G1", "channel": "19:abc@thread.tacv2", "name": "SRE"}]'
        env = self._envelope(self._corpo(monkeypatch, alvo))
        assert env["targets"] == [{"team": "G1", "channel": "19:abc@thread.tacv2",
                                   "name": "SRE"}]

    def test_o_que_o_fluxo_le(self, monkeypatch):
        # replica as tres expressoes do fluxo, para o teste falhar se o formato mudar
        alvo = '[{"team": "G1", "channel": "19:abc@thread.tacv2"}]'
        env = self._envelope(self._corpo(monkeypatch, alvo))
        assert env["targets"][0]["team"] == "G1"
        assert env["targets"][0]["channel"] == "19:abc@thread.tacv2"
        assert env["card"]["type"] == "AdaptiveCard"

    def test_varios_canais(self, monkeypatch):
        alvo = ('[{"team": "G1", "channel": "19:a@thread.tacv2"},'
                ' {"team": "G2", "channel": "19:b@thread.tacv2"}]')
        assert len(self._envelope(self._corpo(monkeypatch, alvo))["targets"]) == 2

    def test_json_invalido_nao_derruba_a_entrega(self, monkeypatch):
        # roteamento e acessorio: o card sai mesmo assim, e o fluxo cai no canal padrao
        env = self._envelope(self._corpo(monkeypatch, "isto nao e json"))
        assert env["targets"] == []
        assert env["card"]["type"] == "AdaptiveCard"

    def test_alvo_sem_channel_e_descartado(self, monkeypatch):
        assert self._envelope(self._corpo(monkeypatch, '[{"team": "G1"}]'))["targets"] == []

    def test_alvo_sem_team_e_descartado(self, monkeypatch):
        alvo = '[{"channel": "19:a@thread.tacv2"}]'
        assert self._envelope(self._corpo(monkeypatch, alvo))["targets"] == []

    def test_mistura_mantem_so_os_validos(self, monkeypatch):
        alvo = ('[{"team": "G1", "channel": "19:a@thread.tacv2"},'
                ' {"team": "", "channel": "19:b@thread.tacv2"}]')
        assert self._envelope(self._corpo(monkeypatch, alvo))["targets"] == [
            {"team": "G1", "channel": "19:a@thread.tacv2"}]

    def test_objeto_unico_fora_de_lista_e_tolerado(self, monkeypatch):
        # o pipeline emite lista, mas quem preenche a variavel a mao erra isso com facilidade
        alvo = '{"team": "G1", "channel": "19:a@thread.tacv2"}'
        assert self._envelope(self._corpo(monkeypatch, alvo))["targets"] == [
            {"team": "G1", "channel": "19:a@thread.tacv2"}]

# --------------------------------------------------------------------------------------------- #
# GATE 2 -- ACIONABILIDADE PELA REGUA.
#
# O requisito: "disparar no Teams somente os alertas identificados como acionamento urgente,
# seguindo a regua que ja existe". A leitura obvia de "urgente" seria CRITICO -- e a propria
# regua mostra que isso esta errado: num tenant tipico, CRITICO quase nao acontece (filtrar
# so nele DESLIGA o Teams), e na calibracao contra o ServiceNow quase todo incidente caiu em
# ERRO (docstring de `Criticidade.acionavel`).
#
# Entao o criterio e `Criticidade.acionavel` (CRITICO ou ERRO), que e a definicao da propria
# regua -- nao um limiar novo inventado aqui.
# --------------------------------------------------------------------------------------------- #


def _diag_nivel(nivel):
    """Diagnostico com veredito da regua. `nivel=None` = regua NAO AVALIOU."""
    d = _diag()
    if nivel is not None:
        d.criticidade = Criticidade(nivel=nivel, regra=3, taxa=12.5, reqs=900, erros=112)
    return d


class TestGateDeAcionabilidade:
    def _send(self, monkeypatch, diagnosis, **kw):
        """Dubla o httpx no sys.modules, como os outros testes de backend=webhook deste arquivo.
        `enviados` e a prova de entrega REAL -- `res.sent` sozinho nao distingue "nao postou"
        de "postou e marcou errado"."""
        enviados = []

        def _post(url, json=None, timeout=None):
            enviados.append(1)
            return types.SimpleNamespace(status_code=202, text="ok")

        monkeypatch.setattr(teams, "get_config", lambda: _cfg_stub("webhook", **kw))
        fake = types.ModuleType("httpx")
        fake.post = _post
        monkeypatch.setitem(sys.modules, "httpx", fake)
        res = teams.send("sre-geral", _problem(), diagnosis)
        return res, enviados

    @pytest.mark.parametrize("nivel", ["CRITICO", "ERRO"])
    def test_acionavel_ENTREGA(self, monkeypatch, nivel):
        """ERRO entra junto com CRITICO, e nao por generosidade: quase todo incidente do
        ServiceNow cai em ERRO. Sem ERRO o filtro deixaria a maioria de fora."""
        res, enviados = self._send(monkeypatch, _diag_nivel(nivel))
        assert res.sent is True and enviados == [1]

    @pytest.mark.parametrize("nivel", ["ATENCAO", "INFO"])
    def test_nao_acionavel_NAO_entrega(self, monkeypatch, nivel):
        res, enviados = self._send(monkeypatch, _diag_nivel(nivel))
        assert res.sent is False and enviados == []

    def test_regua_que_NAO_AVALIOU_entrega(self, monkeypatch):
        """FALHA ABERTA, e e a decisao mais importante deste gate. `criticidade=None` significa
        "faltou metrica de requisicao", nao "e irrelevante": na calibracao contra o ServiceNow
        houve incidente exatamente ali -- tinha correlacao e o servico nao tinha metrica.
        Fechar aqui calaria incidente real por falta de dado NOSSO."""
        res, enviados = self._send(monkeypatch, _diag_nivel(None))
        assert res.sent is True and enviados == [1]

    def test_desligado_entrega_tudo(self, monkeypatch):
        """`somente_acionavel: false` volta ao comportamento anterior. Precisa existir: este gate
        para alerta de chegar em humano, e desligar tem de ser uma linha de config, nao um
        rollback de imagem."""
        res, enviados = self._send(monkeypatch, _diag_nivel("INFO"), somente_acionavel=False)
        assert res.sent is True and enviados == [1]

    def test_o_gate_vem_ANTES_de_montar_o_card(self, monkeypatch):
        """Card que nao vai ser entregue nao precisa ser montado. O teste prova a ordem fazendo
        `build_card` EXPLODIR: se o resultado vier mesmo assim, ele nao foi chamado."""
        def _bomba(*a, **k):
            raise AssertionError("montou o card de um alerta que o gate ja tinha silenciado")

        monkeypatch.setattr(teams, "build_card", _bomba)
        res, _ = self._send(monkeypatch, _diag_nivel("INFO"))
        assert res.sent is False

    def test_silencia_tambem_em_dry_run(self, monkeypatch, caplog):
        """Em dry-run o log tem de mostrar o SILENCIAMENTO, nao o card -- senao o dry-run mente
        sobre o que a producao faria.

        A asercao NAO pode ser `res.sent is False`: o ramo de dry-run tambem devolve False, entao
        esse teste passava igual com o gate depois dele. O que distingue e QUAL log saiu."""
        with caplog.at_level(0):
            self._send(monkeypatch, _diag_nivel("INFO"), dry_run=True)
        assert "IGNORADA" in caplog.text
        assert "[DRY-RUN]" not in caplog.text, "montou e imprimiu o card de um alerta silenciado"

    def test_o_resultado_silenciado_LEVA_o_diagnostico(self, monkeypatch):
        """Silenciar e nao entregar, nao e deixar de diagnosticar. O diagnostico acompanha o
        resultado para o chamador poder gravar/encaminhar sem rediagnosticar."""
        d = _diag_nivel("INFO")
        res, _ = self._send(monkeypatch, d)
        assert res.diagnosis is d and res.teams_target == "sre-geral"

    def test_o_silenciamento_e_OBSERVAVEL(self, monkeypatch, caplog):
        """Este e o unico gate que impede um alerta de chegar a um humano. Sem registro, "nao
        chegou" fica indistinguivel de "o agente quebrou" -- e o nivel e a regra tem de estar
        la, senao ninguem consegue conferir se o filtro silenciou a coisa certa."""
        with caplog.at_level(0):
            self._send(monkeypatch, _diag_nivel("INFO"))
        assert "IGNORADA" in caplog.text and "INFO" in caplog.text
        assert "regra 3" in caplog.text

    def test_emite_EVENTO_e_nao_so_log(self, monkeypatch):
        """"Quantos alertas silenciamos, e em que nivel" e pergunta de AGREGACAO, e texto de log
        nao soma. O evento leva os campos como campos."""
        vistos = []
        monkeypatch.setattr(teams.otel, "evento", lambda nome, **kw: vistos.append((nome, kw)))
        self._send(monkeypatch, _diag_nivel("ATENCAO"))
        assert vistos and vistos[0][0] == "alerta.silenciado_pela_regua"
        assert vistos[0][1]["nivel"] == "ATENCAO"

    def test_status_fechado_ainda_ganha_do_gate_novo(self, monkeypatch):
        """O GATE 1 continua primeiro: problem que fechou na espera nao deve nem ser avaliado
        pela regua. Ordem dos gates e comportamento, nao arrumacao."""
        prob = _problem()
        prob.status = "CLOSED"
        monkeypatch.setattr(teams, "get_config", lambda: _cfg_stub("webhook"))
        res = teams.send("sre-geral", prob, _diag_nivel("CRITICO"))
        assert res.sent is False


class TestSeloComOPorque:
    """A faixa mostrava o nivel e os numeros; QUAL regra disparou e o que subiu o nivel ficavam
    so no log. Um ajuste para cima ('+1 servico sustenta jornada') que muitas vezes citava
    jornada de teste passava despercebido."""

    @staticmethod
    def _textos(diag):
        faixa = teams._faixa_criticidade(diag)
        col = faixa[0]["items"][0]["columns"][1]["items"]
        return [b["text"] for b in col]

    def test_regra_e_ajustes_aparecem(self):
        d = _diag()
        d.criticidade = Criticidade(nivel="ERRO", regra=5, taxa=2.67, reqs=600, erros=16, basal=0.1,
                                    ajustes=["+1 etapa Pagamento", "+1 servico sustenta jornada: teste-e2e, checkout"])
        porque = self._textos(d)[-1]
        assert porque.startswith("Por quê: regra 5 (≥ 100 erros/h e taxa ≥ 3× o basal)")
        assert "+1 servico sustenta jornada: teste-e2e, checkout" in porque

    def test_sem_ajuste_mostra_so_a_regra(self):
        d = _diag()
        d.criticidade = Criticidade(nivel="CRITICO", regra=1, taxa=76.9, reqs=72000, erros=55493)
        assert self._textos(d)[-1] == "Por quê: regra 1 (taxa ≥ 50% com ≥ 4.000 req/h)"

    def test_ajuste_gigante_e_cortado(self):
        d = _diag()
        d.criticidade = Criticidade(nivel="ERRO", regra=3, taxa=5, reqs=10, erros=1, ajustes=["x" * 999])
        porque = self._textos(d)[-1]
        assert porque.endswith("…") and len(porque) < 300

    def test_info_e_nao_avaliada_continuam_sem_faixa(self):
        d = _diag()
        assert teams._faixa_criticidade(d) == []
        d.criticidade = Criticidade(nivel="INFO", regra=9)
        assert teams._faixa_criticidade(d) == []

    def test_toda_regra_que_a_regua_devolve_tem_frase(self):
        """Regra nova sem frase quebra AQUI, e nao vira 'Por quê:' vazio no card."""
        import inspect
        import re
        from rca_agent import alerts
        regua = alerts.criticidade
        assert regua is not None, "a regua nao carregou no ambiente de teste"
        numeros = {int(n) for n in re.findall(r'return "\w+", (\d+)', inspect.getsource(regua.nivel_base))}
        assert numeros and numeros <= set(teams._REGRA_TEXTO), sorted(numeros - set(teams._REGRA_TEXTO))
