---
id: AGENT-orchestrator
status: draft
owner: maintainers
depends_on: [SKILL-entity-extraction, SKILL-table-selection, SKILL-text-to-sql,
             SKILL-dynatrace-correlation, SKILL-historical-retrieval, SKILL-diagnosis-synthesis]
---
## Objetivo
Montar o StateGraph que orquestra o pipeline de enriquecimento (todos os INCs).

## Interface (entrada → saída)
`build_graph() -> CompiledGraph`. Invocação: `.invoke({"incident_context": {...}})` → estado final com `diagnosis`.

## Comportamento
Ordem: entity_extraction → table_selection → text_to_sql → dynatrace_correlation → historical_retrieval → diagnosis_synthesis → END. Write-back ocorre após o grafo, sob kill-switch/threshold.

## Guardrails / erros
Nó com erro registra em `audit` e define `status`; o grafo não trava o ticket.

## Critérios de aceite
- Grafo compila e expõe todos os nós.
- Estado final contém `diagnosis` e `audit`.

## Telemetria
Trace LangSmith por nó (latência, tokens).
