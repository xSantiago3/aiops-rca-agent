---
id: AGENT-sql-subagent
status: draft
owner: maintainers
depends_on: [PROMPT-text-to-sql, SAFETY-guardrails, TOOL-sql-executor]
---
## Objetivo
Sub-agente (subgraph) que gera, valida, repara e executa SQL read-only.

## Interface (entrada → saída)
`build_sql_subagent() -> CompiledGraph`. Entrada: schema selecionado + entidades → saída: `generated_sql` + `query_results`.

## Comportamento
`generate` → `validate` (safety) → se inválido `repair` (até `MAX_REPAIR_ATTEMPTS=3`) → `execute`. Sem gate humano.

## Guardrails / erros
Só executa após validação. Esgotou tentativas → falha limpa (`status=error`), sem executar.

## Critérios de aceite
- SQL inválido é reparado ou barrado; nunca executado fora do padrão.
- Máximo de tentativas respeitado.

## Telemetria
Loga tentativas, motivo de reparo, validade final.
