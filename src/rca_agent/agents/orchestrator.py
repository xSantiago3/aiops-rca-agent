"""Orquestração — monta o StateGraph principal (spec: AGENT-orchestrator).

Fia as skills (nós) na ordem do pipeline. LangGraph é importado aqui (não no __init__),
para não impor a dependência a quem só usa config/safety.

ONDE MEXER: para mudar a ORDEM das etapas, ou adicionar/remover um nó, edite este arquivo.
"""

from __future__ import annotations  # anotações de tipo adiantadas

from ..skills.diagnosis_synthesis import synthesize_diagnosis  # nó [9] síntese
from ..skills.dynatrace_correlation import correlate_dynatrace  # nó [7] Dynatrace
from ..skills.entity_extraction import extract_entities  # nó [2] entidades
from ..skills.historical_retrieval import retrieve_historical  # nó [8] históricos
from ..skills.table_selection import select_tables  # nó [3] seleção de tabelas
from ..skills.text_to_sql import text_to_sql  # nó [4] text-to-SQL
from ..state import GraphState  # tipo do estado que trafega no grafo


def build_graph():  # compila e devolve o grafo pronto para uso
    """Compila o grafo do agente. Retorna um app LangGraph pronto para .invoke(state)."""
    from langgraph.graph import END, START, StateGraph  # import preguiçoso do LangGraph

    g = StateGraph(GraphState)  # cria o grafo tipado pelo estado
    g.add_node("entity_extraction", extract_entities)        # registra o nó [2]
    g.add_node("table_selection", select_tables)             # registra o nó [3]
    g.add_node("text_to_sql", text_to_sql)                   # registra o nó [4]
    g.add_node("dynatrace_correlation", correlate_dynatrace)  # registra o nó [7]
    g.add_node("historical_retrieval", retrieve_historical)  # registra o nó [8]
    g.add_node("diagnosis_synthesis", synthesize_diagnosis)  # registra o nó [9]

    g.add_edge(START, "entity_extraction")                   # início -> extrair entidades
    g.add_edge("entity_extraction", "table_selection")       # entidades -> selecionar tabelas
    g.add_edge("table_selection", "text_to_sql")             # tabelas -> gerar/executar SQL
    g.add_edge("text_to_sql", "dynatrace_correlation")       # SQL -> correlacionar Dynatrace
    g.add_edge("dynatrace_correlation", "historical_retrieval")  # Dynatrace -> históricos
    g.add_edge("historical_retrieval", "diagnosis_synthesis")    # históricos -> diagnóstico
    g.add_edge("diagnosis_synthesis", END)                   # diagnóstico -> fim
    # NOTA: write-back (tool servicenow) é chamado após o grafo, sob kill-switch/threshold.
    return g.compile()  # compila o grafo e devolve o app executável
