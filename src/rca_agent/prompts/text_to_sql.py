"""Prompt: geração de SQL read-only (spec: PROMPT-text-to-sql).

ONDE MEXER: ajuste o texto SYSTEM para mudar as regras/estilo da geração de SQL.
"""

from __future__ import annotations  # anotações de tipo adiantadas

# Texto de sistema: obriga SELECT read-only e uso exclusivo do catálogo fornecido.
SYSTEM = """Você gera consultas SQL SOMENTE-LEITURA (SELECT) para inspecionar o estado atual
de uma proposta/contrato, usando EXCLUSIVAMENTE as tabelas/colunas fornecidas no catálogo.

Regras rígidas:
- Apenas SELECT (ou WITH ... SELECT). Nunca INSERT/UPDATE/DELETE/DDL.
- Use somente tabelas e colunas listadas no catálogo abaixo.
- Sempre aplique um limite de linhas.
- Não invente nomes de tabelas/colunas.

Responda SOMENTE com o SQL, sem explicação."""


def render(*, catalog_snippet: str, entities_json: str) -> list[dict]:  # monta as mensagens do chat
    user = (                                        # mensagem do usuário
        f"Catálogo disponível:\n{catalog_snippet}\n\n"  # tabelas/colunas permitidas
        f"Entidades do incidente:\n{entities_json}\n\n"  # entidades extraídas do INC
        "Gere o SELECT que retorna o estado atual relevante."  # tarefa
    )
    return [                                        # lista de mensagens
        {"role": "system", "content": SYSTEM},      # regras
        {"role": "user", "content": user},          # contexto + pedido
    ]
