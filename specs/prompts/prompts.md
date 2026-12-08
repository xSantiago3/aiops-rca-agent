# Specs de prompts (PROMPT-*)

Cada prompt tem objetivo, variáveis e formato de saída. Código em `src/rca_agent/prompts/`.

## PROMPT-entity-extraction  → `prompts/entity_extraction.py`
- **Objetivo:** extrair entidades do INC em JSON estrito.
- **Variáveis:** `short_description`, `description` (já com PII mascarada).
- **Saída:** JSON compatível com `models.Entities` (null quando ausente). Sem invenção.

## PROMPT-text-to-sql  → `prompts/text_to_sql.py`
- **Objetivo:** gerar SELECT read-only usando só o catálogo fornecido.
- **Variáveis:** `catalog_snippet`, `entities_json`.
- **Saída:** somente o SQL. Proibido DML/DDL; sempre com limite.

## PROMPT-diagnosis  → `prompts/diagnosis.py`
- **Objetivo:** sintetizar diagnóstico com grounding/citação.
- **Variáveis:** `incident_json`, `db_state`, `dynatrace`, `historical`.
- **Saída:** JSON compatível com `models.Diagnosis` (hypothesis, confidence, evidence[], recommended_actions[]). Confiança baixa quando evidência insuficiente.
