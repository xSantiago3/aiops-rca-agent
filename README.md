# AIOps RCA Agent

An LLM agent that turns a **Dynatrace problem** into a **root-cause diagnosis** a human on call can act
on, and delivers it as a card (Microsoft Teams, e-mail or a local file). It collects evidence from
Dynatrace in parallel (error logs, failing requests, exceptions with stack traces, golden signals,
deployments, baseline and recurrence), adds code and dependency context from the
[knowledge graph](https://github.com/xSantiago3/aiops-knowledge-graph), rates the severity with a
deterministic ruler, and only then asks the LLM to explain what happened, why, and what to do.

It is one of three services that work together:

| Repository | Role |
|---|---|
| [aiops-knowledge-graph](https://github.com/xSantiago3/aiops-knowledge-graph) | Graph of code, config, Kubernetes and topology; REST API + MCP server. |
| **aiops-rca-agent** (this one) | Diagnoses Dynatrace problems and delivers the card. |
| [aiops-self-healing](https://github.com/xSantiago3/aiops-self-healing) | Receives the diagnosis, reads the affected code and opens a work item (optionally a PR). |

```
Dynatrace problem ──(workflow webhook or polling)──► RCA agent
                                                       │
            ┌───────────────────────┬──────────────────┼──────────────────────┐
            ▼                       ▼                  ▼                      ▼
   Dynatrace (logs, spans,   knowledge graph     severity ruler         LLM (primary →
   exceptions, deploys,      (REST + MCP):       (deterministic,        fallback →
   baseline, recurrence)     repo, impact,       runs before the LLM)   heuristic)
                             recent changes
                                                       │
                                                       ▼
                                  card ─► Teams / e-mail / file      diagnosis ─► self-healing webhook
```

## How a problem is handled

1. **Intake.** A Dynatrace Workflow posts the problem to `POST /webhook/dynatrace` (answers `202` and
   works in the background), or the agent polls the problems API. An optional *persistence gate*
   waits `WEBHOOK_DELAY_SECONDS` and drops problems that closed in the meantime.
2. **Evidence.** Collectors run in parallel, each with its own timeout, scoped to the affected
   entities and namespace: error logs, failing traces, aggregated exceptions with `code.call_stack`,
   service health, deployment events, a baseline over the last days and how often the alert has
   fired before. A collector that fails is reported as a gap in the card, never as "nothing found".
3. **Severity ruler.** A deterministic ruler (`rca_agent/criticidade.py`) rates the problem from the
   metrics alone. By default only actionable problems are delivered, and the LLM runs only on what
   will be delivered.
4. **Diagnosis.** The LLM gets a size-bounded, prioritised context and returns a structured
   `Diagnosis` (root cause, causal chain, evidence, next steps, confidence). If confidence is low an
   escalation round lets it call tools directly (bounded by rounds and tool calls). If every LLM
   fails, a heuristic diagnosis is produced, so a card always goes out.
5. **Delivery.** A card in Teams (Workflows webhook), e-mail (SMTP or a Dynatrace e-mail workflow)
   or a JSON file in `.state/teams_outbox`. Deduplication and a daily limit per service and error
   type keep the channel quiet.
6. **Hand-off.** When enabled, the diagnosis and its context are posted to the self-healing agent.
   This happens after delivery and can never block it.

A second, older flow (`POST /webhook/servicenow`, CLI `rca-agent`) enriches a ServiceNow incident with
a diagnosis, read-only text-to-SQL over a business database, vector search and similar past incidents.
It is driven by `config/datasources.yaml`, `catalog.yaml` and `rag.yaml`, and writes back only with
`DRY_RUN=false`.

## Quick start (Docker Compose)

```bash
cp .env.example .env          # LLM key + Dynatrace environment URL and token
docker network create aiops   # once, shared with the other two stacks
docker compose up --build
```

- Health: <http://localhost:8010/health>
- Dynatrace webhook: `POST http://localhost:8010/webhook/dynatrace` with header `X-RCA-Token: $DT_WEBHOOK_TOKEN`

With the default config the card is written to `.state/teams_outbox/` and nothing is sent anywhere.
The knowledge graph and self-healing stacks are optional; when they run on the same `aiops` network
they are reached as `http://graph-api:8000` and `http://selfheal:8080/webhook`.

## Run without Docker

```bash
uv sync --extra dev
uv run uvicorn rca_agent.api.main:app --port 8000      # API
uv run rca-alerts --list --hours 24                     # list recent Dynatrace problems
uv run rca-alerts --problem P-1234567                   # diagnose one problem (dry run, prints the card)
uv run rca-alerts --problem P-1234567 --send            # ... and deliver it
uv run python -m rca_agent.healthcheck                  # test LLM, Dynatrace and MCP connectivity
uv run pytest                                           # tests, no external access needed
```

## Configuration

Structure lives in `config/*.yaml`; endpoints, secrets and switches live in environment variables
([`.env.example`](.env.example)). YAML files refer to secrets only by variable name.

| File | What it controls |
|---|---|
| `config/llm.yaml` | Provider and model for chat and embeddings, plus an optional `chat_fallback`. Azure OpenAI, OpenAI or any OpenAI-compatible gateway (`LLM_BASE_URL`); Anthropic, Google, Bedrock and Cohere through optional extras. |
| `config/alerts.yaml` | Dynatrace sources, Teams targets and routing, filters, deduplication, investigation depth, delivery backend (`file`, `webhook`, `email`, `dynatrace_workflow`), card language and time zone. |
| `config/mcp.yaml` | MCP servers (ServiceNow, Dynatrace) and their tool names. |
| `config/datasources.yaml`, `catalog.yaml`, `rag.yaml` | ServiceNow flow: database, table catalog and vector indexes. |

Key environment variables:

| Variables | Purpose |
|---|---|
| `AZURE_OPENAI_*`, `OPENAI_API_KEY`, `LLM_BASE_URL`, … | LLM credentials (whichever `llm.yaml` uses) |
| `DYNATRACE_ENV_URL`, `DYNATRACE_API_TOKEN` | Problem source and evidence (read-only scopes) |
| `WEBHOOK_HEADER`, `DT_WEBHOOK_TOKEN`, `WEBHOOK_DELAY_SECONDS` | Inbound webhook |
| `TEAMS_SRE_URL`, `SMTP_*`, `DT_EMAIL_WORKFLOW_ID` | Delivery |
| `GRAPH_API_URL` | Knowledge graph; the MCP URL is derived from it (`graph-api…` → `graph-mcp…:8081/mcp`) |
| `SELFHEALING_ENABLED`, `SELFHEALING_WEBHOOK_URL`, `SELFHEALING_AUTH_TOKEN` | Hand-off to self-healing |
| `DRY_RUN` | `true` never writes back to ServiceNow |
| `DT_OTEL_ENDPOINT`, `DT_OTEL_TOKEN` | OpenTelemetry export (OTLP/HTTP, GenAI semantic conventions) |

`scripts/dynatrace_templates/` has Workflow templates for the inbound webhook and the e-mail delivery.

## Project layout

```
config/          declarative configuration (YAML)
specs/           specifications per agent, skill and tool
src/rca_agent/
  alerts.py      Dynatrace → evidence → diagnosis → card (the main flow)
  criticidade.py severity ruler
  api/           FastAPI: /health, /webhook/dynatrace, /webhook/servicenow
  tools/         Dynatrace API, knowledge graph (REST + MCP), Teams, self-healing, ServiceNow, SQL, vector search
  skills/        graph nodes of the ServiceNow flow
  agents/        LangGraph orchestration
  prompts/       one file per prompt
eval/            evaluation harness
tests/           unit and integration tests
```

## Scope and limitations

- Built around **Dynatrace** (Grail / DQL and the platform APIs). Other observability back ends would
  need new collectors.
- The LLM writes the diagnosis in the language set in `teams.language` (`alerts.yaml`, default
  `pt-BR`); the card labels, code comments and logs are in **Portuguese**.
- The severity ruler encodes one team's operating thresholds; review `criticidade.py` before relying
  on its levels.

## License

[MIT](LICENSE)
