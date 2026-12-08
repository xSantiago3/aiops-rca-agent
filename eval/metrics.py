"""Métricas de avaliação (spec: EVAL-metrics).

Funções puras (sem dependências) usadas pelo harness para medir a qualidade do agente.

ONDE MEXER: adicione novas métricas aqui.
"""

from __future__ import annotations  # anotações de tipo adiantadas


def precision_at_k(relevant: set[str], retrieved: list[str], k: int) -> float:  # precisão nos top-k
    if k <= 0 or not retrieved:          # sem k válido ou sem resultados...
        return 0.0                       # ...precisão zero
    top = retrieved[:k]                  # pega só os k primeiros retornados
    hits = sum(1 for r in top if r in relevant)  # quantos são realmente relevantes
    return hits / len(top)               # acertos / total considerado


def recall(relevant: set[str], retrieved: list[str]) -> float:  # cobertura dos relevantes
    if not relevant:                     # se não há relevantes esperados...
        return 0.0                       # ...recall zero (evita divisão por zero)
    return len(relevant & set(retrieved)) / len(relevant)  # relevantes achados / relevantes totais
