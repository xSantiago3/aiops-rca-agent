"""Skill [9]: síntese do diagnóstico (spec: SKILL-diagnosis-synthesis).

Compõe diagnóstico + evidências (banco/Dynatrace/históricos) + ações + confiança, com
grounding/citação. Aplica o threshold de confiança: abaixo dele, marca para revisão humana
e sinaliza status="low_confidence" (o work note sai como evidências, sem conclusão afirmativa).

ONDE MEXER: o que entra como evidência e como o threshold é aplicado.
"""

from __future__ import annotations  # anotações de tipo adiantadas

import json  # serialização das evidências para o prompt e parsing da resposta

from ..config import get_config  # para ler o threshold de confiança
from ..models import Diagnosis  # schema do diagnóstico
from ..observability import get_logger  # logger
from ..prompts import get_prompt  # prompt de diagnóstico
from ..state import GraphState  # tipo do estado

_log = get_logger(__name__)  # logger deste módulo


def _parse_json(content: str) -> dict:  # extrai o JSON da resposta do LLM (tolerante a cercas)
    content = content.strip()             # tira espaços
    if content.startswith("```"):         # se veio em bloco ```json...
        content = content.strip("`").split("\n", 1)[-1]  # remove a cerca e a 1ª linha
    return json.loads(content)            # texto JSON -> dict


def synthesize_diagnosis(state: GraphState) -> dict:  # nó do grafo: monta o diagnóstico final
    from ..llm import invoke_chat         # ponto único de chamada (mede o custo)

    threshold = get_config().settings.confidence_threshold  # limiar de confiança

    # Prepara as evidências como texto para o prompt (JSON legível).
    incident_json = json.dumps(state.get("incident_context", {}), ensure_ascii=False, default=str)  # INC
    db_state = json.dumps(state.get("query_results", {}), ensure_ascii=False, default=str)          # banco
    dynatrace = json.dumps(state.get("dynatrace_findings", []), ensure_ascii=False, default=str)    # Dynatrace
    historical = json.dumps(state.get("similar_incidents", []), ensure_ascii=False, default=str)    # históricos

    messages = get_prompt("diagnosis").render(  # monta as mensagens do prompt
        incident_json=incident_json, db_state=db_state, dynatrace=dynatrace, historical=historical
    )
    lc = [(m["role"], m["content"]) for m in messages]  # formato do LangChain
    resp = invoke_chat(lc, purpose="diagnosis_synthesis", so_primario=True)  # chama o LLM
    diagnosis = Diagnosis(**_parse_json(resp.content))  # valida a saída no schema Diagnosis

    # Aplica o threshold: abaixo dele, não afirma conclusão — marca para revisão humana.
    status = "ok"                          # status padrão
    if diagnosis.confidence < threshold:   # confiança insuficiente?
        status = "low_confidence"          # sinaliza baixa confiança
        diagnosis.hypothesis = f"[CONFIANÇA BAIXA — revisar] {diagnosis.hypothesis}"  # aviso no texto
        _log.info("diagnóstico com baixa confiança (%.2f < %.2f).", diagnosis.confidence, threshold)  # log

    return {                               # patch do estado
        "diagnosis": diagnosis.model_dump(mode="json"),  # diagnóstico
        "confidence": diagnosis.confidence,              # confiança
        "status": status,                                # ok | low_confidence
        "audit": [{"skill": "diagnosis_synthesis", "status": status}],  # auditoria
    }
