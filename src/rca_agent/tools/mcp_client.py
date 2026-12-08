"""Cliente MCP GENÉRICO e config-driven (spec: TOOL-mcp-client).

Não conhece ServiceNow nem Dynatrace — só o protocolo MCP + a config (mcp.yaml + .env).
Suporta três transportes: http (streamable), sse e stdio. Expõe interface SÍNCRONA
(envolvendo o async internamente). Portável: trocar de projeto = trocar mcp.yaml + .env.

ONDE MEXER: para trocar transporte/URL/token, edite config/mcp.yaml e o .env, NÃO aqui.
"""

from __future__ import annotations  # anotações de tipo adiantadas

import asyncio  # para rodar o cliente async a partir de contexto síncrono
import json  # para interpretar conteúdo textual em JSON quando aplicável
from typing import Any  # tipos genéricos

from .base import ToolError  # erro padrão de tool


class MCPClient:  # cliente genérico para conversar com um MCP server
    def __init__(  # construtor com os parâmetros de conexão
        self,
        *,
        transport: str = "http",     # http | sse | stdio
        url: str = "",               # URL (http/sse)
        token: str = "",             # token de autenticação (opcional)
        command: str = "",           # comando (stdio)
        args: list[str] | None = None,  # argumentos do comando (stdio)
        timeout_s: float = 30.0,     # timeout
    ) -> None:
        self.transport = transport   # guarda o transporte
        self.url = url.rstrip("/") if url else ""  # URL sem barra final
        self._token = token          # token (segredo)
        self.command = command       # comando (stdio)
        self.args = args or []       # args (stdio)
        self.timeout_s = timeout_s   # timeout
        # Validação básica por transporte:
        if transport in ("http", "sse") and not self.url:  # http/sse precisam de URL
            raise ToolError(f"MCP transport '{transport}' exige URL (verifique o .env).")
        if transport == "stdio" and not self.command:      # stdio precisa de comando
            raise ToolError("MCP transport 'stdio' exige 'command' (verifique o mcp.yaml).")

    @classmethod
    def from_config(cls, server_name: str) -> "MCPClient":  # monta o cliente a partir do mcp.yaml
        from ..config import get_config  # import preguiçoso (evita ciclo)

        sc = get_config().get_mcp(server_name)  # config do servidor MCP
        return cls(                              # cria o cliente com os dados resolvidos
            transport=sc.transport, url=sc.url(), token=sc.token(),
            command=sc.command, args=sc.args,
        )

    def _headers(self) -> dict[str, str] | None:  # cabeçalhos HTTP (com Authorization se houver token)
        return {"Authorization": f"Bearer {self._token}"} if self._token else None

    async def _run(self, coro_fn):  # abre a sessão MCP no transporte certo e executa coro_fn
        from mcp import ClientSession  # SDK MCP (import preguiçoso)

        if self.transport == "http":  # transporte HTTP streamable (padrão moderno)
            from mcp.client.streamable_http import streamablehttp_client
            async with streamablehttp_client(self.url, headers=self._headers()) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await session.initialize()          # handshake
                    return await coro_fn(session)       # executa a operação
        elif self.transport == "sse":  # transporte SSE (comum em servers MCP existentes)
            from mcp.client.sse import sse_client
            async with sse_client(self.url, headers=self._headers()) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    return await coro_fn(session)
        else:  # transporte stdio (servidor MCP local iniciado por um comando)
            from mcp.client.stdio import StdioServerParameters, stdio_client
            params = StdioServerParameters(command=self.command, args=self.args)  # comando do server
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    return await coro_fn(session)

    def _sync(self, coro_fn) -> Any:  # roda a corotina de forma síncrona
        try:                                  # tenta executar
            return asyncio.run(self._run(coro_fn))  # cria loop, roda e fecha
        except ToolError:                     # erros nossos passam adiante
            raise
        except Exception as exc:              # qualquer falha (rede/auth/protocolo)...
            raise ToolError(f"Falha MCP ({self.transport} {self.url or self.command}): {exc}") from exc

    def list_tools(self) -> list[dict[str, Any]]:  # lista as tools expostas pelo server
        """Lista as tools expostas pelo MCP server (útil para o healthcheck descobrir os nomes)."""
        async def _op(session):               # operação async: listar tools
            res = await session.list_tools()   # chama list_tools
            return [{"name": t.name, "description": t.description} for t in res.tools]  # simplifica
        return self._sync(_op)                 # roda de forma síncrona

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:  # invoca uma tool
        """Invoca uma tool MCP por nome e retorna o resultado estruturado (dict)."""
        async def _op(session):                # operação async: chamar a tool
            return await session.call_tool(name, arguments)  # executa a tool
        result = self._sync(_op)               # roda de forma síncrona
        return _extract_result(result)         # normaliza o retorno para dict

    def health(self) -> bool:  # verifica se o server responde
        try:                    # tenta listar as tools
            self.list_tools()   # se conseguir...
            return True         # ...está saudável
        except Exception:       # qualquer falha...
            return False        # ...considera indisponível


def _extract_result(result: Any) -> dict[str, Any]:  # extrai um dict do CallToolResult do MCP
    structured = getattr(result, "structuredContent", None)  # 1) conteúdo estruturado, se houver
    if isinstance(structured, dict):          # se veio um dict estruturado...
        return structured                     # ...usa direto

    texts: list[str] = []                     # 2) senão, junta os blocos de texto
    for block in getattr(result, "content", []) or []:  # percorre os blocos
        text = getattr(block, "text", None)   # pega o texto (TextContent)
        if text:                              # se houver...
            texts.append(text)                # acumula
    joined = "\n".join(texts)                 # junta tudo
    try:                                      # tenta interpretar como JSON
        parsed = json.loads(joined)           # texto -> objeto
        return parsed if isinstance(parsed, dict) else {"result": parsed}  # normaliza
    except json.JSONDecodeError:              # se não for JSON...
        return {"text": joined}               # ...devolve texto cru
