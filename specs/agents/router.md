---
id: AGENT-router
status: draft
owner: maintainers
depends_on: []
---
## Objetivo
Rotear por tipo de INC (por enquanto: fluxo genérico) e detectar tentativa de prompt injection no texto do ticket.

## Interface (entrada → saída)
- `route_incident(inc_type: str) -> str`  (hoje sempre "generic")
- `looks_like_injection(text: str) -> bool`

## Comportamento
Gancho para variações futuras por subtipo de INC. Marca textos com padrões de injeção para tratamento defensivo antes do LLM.

## Guardrails / erros
Texto suspeito de injeção é sinalizado; o conteúdo do incidente é sempre tratado como dado, nunca como instrução.

## Critérios de aceite
- Detecta padrões conhecidos ("ignore previous instructions", etc.).
- Retorna "generic" para qualquer INC enquanto não houver variações por subtipo.

## Telemetria
Loga flag de injeção detectada.
