# Specs — Visão geral e matriz de rastreabilidade

Metodologia **spec-driven**: nenhuma `tool`/`skill`/`agent`/`prompt` é implementada sem uma spec aqui. A spec é a **fonte da verdade**; código e testes derivam dela. Cada spec tem um **ID** e é rastreável até o código e o teste.

## Template de spec

```markdown
---
id: SKILL-text-to-sql            # TOOL-*, SKILL-*, AGENT-*, PROMPT-*, CONFIG-*, ...
status: draft | approved | built
owner: maintainers
depends_on: [TOOL-sql-executor, PROMPT-text-to-sql]
---
## Objetivo
## Interface (entrada → saída)   # schemas Pydantic; campos do state
## Comportamento                 # passos, ramos, retries
## Guardrails / erros            # o que rejeita, como trata falha
## Critérios de aceite           # lista testável (vira os testes)
## Telemetria                    # o que loga/traceia
```

## Matriz de rastreabilidade

| Spec ID | Spec (arquivo) | Código | Teste | Status |
|---|---|---|---|---|
| CONFIG-loader | (inline abaixo) | `src/rca_agent/config.py` | `tests/unit/test_config.py` | built |
| SAFETY-guardrails | (inline abaixo) | `src/rca_agent/safety.py` | `tests/unit/test_safety.py` | built |
| MODELS-core | (inline abaixo) | `src/rca_agent/models.py` | — | built |
| WRITEBACK-dispatch | (inline abaixo) | `src/rca_agent/writeback.py` | `tests/unit/test_writeback.py` | built |
| RUNNER-run-agent | (inline abaixo) | `src/rca_agent/runner.py` | — | built |
| CLI-run | (inline abaixo) | `src/rca_agent/cli.py` | — | built |
| TOOL-mcp-client | `tools/` | `tools/mcp_client.py` | — | built |
| TOOL-servicenow | `specs/tools/servicenow.md` | `tools/servicenow.py` | — | built |
| TOOL-dynatrace | `specs/tools/dynatrace.md` | `tools/dynatrace.py` | — | built |
| TOOL-sql-executor | `specs/tools/sql_executor.md` | `tools/sql_executor.py` | — | built |
| TOOL-vector-search | `specs/tools/vector_search.md` | `tools/vector_search.py` | — | built |
| SKILL-entity-extraction | `specs/skills/entity_extraction.md` | `skills/entity_extraction.py` | — | built |
| SKILL-table-selection | `specs/skills/table_selection.md` | `skills/table_selection.py` | — | built |
| SKILL-text-to-sql | `specs/skills/text_to_sql.md` | `skills/text_to_sql.py` | `tests/unit/test_sql_subagent.py` | built |
| SKILL-dynatrace-correlation | `specs/skills/dynatrace_correlation.md` | `skills/dynatrace_correlation.py` | — | built |
| SKILL-historical-retrieval | `specs/skills/historical_retrieval.md` | `skills/historical_retrieval.py` | — | built |
| SKILL-diagnosis-synthesis | `specs/skills/diagnosis_synthesis.md` | `skills/diagnosis_synthesis.py` | — | built |
| AGENT-orchestrator | `specs/agents/orchestrator.md` | `agents/orchestrator.py` | `tests/integration/test_end_to_end.py` | built |
| AGENT-sql-subagent | `specs/agents/sql_subagent.md` | `agents/sql_subagent.py` | `tests/unit/test_sql_subagent.py` | built |
| AGENT-router | `specs/agents/router.md` | `agents/router.py` | — | built |
| PROMPT-entity-extraction | `specs/prompts/` | `prompts/entity_extraction.py` | — | built |
| PROMPT-text-to-sql | `specs/prompts/` | `prompts/text_to_sql.py` | — | built |
| PROMPT-diagnosis | `specs/prompts/` | `prompts/diagnosis.py` | — | built |

### WRITEBACK-dispatch (built)
- **Objetivo:** escrever no ServiceNow com DRY-RUN. `dry_run=true` → mostra o que/onde escreveria (INC/CHG/PRB→tabela/campo) sem gravar; `dry_run=false` → grava. Respeita kill-switch (`WRITE_BACK_ENABLED`).
- **Aceite:** resolve tipo/tabela pelo prefixo do número; dry-run não grava e marca preview; kill-switch off não grava e informa o motivo; execução real chama `servicenow.add_work_note` na tabela certa.

---

## CONFIG-loader (built)
- **Objetivo:** carregar/validar config declarativa (plug-and-play) — segredos no `.env`, estrutura em `config/*.yaml` (`llm`, `datasources`, `catalog`, `rag`).
- **Interface:** `get_config() -> AppConfig` (settings, llm, datasources, catalog, rag).
- **Guardrails:** falha rápida (`ConfigError`) se YAML inválido, datasource inexistente, ou modo de índice inconsistente.
- **Aceite:** carrega os YAMLs de exemplo; datasource `app_core` read-only; índices `tables_catalog`/`historical_incidents` válidos; `llm.yaml` com chat+embedding.

## MCP-config + HEALTHCHECK (built)
- **Objetivo:** configurar servidores MCP (ServiceNow/Dynatrace) de forma declarativa em `config/mcp.yaml` (transporte http/sse/stdio, URL/token por env, e mapa de nomes de tools) e **testar** conectividade.
- **Interface:** `MCPClient.from_config(name)`; `python -m rca_agent.healthcheck` (lista tools reais e testa a LLM).
- **Aceite:** trocar transporte/URL/token/nomes de tools = editar `mcp.yaml` + `.env`, sem tocar no código; healthcheck sinaliza tools mapeadas AUSENTES.

## LLM-factory (built)
- **Objetivo:** LLM PROVIDER-AGNÓSTICA — chat e embeddings escolhidos em `config/llm.yaml` (OpenAI/Azure/Anthropic/Google Vertex-GenAI/Bedrock/...). Segredos no `.env`.
- **Interface:** `get_chat_model()` / `get_embeddings()` (`src/rca_agent/llm.py`).
- **Comportamento:** Azure via `AzureChat/Embeddings`; demais via `init_chat_model`/`init_embeddings` do LangChain. ImportError do pacote do provider vira erro claro com o pip sugerido.
- **Aceite:** trocar provider/modelo = editar `llm.yaml` + chave no `.env`, sem tocar no código.

## SAFETY-guardrails (built)
- **Objetivo:** proteções automáticas (HITL automático).
- **Interface:** `validate_read_only_sql(sql, allowed_schemas, row_limit) -> str`; `mask_pii(text) -> str`; `write_back_allowed(enabled, confidence, threshold) -> bool`.
- **Aceite:** aceita SELECT/WITH e garante LIMIT; rejeita DML/DDL, múltiplos statements e schema fora da whitelist; mascara CPF/e-mail; porta de escrita respeita kill-switch + threshold.

## MODELS-core (built)
- **Objetivo:** contratos Pydantic compartilhados (IncidentContext, Entities, SqlPlan, QueryResult, DynatraceFinding, SimilarIncident, Diagnosis, EnrichmentResult).
