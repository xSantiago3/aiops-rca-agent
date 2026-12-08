"""Skill [7]: correlação com Dynatrace (spec: SKILL-dynatrace-correlation).

Usa o serviço/entidade (do INC) e a janela de tempo (das entidades) para buscar problems
relevantes no Dynatrace. Sem serviço identificável, pula graciosamente.

ONDE MEXER: como o serviço e a janela são derivados; incluir query_logs (DQL) se desejar.
"""

from __future__ import annotations  # anotações de tipo adiantadas

from datetime import datetime  # para converter strings ISO em datetime
from typing import Optional  # tipo opcional

from ..observability import get_logger  # logger
from ..state import GraphState  # tipo do estado
from ..tools import dynatrace  # tool do Dynatrace
from ..tools.base import ToolError  # erro de tool

_log = get_logger(__name__)  # logger deste módulo


def _parse_dt(value) -> Optional[datetime]:  # converte string ISO -> datetime (ou None)
    if not value:                     # vazio/None...
        return None                   # ...sem data
    try:                              # tenta interpretar
        return datetime.fromisoformat(str(value))  # ISO 8601 -> datetime
    except ValueError:                # formato inesperado...
        return None                   # ...ignora


def correlate_dynatrace(state: GraphState) -> dict:  # nó do grafo: correlaciona com Dynatrace
    ctx = state.get("incident_context", {})   # dados do INC
    ent = state.get("entities", {})           # entidades extraídas
    service = ctx.get("ci", "")               # serviço/CI afetado
    if not service:                            # sem serviço identificável...
        _log.info("dynatrace_correlation: sem serviço/CI — pulando.")  # log
        return {"audit": [{"skill": "dynatrace_correlation", "skipped": "sem serviço"}]}  # pula

    start = _parse_dt(ent.get("janela_inicio"))  # início da janela
    end = _parse_dt(ent.get("janela_fim"))       # fim da janela

    try:                                       # tenta consultar o Dynatrace
        findings = dynatrace.get_problems(service=service, start=start, end=end)  # busca problems
    except ToolError as exc:                   # falha de rede/auth...
        _log.warning("dynatrace_correlation falhou: %s", exc)  # loga
        return {"audit": [{"skill": "dynatrace_correlation", "error": str(exc)}]}  # segue sem achados

    return {                                   # patch do estado
        "dynatrace_findings": [f.model_dump(mode="json") for f in findings],  # achados
        "audit": [{"skill": "dynatrace_correlation", "count": len(findings)}],  # auditoria
    }
