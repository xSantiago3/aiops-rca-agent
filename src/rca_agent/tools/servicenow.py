"""Tool ServiceNow via MCP (spec: TOOL-servicenow).

Funções tipadas usadas pelas skills/writeback. Conexão e NOMES das tools vêm de config/mcp.yaml
(seção servers.servicenow) — nada hardcoded.

ONDE MEXER: ajuste transporte/URL/token e os nomes das tools em config/mcp.yaml.
"""

from __future__ import annotations  # anotações de tipo adiantadas

from typing import Any  # tipo genérico

from ..config import get_config  # config (mcp.yaml + segredos)
from ..models import IncidentContext, SimilarIncident  # formatos de entrada/saída
from .base import ToolError  # erro padrão de tool
from .mcp_client import MCPClient  # cliente MCP genérico


def _client() -> MCPClient:  # monta o cliente MCP do ServiceNow a partir do mcp.yaml
    return MCPClient.from_config("servicenow")


def _tool(logical: str) -> str:  # traduz nome lógico -> nome real da tool (via mcp.yaml)
    return get_config().get_mcp("servicenow").tool(logical)


def _get(d: dict[str, Any], *keys: str, default: str = "") -> str:  # pega a 1ª chave existente
    for k in keys:                     # tenta cada nome de campo possível
        if k in d and d[k] is not None:  # se existir e não for nulo...
            return str(d[k])           # ...devolve como string
    return default                     # senão, valor padrão


def get_incident(number: str) -> IncidentContext:  # lê um INC pelo número
    """Lê um INC pelo número e devolve o contexto normalizado."""
    raw = _client().call_tool(_tool("get_incident"), {"number": number})  # chama a tool MCP mapeada
    rec = raw.get("record", raw)       # alguns servers embrulham em {"record": {...}}
    return IncidentContext(            # mapeia os campos do ServiceNow para o nosso modelo
        number=_get(rec, "number", default=number),           # número
        short_description=_get(rec, "short_description"),      # título
        description=_get(rec, "description"),                  # descrição
        category=_get(rec, "category"),                        # categoria
        ci=_get(rec, "cmdb_ci", "ci", "business_service"),     # serviço/CI afetado
    )


def add_work_note(number: str, note: str, *, field: str = "work_notes", table: str = "incident") -> bool:
    """Escreve um work note (write-back). NÃO chame direto: use writeback.dispatch (respeita dry-run)."""
    _client().call_tool(               # chama a tool MCP de escrita mapeada
        _tool("add_work_note"),
        {"table": table, "number": number, "field": field, "value": note},  # onde e o quê
    )
    return True                        # se não lançou exceção, considerou-se sucesso


def search_resolved_incidents(query: str, top: int = 5) -> list[SimilarIncident]:  # busca INCs resolvidos
    """Busca INCs resolvidos semelhantes (para semear/consultar o índice de históricos)."""
    raw = _client().call_tool(         # chama a tool MCP de busca mapeada
        _tool("search_incidents"),
        {"query": query, "state": "resolved", "limit": top},  # filtro por resolvidos
    )
    items = raw.get("results") or raw.get("records") or []    # aceita nomes diferentes de campo
    out: list[SimilarIncident] = []    # acumula os resultados mapeados
    for it in items:                   # para cada registro retornado...
        out.append(                    # ...mapeia para SimilarIncident
            SimilarIncident(
                number=_get(it, "number"),                     # número do INC
                short_description=_get(it, "short_description"),  # título
                resolution_notes=_get(it, "close_notes", "resolution_notes"),  # como resolveu
                score=float(it.get("score", 0.0)) if isinstance(it, dict) else 0.0,  # relevância
            )
        )
    return out                         # devolve a lista


def health() -> bool:  # verifica se o MCP do ServiceNow responde
    try:                       # tenta checar o cliente
        return _client().health()  # delega ao MCPClient
    except ToolError:          # se nem montou o cliente...
        return False           # ...indisponível
