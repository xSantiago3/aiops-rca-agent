---
id: TOOL-servicenow
status: draft
owner: maintainers
depends_on: [TOOL-mcp-client]
---
## Objetivo
Ler INCs e escrever work notes no ServiceNow, via MCP, com config no `.env`.

## Interface (entrada → saída)
- `get_incident(number: str) -> IncidentContext`
- `add_work_note(number: str, note: str) -> bool`  (write-back)
- `search_resolved_incidents(query: str, top: int) -> list[SimilarIncident]`

## Comportamento
Usa `MCPClient(base_url=SERVICENOW_MCP_URL, auth_token=SERVICENOW_AUTH_TOKEN)`. Mapeia a resposta MCP para os modelos.

## Guardrails / erros
`add_work_note` só é chamado após `safety.write_back_allowed(...)`. Falhas de rede/auth → `ToolError`.

## Critérios de aceite
- `get_incident` devolve `IncidentContext` com `number` preenchido.
- `add_work_note` não é chamado quando kill-switch off ou confiança < threshold.
- Erros de auth/rede viram `ToolError` (não silenciam).

## Telemetria
Loga número do INC (sem PII), latência e sucesso/erro; token ofuscado (`base.redact`).
