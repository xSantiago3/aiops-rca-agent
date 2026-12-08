---
id: SKILL-entity-extraction
status: draft
owner: maintainers
depends_on: [PROMPT-entity-extraction, SAFETY-guardrails, LLM-factory]
---
## Objetivo
Extrair entidades-chave do INC (proposta/contrato, produto, janela, assinatura de erro).

## Interface (entrada → saída)
`extract_entities(state) -> {"entities": Entities.json, "audit": [...]}`
Entrada: `state["incident_context"]` (IncidentContext).

## Comportamento
Mascara PII → renderiza `PROMPT-entity-extraction` → LLM → parse JSON → valida em `Entities`.

## Guardrails / erros
Texto vai ao LLM já com PII mascarada. Saída inválida → erro de validação Pydantic (falha explícita).

## Critérios de aceite
- Com PII no texto, o conteúdo enviado ao LLM não contém CPF/e-mail crus.
- Saída sempre conforme o schema `Entities` (campos ausentes = null).

## Telemetria
Loga quais entidades foram encontradas (flags, sem valores sensíveis).
