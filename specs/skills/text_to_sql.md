---
id: SKILL-text-to-sql
status: draft
owner: maintainers
depends_on: [AGENT-sql-subagent, TOOL-sql-executor, PROMPT-text-to-sql]
---
## Objetivo
Gerar e executar um SELECT read-only que retorna o estado atual da proposta/contrato.

## Interface (entrada → saída)
`text_to_sql(state) -> {"generated_sql": str, "query_results": QueryResult.json, "audit": [...]}`
Entrada: `retrieved_schema` + `entities`.

## Comportamento
Delega ao `AGENT-sql-subagent` (gerar→validar→reparar→executar). Usa só tabelas do `retrieved_schema`.

## Guardrails / erros
Toda geração passa por `SAFETY-guardrails`. Após N reparos sem sucesso → `status=error`, sem executar.

## Critérios de aceite
- SQL executado é sempre read-only e válido.
- Não referencia tabela fora de `retrieved_schema`.

## Telemetria
Loga nº de tentativas de reparo e validade final.
