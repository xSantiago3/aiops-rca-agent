"""Tool Dynatrace via MCP (spec: TOOL-dynatrace).

Correlaciona o incidente com logs/problems por janela de tempo + serviço/entidade. Conexão e
NOMES das tools vêm de config/mcp.yaml (seção servers.dynatrace) — nada hardcoded.

ONDE MEXER: ajuste transporte/URL/token e os nomes das tools em config/mcp.yaml.
"""

from __future__ import annotations  # anotações de tipo adiantadas

from datetime import datetime  # tipo de data/hora (janela de busca)
from typing import Any, Optional  # tipos

from ..config import get_config  # config (mcp.yaml + segredos)
from ..models import DynatraceFinding  # formato de saída
from .base import ToolError  # erro padrão de tool
from .mcp_client import MCPClient  # cliente MCP genérico


def _client() -> MCPClient:  # monta o cliente MCP do Dynatrace a partir do mcp.yaml
    return MCPClient.from_config("dynatrace")


def _tool(logical: str) -> str:  # traduz nome lógico -> nome real da tool (via mcp.yaml)
    return get_config().get_mcp("dynatrace").tool(logical)


def _iso(dt: Optional[datetime]) -> Optional[str]:  # converte datetime -> ISO 8601 (ou None)
    return dt.isoformat() if dt else None  # formato que a API entende


def _to_findings(raw: dict[str, Any], kind: str) -> list[DynatraceFinding]:  # mapeia resposta -> modelos
    items = raw.get("results") or raw.get("problems") or raw.get("records") or []  # aceita vários campos
    out: list[DynatraceFinding] = []   # acumula
    for it in items:                   # para cada item retornado...
        out.append(                    # ...mapeia para DynatraceFinding
            DynatraceFinding(
                kind=kind,             # problem | log | event
                title=str(it.get("title") or it.get("message") or it.get("displayName") or ""),  # título
                detail=str(it.get("detail") or it.get("content") or ""),  # detalhe
                source_id=str(it.get("problemId") or it.get("id") or ""),  # id de origem
            )
        )
    return out                         # devolve a lista


def get_problems(  # busca "problems" do Dynatrace para um serviço/janela
    *, service: str, start: Optional[datetime] = None, end: Optional[datetime] = None
) -> list[DynatraceFinding]:
    raw = _client().call_tool(         # chama a tool MCP de problems mapeada
        _tool("get_problems"),
        {"service": service, "from": _iso(start), "to": _iso(end)},  # filtro por serviço/janela
    )
    return _to_findings(raw, "problem")  # mapeia -> DynatraceFinding


def query_logs(  # consulta logs (via Davis DQL) para um serviço/janela
    *, dql: str, start: Optional[datetime] = None, end: Optional[datetime] = None
) -> list[DynatraceFinding]:
    raw = _client().call_tool(         # chama a tool MCP de logs mapeada
        _tool("query_logs"),
        {"query": dql, "from": _iso(start), "to": _iso(end)},  # DQL + janela
    )
    return _to_findings(raw, "log")    # mapeia -> DynatraceFinding


def health() -> bool:  # verifica se o MCP do Dynatrace responde
    try:                        # tenta checar
        return _client().health()  # delega ao MCPClient
    except ToolError:           # se nem montou o cliente...
        return False            # ...indisponível
