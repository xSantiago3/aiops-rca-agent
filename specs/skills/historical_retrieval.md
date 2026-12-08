---
id: SKILL-historical-retrieval
status: draft
owner: maintainers
depends_on: [TOOL-vector-search, TOOL-servicenow]
---
## Objetivo
Recuperar INCs resolvidos semelhantes (para sugerir ações que já funcionaram).

## Interface (entrada → saída)
`retrieve_historical(state) -> {"similar_incidents": [SimilarIncident...], "audit": [...]}`
Entrada: `incident_context` + `entities`.

## Comportamento
Busca no índice `historical_incidents` (semeado com INCs resolvidos do ServiceNow) → top-K semelhantes com resolução.

## Guardrails / erros
Só INCs resolvidos. Score mínimo para evitar ruído.

## Critérios de aceite
- Retorna INCs com `resolution_notes` preenchidas.
- Ordenado por relevância; respeita top-K.

## Telemetria
Loga nº de similares e scores.
