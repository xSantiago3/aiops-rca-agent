"""Skill [4]: text-to-SQL (spec: SKILL-text-to-sql).

Delega ao sub-agente run_sql_agent (gerar -> validar -> reparar -> executar) e coloca o
resultado no estado. Se falhar após as tentativas, registra o erro sem derrubar o fluxo.

ONDE MEXER: a lógica de reparo fica no agents/sql_subagent.py; aqui é só a ligação + erro.
"""

from __future__ import annotations  # anotações de tipo adiantadas

from ..agents.sql_subagent import run_sql_agent  # o sub-agente (laço de SQL)
from ..observability import get_logger  # logger
from ..state import GraphState  # tipo do estado
from ..tools.base import ToolError  # erro de execução

_log = get_logger(__name__)  # logger deste módulo


def text_to_sql(state: GraphState) -> dict:  # nó do grafo: gera e executa o SQL
    schema = state.get("retrieved_schema", [])  # tabelas selecionadas pela skill anterior
    entities = state.get("entities", {})        # entidades extraídas
    if not schema:                               # sem tabelas relevantes...
        _log.info("text_to_sql: nenhuma tabela selecionada — pulando consulta.")  # log
        return {"audit": [{"skill": "text_to_sql", "skipped": "sem tabelas"}]}  # nada a consultar

    try:                                         # tenta gerar+executar
        sql, result = run_sql_agent(schema, entities)  # roda o sub-agente
    except ToolError as exc:                     # se esgotou tentativas / erro de banco...
        _log.warning("text_to_sql falhou: %s", exc)  # loga o erro
        return {"audit": [{"skill": "text_to_sql", "error": str(exc)}]}  # segue sem resultado

    return {                                     # patch do estado
        "generated_sql": sql,                    # SQL efetivamente executado
        "query_results": result.model_dump(),    # resultado da consulta
        "audit": [{"skill": "text_to_sql", "rows": len(result.rows)}],  # auditoria
    }
