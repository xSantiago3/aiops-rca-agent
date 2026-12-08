---
id: TOOL-dynatrace
status: draft
owner: maintainers
depends_on: [TOOL-mcp-client]
---
## Objetivo
Buscar problems/logs/events do Dynatrace por janela de tempo + serviço/entidade, via MCP.

## Interface (entrada → saída)
- `get_problems(service, start, end) -> list[DynatraceFinding]`
- `query_logs(dql, start, end) -> list[DynatraceFinding]`

## Comportamento
`MCPClient(base_url=DYNATRACE_MCP_URL, auth_token=DYNATRACE_API_TOKEN)`. Traduz a resposta para `DynatraceFinding` (kind, title, detail, ts, source_id).

## Guardrails / erros
Janela de tempo obrigatória; limitar volume de logs. Falhas → `ToolError`.

## Critérios de aceite
- Filtra pela janela derivada do INC.
- Retorna lista tipada de `DynatraceFinding` (vazia se nada correlato).

## Telemetria
Loga serviço, janela e contagem de achados.
