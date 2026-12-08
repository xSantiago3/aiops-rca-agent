---
id: TOOL-vector-search
status: draft
owner: maintainers
depends_on: [CONFIG-loader]
---
## Objetivo
Busca semântica (RAG) com backend e modo de embedding **configuráveis** (rag.yaml).

## Interface (entrada → saída)
- `VectorSearch(index_name).search(query, top) -> list[dict]`
- `ingest_all()` (Makefile: `make ingest`)

## Comportamento
- Backend: `azure_ai_search` | `pgvector` (de `vector_store.backend`).
- `embedded_mode=compute_at_ingest`: embeda `text_fields` no ingest e a query na busca.
- `embedded_mode=precomputed`: usa `precomputed_vector_column`, não reembeda.
- `source=catalog` gera docs do `catalog.yaml`; `source=servicenow_resolved` puxa INCs resolvidos.

## Guardrails / erros
Índice inexistente em `rag.yaml` → `ToolError`. Nenhum nome de índice/campo hardcoded.

## Critérios de aceite
- Onboard de nova base só editando `rag.yaml`/`catalog.yaml` (plug-and-play).
- Respeita `vector_field` e `embedded_mode` por índice.

## Telemetria
Loga índice, backend, modo e latência da busca.
