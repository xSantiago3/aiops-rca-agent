"""Teste do laço de reparo do sub-agente text-to-SQL (spec: AGENT-sql-subagent).

Usa generate_fn injetado (sem LLM) e um sql_executor.run_query dublê (sem banco).

ONDE MEXER: ao mudar o laço/tentativas em agents/sql_subagent.py, ajuste aqui.
"""

from __future__ import annotations  # anotações de tipo adiantadas

from rca_agent.agents import sql_subagent  # módulo sob teste
from rca_agent.models import QueryResult  # resultado simulado
from rca_agent.safety import SqlGuardrailError  # erro que dispara o reparo


def test_repara_sql_invalido_e_depois_executa(monkeypatch):  # 1ª tentativa falha, 2ª funciona
    def fake_run_query(sql, *, datasource_name="app_core"):  # dublê do executor
        if "GOOD" not in sql:                        # SQL "ruim" (sem GOOD)...
            raise SqlGuardrailError("SQL inválido")   # ...é rejeitado (dispara reparo)
        return QueryResult(columns=["id"], rows=[{"id": 1}])  # SQL "bom" retorna resultado

    monkeypatch.setattr(sql_subagent.sql_executor, "run_query", fake_run_query)  # injeta o dublê

    seq = iter(["BAD select", "GOOD select id from propostas.PROPOSTA"])  # 1º ruim, 2º bom
    def gen(snippet, entities_json, feedback):  # gerador injetado (sem LLM)
        return next(seq)                         # devolve o próximo SQL da sequência

    sql, result = sql_subagent.run_sql_agent(  # roda o laço
        retrieved_schema=[{"schema": "propostas", "name": "PROPOSTA"}],  # tabela selecionada
        entities={"proposta_numero": "123"},                            # entidades
        generate_fn=gen,                                                # gerador de teste
    )
    assert "GOOD" in sql                 # terminou com o SQL bom
    assert result.rows == [{"id": 1}]    # e trouxe o resultado


def test_desiste_apos_tentativas(monkeypatch):  # se nunca gera SQL válido, desiste com erro
    from rca_agent.tools.base import ToolError  # erro esperado ao esgotar tentativas

    def always_fail(sql, *, datasource_name="app_core"):  # dublê sempre inválido
        raise SqlGuardrailError("sempre inválido")

    monkeypatch.setattr(sql_subagent.sql_executor, "run_query", always_fail)  # injeta o dublê

    def gen(snippet, entities_json, feedback):  # gerador que nunca acerta
        return "BAD select"

    try:                                    # espera-se ToolError após MAX_REPAIR_ATTEMPTS
        sql_subagent.run_sql_agent([{"schema": "propostas", "name": "PROPOSTA"}], {}, generate_fn=gen)
        assert False, "deveria ter falhado"  # não deveria chegar aqui
    except ToolError:                       # falhou como esperado
        pass
