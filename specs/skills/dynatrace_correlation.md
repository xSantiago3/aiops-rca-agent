---
id: SKILL-dynatrace-correlation
status: draft
owner: maintainers
depends_on: [TOOL-dynatrace]
---
## Objetivo
Correlacionar o INC com achados do Dynatrace na janela de tempo do problema.

## Interface (entrada → saída)
`correlate_dynatrace(state) -> {"dynatrace_findings": [DynatraceFinding...], "audit": [...]}`
Entrada: `incident_context` (serviço/CI, timestamps) + `entities` (janela).

## Comportamento
Deriva serviço/entidade e janela → `dynatrace.get_problems` / `query_logs` → consolida achados.

## Guardrails / erros
Janela padrão se ausente (ex.: ±2h do open). Limita volume. Sem achados → lista vazia.

## Critérios de aceite
- Achados dentro da janela e do serviço corretos.
- Cada achado tem `source_id` (rastreabilidade).

## Telemetria
Loga serviço, janela, contagem por `kind`.
