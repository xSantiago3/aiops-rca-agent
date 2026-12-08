"""Gate determinístico de qualidade do diagnóstico (spec: EVAL-rules).

Funções PURAS (sem rede/LLM) que reprovam um diagnóstico quando ele regride. A regra central
implementa a decisão do produto: o agente NUNCA pode delegar ao humano uma investigação que ele
mesmo consegue fazer no Dynatrace ("investigar/verificar no Dynatrace o breakdown/logs/CPU..."),
porque ele já recebeu esses dados. Continuam válidos: (a) remediação e (b) handoff para algo FORA
do alcance do Dynatrace (LDAP externo, fornecedor, código/config, negócio).

É importado tanto pelo harness ao vivo (eval/sidebyside.py) quanto pelos testes offline
(tests/unit/test_eval_rules.py), então é a mesma régua nos dois lados — daí "não regredir".

ONDE MEXER: os léxicos abaixo (_VERBS / _REACHABLE / _EXTERNAL). Nada de I/O aqui.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from .models import HEURISTIC_MARKER

# Verbos de INVESTIGAÇÃO (radicais, sem acento). Só reprovam quando vêm junto de um objeto alcançável.
_VERBS = [
    "investig", "verific", "analis", "revis", "chec", "colet", "examin",
    "inspecion", "consult", "olhar", "valid",
]
# Objetos ALCANÇÁVEIS pelo agente no Dynatrace (o agente já tem tool p/ puxar). Sem acento.
_REACHABLE = [
    "dynatrace", "purepath", "pure path", "service flow", "fluxo de servico", "service-flow",
    "span", "trace", "traco", "log", "metrica", "metric", "golden signal",
    "cpu", "memoria", "gc", "garbage", "thread", "pool de conex", "connection pool",
    "breakdown", "timeline", "deploy", "sampling", "tracing",
    "tempo de resposta", "latencia", "requisic", "requisiç", "taxa de falha",
]
# Alvos/contextos EXTERNOS: tornam a ação um handoff legítimo (não é "você, humano, vá olhar no Dynatrace").
_EXTERNAL = [
    # sistemas/partes fora do alcance do agente
    "ldap", "active directory", "ad externo", "externo", "fora do dynatrace", "fornecedor",
    "vendor", "terceiro", "codigo", "config", "realm", "negocio", "business", "on-call",
    "on call", "plantao", "runbook", "chamado",
    # HANDOFF explícito p/ outra equipe/parte (delegar a QUEM tem o poder, não a nós)
    "acionar", "solicitar", "engajar", "encaminhar", "escal", "equipe responsavel",
    "time responsavel", "equipe de", "time de", "equipe dona", "time dono", "dona do servico",
    "dono do servico", "responsavel funcional", "area responsavel", "time responsavel",
    # o agente declara que o dado está FORA da sua visibilidade -> handoff legítimo
    "sob monitoramento", "monitoramento direto", "visibilidade interna", "nao tem visibilidade",
    "sem visibilidade", "fora do escopo", "fora do nosso alcance", "nao visivel", "so observa",
]
# Cues de REMEDIAÇÃO/mitigação: a ação MEXE em algo (não é 'ir olhar dado'), logo não é delegação.
# Ex.: 'revisar limites de CPU' (ajustar limites) != 'verificar CPU no Dynatrace' (investigar).
_REMEDIATION = [
    "ajustar", "aumentar", "elevar", "reduzir", "reiniciar", "restart", "rollback", "pausar",
    "escalon", "replica", "autoscaling", "auto-scaling", "limite", "timeout",
    "aplicar", "habilitar", "desabilitar", "corrigir", "atualizar", "migrar",
]
# Cues PRESCRITIVAS (sem acento): "é preciso/deve-se/necessário investigar...". O drilldown é texto
# DESCRITIVO; só reprova quando prescreve uma investigação (não quando descreve o que os dados mostram).
_PRESCRIPTIVE = [
    "e preciso", "deve-se", "deve ser", "devem ser", "necessario", "recomenda-se", "recomendavel",
    "sugere-se", "precisa investig", "precisa verific", "precisa analis", "requer analise",
    "seria necessario", "convem", "faz-se necessario", "ideal investigar", "ideal verificar",
    "precisam ser investigad", "resta investigar", "resta verificar",
]

_WORD = r"(?:^|[^a-z0-9])"  # fronteira "à esquerda" tolerante a acento removido


def _norm(text: str) -> str:
    """Minúsculas + remove acentos (NFD) — casamento robusto de léxico em pt-BR."""
    nfd = unicodedata.normalize("NFD", text or "")
    return "".join(c for c in nfd if unicodedata.category(c) != "Mn").lower()


@dataclass
class Finding:
    """Um achado do gate. severity 'error' = regressão (reprova); 'warning'/'info' = alerta."""
    rule: str
    severity: str  # "error" | "warning" | "info"
    message: str
    subject: str = ""  # trecho ofensor (ex.: a ação recomendada)

    @property
    def is_error(self) -> bool:
        return self.severity == "error"


def _has_verb(norm: str) -> bool:
    return any(re.search(_WORD + re.escape(v), norm) for v in _VERBS)


def _has(norm: str, terms: list[str]) -> bool:
    return any(t in norm for t in terms)


def is_self_delegation(action: str) -> bool:
    """True se a ação delega ao humano uma investigação alcançável no Dynatrace (e NÃO é handoff externo)."""
    norm = _norm(action)
    if _has(norm, _EXTERNAL) or _has(norm, _REMEDIATION):  # handoff externo ou remediação -> legítimo
        return False
    return _has_verb(norm) and _has(norm, _REACHABLE)


def detect_self_delegation(actions: list[str]) -> list[Finding]:
    """Reprova (severity 'error') cada ação que mande a pessoa investigar algo que o agente faria."""
    out: list[Finding] = []
    for a in actions or []:
        if isinstance(a, str) and is_self_delegation(a):
            out.append(Finding(
                rule="self_delegation", severity="error",
                message="Ação delega ao humano investigação que o agente já pode fazer no Dynatrace.",
                subject=a.strip(),
            ))
    return out


def _attr(obj: object, key: str, default=None):
    """Lê `key` de um Diagnosis (pydantic) ou de um dict de snapshot — tolerante aos dois."""
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _drill_texts(diagnosis: object) -> list[str]:
    """Extrai os textos 'detalhe' das camadas do drilldown (tolera pydantic ou dict)."""
    return [str(_attr(s, "detalhe", "") or "") for s in (_attr(diagnosis, "drilldown", []) or [])]


def detect_drilldown_delegation(diagnosis: object) -> list[Finding]:
    """Reprova camada do drilldown que PRESCREVE investigar no Dynatrace algo que o agente já faria.
    O drilldown é descritivo — só reprova quando há framing prescritivo + VERBO de investigação +
    objeto alcançável (e não é handoff externo/remediação). O verbo é obrigatório porque a regra
    acusa "prescreve INVESTIGAR": sem ele, um adjetivo ("elemento HTML necessário") ou um substantivo
    ("processou N requisições") falsamente casariam cue prescritivo + objeto alcançável. Backstop da
    regra de ouro agora que o card não tem 'ações'."""
    out: list[Finding] = []
    for text in _drill_texts(diagnosis):
        norm = _norm(text)
        if _has(norm, _EXTERNAL) or _has(norm, _REMEDIATION):
            continue
        if _has(norm, _PRESCRIPTIVE) and _has_verb(norm) and _has(norm, _REACHABLE):
            out.append(Finding("drilldown_delegation", "error",
                               "Drilldown prescreve investigar no Dynatrace algo que o agente já deveria ter analisado.",
                               subject=text.strip()[:160]))
    return out


def check_structural(diagnosis: object, context: dict | None = None) -> list[Finding]:
    """Invariantes estruturais (não semânticos): hipótese e drilldown presentes, dado concreto no
    drilldown, métricas quando há dados de saúde, e sinal de fallback heurístico (LLM indisponível)."""
    context = context or {}
    out: list[Finding] = []

    hypothesis = str(_attr(diagnosis, "hypothesis", "") or "")
    if not hypothesis.strip():
        out.append(Finding("empty_hypothesis", "error", "Hipótese de causa raiz vazia."))

    drill = _drill_texts(diagnosis)
    if not drill:
        out.append(Finding("empty_drilldown", "error", "Drilldown de causa raiz vazio."))
    elif not any(re.search(r"\d", t) for t in drill + [hypothesis]):
        out.append(Finding("no_concrete_data", "warning",
                            "Nenhuma camada do drilldown cita número/trecho concreto."))

    metrics = _attr(diagnosis, "metrics", {}) or {}
    has_health = any(context.get(k) for k in ("service_health", "host_health", "service_infra"))
    if has_health and not metrics:
        out.append(Finding("missing_metrics", "warning",
                            "Dados de saúde foram coletados mas o card não trouxe métricas."))

    if _norm(HEURISTIC_MARKER) in _norm(hypothesis):
        out.append(Finding("heuristic_fallback", "warning",
                            "Diagnóstico veio do fallback heurístico (LLM indisponível)."))

    return out


def evaluate(diagnosis: object, context: dict | None = None) -> list[Finding]:
    """Gate completo: auto-delegação (ações legadas + drilldown) + invariantes estruturais."""
    actions = list(_attr(diagnosis, "recommended_actions", []) or [])
    return (detect_self_delegation(actions)
            + detect_drilldown_delegation(diagnosis)
            + check_structural(diagnosis, context))


def has_regression(findings: list[Finding]) -> bool:
    """True se há QUALQUER achado de severidade 'error' (o que reprova o gate)."""
    return any(f.is_error for f in findings)
