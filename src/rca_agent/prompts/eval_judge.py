"""Prompt + runner do JUIZ LLM do side-by-side (spec: EVAL-judge).

O juiz compara o DIAGNÓSTICO do agente contra os DADOS REAIS do Dynatrace (o contexto enriquecido) e
dá um veredito por seção — com foco em detectar auto-delegação que o gate determinístico (eval_rules)
possa ter deixado passar por causa de fraseado. É a camada QUALITATIVA; o gate é a camada dura.

ONDE MEXER: o SYSTEM (rubrica) aqui. A chamada de LLM reaproveita llm.invoke_chat.
"""

from __future__ import annotations

import json

SYSTEM = (
    "Você é um revisor de qualidade de ANÁLISE DE CAUSA RAIZ de SRE. Recebe (1) o DIAGNÓSTICO de um agente "
    "(causa raiz em 1 linha, um DRILLDOWN em camadas do sintoma à causa raiz, e métricas) e (2) os DADOS "
    "REAIS do Dynatrace que estavam disponíveis (problem, saúde do serviço/infra, breakdown por endpoint, "
    "logs, spans, mudanças). Avalie:\n"
    "- causa_raiz: a hipótese-topline é sustentada pelos dados reais?\n"
    "- profundidade: o drilldown desce até um MECANISMO técnico concreto (não para no sintoma genérico)? "
    "Cada camada cita número/trecho concreto e explica 'por que' a anterior aconteceu?\n"
    "- auto_delegacao: alguma camada PRESCREVE que um humano investigue no Dynatrace algo que o agente já "
    "poderia ter analisado (breakdown/logs/CPU/traces/spans)? Isso é ERRO grave. Declarar fronteira em "
    "sistema externo (banco/LDAP/fornecedor) NÃO é auto-delegação.\n"
    "Responda em JSON ESTRITO (objeto único):\n"
    '{ "causa_raiz": {"veredito":"OK|PARCIAL|ERRO","justificativa":"1 frase"}, '
    '"profundidade": {"veredito":"OK|PARCIAL|ERRO","justificativa":"1 frase"}, '
    '"auto_delegacao": ["trecho da camada que delega, se houver"], '
    '"resumo": "1 frase" }\n'
    "Responda só com o JSON, em pt-BR."
)


def _slim_context(context: dict) -> dict:
    """Contexto enxuto p/ o juiz: mantém os sinais, corta volume (spans/logs) p/ caber no prompt."""
    slim = dict(context or {})
    for key in ("spans", "error_logs", "events"):
        val = slim.get(key)
        if isinstance(val, list) and len(val) > 5:
            slim[key] = val[:5] + [{"_truncated": len(val) - 5}]
    return slim


def build_messages(problem: object, diagnosis: object, context: dict) -> list[tuple[str, str]]:
    """Monta as mensagens (system, user) do juiz a partir do diagnóstico e do contexto real."""
    agent = {
        "hypothesis": getattr(diagnosis, "hypothesis", ""),
        "confidence": getattr(diagnosis, "confidence", None),
        "drilldown": [{"camada": getattr(s, "camada", ""), "detalhe": getattr(s, "detalhe", "")}
                      for s in getattr(diagnosis, "drilldown", [])],
        "metrics": dict(getattr(diagnosis, "metrics", {})),
    }
    payload = {
        "problem": {"id": getattr(problem, "problem_id", ""), "title": getattr(problem, "title", ""),
                    "severity": getattr(problem, "severity", ""), "status": getattr(problem, "status", "")},
        "diagnostico_do_agente": agent,
        "dados_reais_dynatrace": _slim_context(context),
    }
    user = "Avalie o diagnóstico abaixo:\n" + json.dumps(payload, ensure_ascii=False, default=str)[:12000]
    return [("system", SYSTEM), ("user", user)]


def judge(problem: object, diagnosis: object, context: dict) -> dict:
    """Roda o juiz LLM e devolve o dict com vereditos. Levanta se o LLM estiver indisponível
    (o harness captura e degrada para 'só gate determinístico')."""
    from ..alerts import _parse_json  # reaproveita extração robusta de JSON (tolera cercas)
    from ..llm import invoke_chat

    resp = invoke_chat(build_messages(problem, diagnosis, context), purpose="eval_judge")
    return _parse_json(resp.content)
