---
id: TOOL-sql-executor
status: draft
owner: maintainers
depends_on: [CONFIG-loader, SAFETY-guardrails]
---
## Objetivo
Executar SQL **somente-leitura** na réplica configurada e devolver `QueryResult`.

## Interface (entrada → saída)
`run_query(sql: str, datasource_name="app_core") -> QueryResult`

## Comportamento
1. Resolve `Datasource` (config) e exige `read_only=True`.
2. Aplica `safety.validate_read_only_sql` (SELECT-only, whitelist, LIMIT).
3. Conecta via SQLAlchemy (DSN de `dsn_env`), timeout=`timeout_s`, executa e mapeia linhas.

## Guardrails / erros
Nunca executa SQL não validado. Datasource não read-only → `ToolError`. Timeout aplicado.

## Critérios de aceite
- Rejeita datasource não read-only.
- Só executa SQL que passou pelos guardrails.
- Trunca em `row_limit` e sinaliza `truncated`.

## Telemetria
Loga hash do SQL, tempo de execução e nº de linhas (sem dados sensíveis).
