---
id: SKILL-diagnosis-synthesis
status: draft
owner: maintainers
depends_on: [PROMPT-diagnosis, SAFETY-guardrails]
---
## Objetivo
Sintetizar diagnóstico + evidências + ações recomendadas + confiança, com grounding.

## Interface (entrada → saída)
`synthesize_diagnosis(state) -> {"diagnosis": Diagnosis.json, "confidence": float, "status": str, "audit": [...]}`
Entrada: `query_results` + `dynatrace_findings` + `similar_incidents` + `incident_context`.

## Comportamento
Renderiza `PROMPT-diagnosis` com as evidências → LLM → `Diagnosis`. Toda afirmação cita a fonte.

## Guardrails / erros
Se `confidence < threshold`: `status="low_confidence"`, escreve só evidências (sem conclusão). Sem evidência → não afirma.

## Critérios de aceite
- Toda `evidence` tem `source` e `ref` reais (sem alucinação).
- Abaixo do threshold não afirma causa.

## Telemetria
Loga confiança, nº de evidências por fonte, status.
