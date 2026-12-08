"""Skill [3]: seleção de tabelas relevantes via RAG (spec: SKILL-table-selection).

Consulta o índice 'tables_catalog' (gerado do catalog.yaml) com o contexto do INC + entidades
e devolve as tabelas mais relevantes para o text-to-SQL.

ONDE MEXER: como a query de busca é montada e quantas tabelas retornar (top).
"""

from __future__ import annotations  # anotações de tipo adiantadas

from ..observability import get_logger  # logger
from ..state import GraphState  # tipo do estado
from ..tools.vector_search import VectorSearch  # busca vetorial (RAG)

_log = get_logger(__name__)  # logger deste módulo
_TOP = 5  # quantas tabelas trazer da busca


def select_tables(state: GraphState) -> dict:  # nó do grafo: escolhe tabelas via RAG
    ctx = state.get("incident_context", {})    # dados do INC
    ent = state.get("entities", {})            # entidades extraídas
    # Monta a query de busca juntando o texto do INC com as entidades relevantes.
    query = " ".join(                          # concatena as partes não vazias
        str(x) for x in [
            ctx.get("short_description", ""),  # título
            ctx.get("description", ""),        # descrição
            ent.get("produto", ""),            # produto
            ent.get("error_signature", ""),    # assinatura de erro
        ] if x
    )
    results = VectorSearch("tables_catalog").search(query, top=_TOP)  # busca semântica
    retrieved = [                              # mapeia os resultados para o formato do estado
        {
            "datasource": r.get("datasource", ""),          # datasource
            "schema": r.get("schema", ""),                  # schema
            "name": r.get("table", r.get("name", "")),      # nome da tabela
            "score": float(r.get("@search.score", 0.0)),    # relevância da busca
        }
        for r in results
    ]
    _log.info("table_selection: %d tabelas selecionadas.", len(retrieved))  # log
    return {                                    # patch do estado
        "retrieved_schema": retrieved,          # tabelas relevantes
        "audit": [{"skill": "table_selection", "count": len(retrieved)}],  # auditoria
    }
