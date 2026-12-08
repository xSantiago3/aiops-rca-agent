"""Testes do write-back com DRY-RUN (spec: WRITEBACK-dispatch). Puros — sem acesso externo.

ONDE MEXER: ao mudar RECORD_TABLES ou o formato do work note, atualize aqui.
"""

from __future__ import annotations  # anotações de tipo adiantadas

from rca_agent import writeback  # módulo sob teste
from rca_agent.models import Diagnosis, Evidence  # schemas usados nos testes


def test_resolve_record_por_prefixo():  # o prefixo do número define tipo/tabela
    assert writeback.resolve_record("INC0012345") == ("INC", "incident")        # incidente
    assert writeback.resolve_record("CHG0009999") == ("CHG", "change_request")  # mudança
    assert writeback.resolve_record("PRB0001") == ("PRB", "problem")            # problema


def test_resolve_record_desconhecido_assume_incident():  # prefixo estranho → fallback seguro
    assert writeback.resolve_record("XYZ123") == ("INC", "incident")


def test_format_work_note_contem_diagnostico_e_evidencia():  # o texto reúne diagnóstico + evidências
    diag = Diagnosis(
        hypothesis="Timeout na fila de pagamentos",
        confidence=0.82,
        evidence=[Evidence(source="dynatrace", ref="P-123", summary="picos de latência")],
        recommended_actions=["Reprocessar a proposta"],
    )
    note = writeback.format_work_note(diag, executed_sql="SELECT 1")
    assert "Timeout na fila de pagamentos" in note   # hipótese presente
    assert "[dynatrace]" in note                     # fonte da evidência citada
    assert "Reprocessar a proposta" in note          # ação recomendada
    assert "SELECT 1" in note                        # SQL executado (rastreabilidade)


def test_dispatch_dry_run_nao_grava():  # DRY-RUN: não grava, só marca como preview
    plan = writeback.build_plan("INC0001", "conteúdo")            # monta o plano
    out = writeback.dispatch(plan, dry_run=True, enabled=True)    # dry-run ligado
    assert out.dry_run is True and out.executed is False          # simulou, não gravou
    assert out.table == "incident" and out.field == "work_notes"  # onde escreveria


def test_dispatch_killswitch_nao_grava():  # kill-switch off: não grava e informa o motivo
    plan = writeback.build_plan("INC0002", "conteúdo")
    out = writeback.dispatch(plan, dry_run=False, enabled=False)
    assert out.executed is False and "kill-switch" in out.skipped_reason


def test_dispatch_execucao_real_chama_servicenow(monkeypatch):  # sem dry-run e com kill-switch on -> grava
    chamadas = {}                                    # registra a chamada feita
    from rca_agent.tools import servicenow       # módulo cujo add_work_note será substituído

    def fake_add(number, note, *, field="work_notes", table="incident"):  # dublê de escrita
        chamadas.update(number=number, field=field, table=table)          # guarda os argumentos
        return True

    monkeypatch.setattr(servicenow, "add_work_note", fake_add)  # substitui a escrita real
    plan = writeback.build_plan("CHG0003", "conteúdo")          # registro do tipo CHG
    out = writeback.dispatch(plan, dry_run=False, enabled=True)  # execução real
    assert out.executed is True                                  # marcou como gravado
    assert chamadas == {"number": "CHG0003", "field": "work_notes", "table": "change_request"}  # onde gravou
