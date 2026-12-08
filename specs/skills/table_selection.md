---
id: SKILL-table-selection
status: draft
owner: maintainers
depends_on: [TOOL-vector-search, CONFIG-loader]
---
## Objetivo
Selecionar as tabelas/colunas relevantes para o INC via RAG (índice `tables_catalog`).

## Interface (entrada → saída)
`select_tables(state) -> {"retrieved_schema": [RetrievedTable...], "audit": [...]}`
Entrada: `incident_context` + `entities`.

## Comportamento
Monta query com contexto+entidades → `VectorSearch("tables_catalog").search` → resolve para tabelas do catálogo.

## Guardrails / erros
Só retorna tabelas `searchable=true`. Se nada relevante, devolve lista vazia (não inventa).

## Critérios de aceite
- Recall das tabelas esperadas no golden-set ≥ meta definida (Semana 4).
- Nunca retorna tabela fora do catálogo.

## Telemetria
Loga nº de tabelas e scores.
