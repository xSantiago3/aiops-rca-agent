"""Skill [8]: recuperação de INCs históricos semelhantes (spec: SKILL-historical-retrieval).

Busca semântica no índice 'historical_incidents' (INCs resolvidos). Devolve os mais parecidos
com suas resoluções, para sugerir ações que já funcionaram.

ONDE MEXER: montagem da query e quantos históricos trazer (top).
"""

from __future__ import annotations  # anotações de tipo adiantadas

from ..observability import get_logger  # logger
from ..state import GraphState  # tipo do estado
from ..tools.base import ToolError  # erro de tool
from ..tools.vector_search import VectorSearch  # busca vetorial (RAG)

_log = get_logger(__name__)  # logger deste módulo
_TOP = 5  # quantos históricos trazer


def retrieve_historical(state: GraphState) -> dict:  # nó do grafo: acha INCs parecidos
    ctx = state.get("incident_context", {})  # dados do INC
    query = f"{ctx.get('short_description', '')} {ctx.get('description', '')}".strip()  # texto de busca
    if not query:                            # sem texto para buscar...
        return {"audit": [{"skill": "historical_retrieval", "skipped": "sem texto"}]}  # pula

    try:                                     # tenta a busca
        results = VectorSearch("historical_incidents").search(query, top=_TOP)  # busca semântica
    except ToolError as exc:                 # falha no índice/serviço...
        _log.warning("historical_retrieval falhou: %s", exc)  # loga
        return {"audit": [{"skill": "historical_retrieval", "error": str(exc)}]}  # segue sem históricos

    similar = [                              # mapeia os resultados para o formato do estado
        {
            "number": r.get("number", ""),                       # número do INC
            "short_description": r.get("short_description", ""),  # título
            "resolution_notes": r.get("resolution_notes", ""),   # como foi resolvido
            "score": float(r.get("@search.score", 0.0)),         # relevância
        }
        for r in results
    ]
    _log.info("historical_retrieval: %d INCs semelhantes.", len(similar))  # log
    return {                                 # patch do estado
        "similar_incidents": similar,        # INCs parecidos
        "audit": [{"skill": "historical_retrieval", "count": len(similar)}],  # auditoria
    }
