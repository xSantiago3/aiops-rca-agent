"""Roteamento por tipo de INC + defesa contra prompt injection (spec: AGENT-router).

Por enquanto: pipeline genérico para todos os INCs. O router deixa o gancho pronto para, no futuro,
escolher variações de fluxo por subtipo de INC.

ONDE MEXER: adicione padrões de injeção conhecidos e regras de roteamento por tipo de INC.
"""

from __future__ import annotations  # anotações de tipo adiantadas

import re  # expressões regulares para detectar padrões de injeção

_INJECTION_PATTERNS = [  # frases típicas de tentativa de manipular o modelo
    re.compile(r"ignore (all|previous) instructions", re.I),  # "ignore as instruções anteriores"
    re.compile(r"disregard (the )?(system|above)", re.I),     # "desconsidere o sistema/acima"
    re.compile(r"reveal (your )?(system )?prompt", re.I),     # "revele seu prompt"
]  # para reforçar a defesa, acrescente padrões aqui


def looks_like_injection(text: str) -> bool:  # True se o texto parece tentativa de injeção
    return any(p.search(text or "") for p in _INJECTION_PATTERNS)  # casa com algum padrão?


def route_incident(inc_type: str) -> str:  # decide o fluxo com base no tipo de INC
    """Retorna o nome do fluxo. Hoje sempre 'generic' (todos os INCs)."""
    return "generic"  # por enquanto, um único fluxo genérico para todos os INCs
