"""Prompt: extração de entidades do INC (spec: PROMPT-entity-extraction).

ONDE MEXER: ajuste o texto SYSTEM abaixo para mudar o que/como o LLM extrai.
"""

from __future__ import annotations  # anotações de tipo adiantadas

# Texto de sistema: instrui o modelo a extrair entidades em JSON, sem inventar.
SYSTEM = """Você é um analista de suporte técnico. A partir da descrição de um incidente (INC),
extraia entidades-chave em JSON estrito, sem inventar valores.

Campos (use null quando ausente):
- proposta_numero: número da proposta citado
- contrato_numero: número do contrato citado
- produto: produto/sistema afetado
- janela_inicio, janela_fim: janela de tempo do problema (ISO 8601)
- error_signature: mensagem/código de erro relevante

Responda SOMENTE com o JSON."""


def render(*, short_description: str, description: str) -> list[dict]:  # monta as mensagens do chat
    """Monta as mensagens do chat. O texto já deve vir com PII mascarada (safety.mask_pii)."""
    user = f"Título: {short_description}\n\nDescrição:\n{description}"  # mensagem do usuário
    return [                                        # lista de mensagens (system + user)
        {"role": "system", "content": SYSTEM},      # instrução de sistema
        {"role": "user", "content": user},          # conteúdo do incidente
    ]
