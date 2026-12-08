"""Skill [2]: extração de entidades do INC (spec: SKILL-entity-extraction).

Padrão de referência das demais skills: mascara PII -> renderiza prompt -> chama LLM
-> valida a saída no schema Pydantic -> devolve patch do estado.

ONDE MEXER: para mudar O QUE é extraído, edite o prompt; a lógica de fluxo fica aqui.
"""

from __future__ import annotations  # anotações de tipo adiantadas

import json  # para converter a resposta do LLM (texto JSON) em dicionário

from ..models import Entities, IncidentContext  # schemas de entrada/saída
from ..prompts import get_prompt  # busca o prompt registrado
from ..safety import mask_pii  # mascara PII antes de enviar ao LLM
from ..state import GraphState  # tipo do estado do grafo


def _to_lc_messages(messages: list[dict]) -> list[tuple[str, str]]:  # converte para o formato do LangChain
    return [(m["role"], m["content"]) for m in messages]  # lista de tuplas (role, content)


def _parse_json(content: str) -> dict:  # extrai o JSON da resposta do LLM (tolerante a cercas ```)
    content = content.strip()               # tira espaços
    if content.startswith("```"):           # se veio dentro de bloco ```json ... ```
        content = content.strip("`").split("\n", 1)[-1]  # remove a cerca e a 1ª linha
    return json.loads(content)              # converte o texto JSON em dict


def extract_entities(state: GraphState) -> dict:  # nó do grafo: extrai entidades do INC
    from ..llm import invoke_chat  # ponto único de chamada (mede o custo)

    ctx = IncidentContext(**state["incident_context"])  # lê o INC do estado e valida no schema
    prompt = get_prompt("entity_extraction").render(    # monta as mensagens do prompt
        short_description=mask_pii(ctx.short_description),  # título com PII mascarada
        description=mask_pii(ctx.description),             # descrição com PII mascarada
    )
    resp = invoke_chat(_to_lc_messages(prompt), purpose="entity_extraction", so_primario=True)  # chama o LLM
    entities = Entities(**_parse_json(resp.content))         # valida a saída no schema Entities

    return {  # devolve o "patch" do estado (o que muda)
        "entities": entities.model_dump(mode="json"),        # entidades extraídas (como dict JSON)
        "audit": [{"skill": "entity_extraction", "ok": True}],  # registro de auditoria
    }
