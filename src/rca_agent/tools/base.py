"""Interface comum de tool (spec: TOOL-base).

ONDE MEXER: utilitários compartilhados por todas as tools (contrato + ofuscação de segredo em log).
"""

from __future__ import annotations  # anotações de tipo adiantadas

from typing import Protocol, runtime_checkable  # Protocol = "interface"; runtime_checkable = permite isinstance


@runtime_checkable  # permite checar em runtime se um objeto "é" uma Tool
class Tool(Protocol):  # contrato mínimo que toda tool deve cumprir
    """Contrato mínimo de uma tool."""

    name: str  # nome da tool

    def health(self) -> bool:  # método que diz se a dependência externa responde
        """Retorna True se a dependência externa está acessível."""
        ...  # Protocol: sem implementação, só assinatura


class ToolError(Exception):  # erro padrão de falha de tool (rede, auth, resposta inválida)
    """Falha ao executar uma tool (rede, auth, resposta inválida)."""


def redact(value: str, keep: int = 4) -> str:  # ofusca segredos antes de logar
    """Ofusca segredos em logs (mantém os últimos `keep` caracteres)."""
    if not value:                       # se vazio...
        return ""                       # ...devolve string vazia
    return "…" + value[-keep:] if len(value) > keep else "…"  # mostra só o final do segredo
