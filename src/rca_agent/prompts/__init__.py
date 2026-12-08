"""Registry de prompts (spec: PROMPT-*). Cada prompt vive em seu próprio módulo.

Uso:
    from rca_agent.prompts import get_prompt
    tmpl = get_prompt("entity_extraction")

ONDE MEXER: para ADICIONAR um prompt, crie o módulo e registre-o em _REGISTRY abaixo.
"""

from __future__ import annotations  # anotações de tipo adiantadas

from . import diagnosis, entity_extraction, text_to_sql  # importa os módulos de prompt

_REGISTRY = {  # tabela nome -> módulo do prompt
    "entity_extraction": entity_extraction,  # extração de entidades
    "text_to_sql": text_to_sql,              # geração de SQL
    "diagnosis": diagnosis,                  # síntese do diagnóstico
}


def get_prompt(name: str):  # devolve o módulo de prompt pelo nome
    """Retorna o módulo do prompt (com SYSTEM e render())."""
    try:                                # tenta achar no registry
        return _REGISTRY[name]          # devolve o módulo
    except KeyError as exc:             # se não existir...
        raise KeyError(f"Prompt '{name}' não registrado. Disponíveis: {sorted(_REGISTRY)}") from exc
