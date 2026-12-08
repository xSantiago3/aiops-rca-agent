"""Entrega o diagnóstico ao agente de SELF-HEALING irmão, que abre o card no Azure DevOps.

POR QUE ISTO EXISTE: os self-healings deployados chegaram a ficar de pé, com réplicas prontas,
e **sem nunca terem sido chamados**. Dias de log só com sondas `/health` e `/ready` — zero
requisições de entrada.

E a fiação parecia certa, que é o que enganava. Dentro do pod do RCA:

    SELFHEALING_ENABLED=true
    SELFHEALING_WEBHOOK_URL=http://<slug>-selfheal.<slug>.svc.cluster.local:8080/webhook
    SELFHEALING_AUTH_TOKEN=<preenchido>

O pipeline descobria o irmão, montava a URL, pescava o token do Secret e injetava tudo. E
NENHUM código Python lia essas variáveis. Do outro lado, o docstring do schema do webhook
dizia, em texto: "O agent upstream ainda não envia nada -- então definimos aqui um contrato
rico". Os dois lados prontos, o fio no chão.

O QUE MANDAMOS: o contrato do outro lado (`ImprovementTip`, no schema do webhook) exige
só `title`; todo o resto é opcional e tolerante. Preenchemos o que o RCA JÁ TEM depois do
diagnóstico -- causa raiz, exceções, deploy suspeito, métricas, serviços afetados,
recorrência -- porque quanto mais contexto, melhor a proposta de correção que ele escreve no
card. Nada aqui é coletado só para este envio.

NÃO-FATAL, e não é descuido: o alerta já chegou ao Teams quando esta função roda. Um
self-healing fora do ar não pode impedir o aviso que já foi entregue -- e, pior, não pode
derrubar o `_process` e fazer parecer que o alerta falhou. Toda exceção morre aqui, com log.
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from typing import Any

from ..config import get_config
from ..models import Diagnosis, DynatraceProblem
from ..observability import get_logger

_log = get_logger(__name__)

# O webhook é assíncrono do outro lado (responde 202 e processa em background), então a espera
# aqui é só pelo ACEITE. 10s é folga larga para uma chamada dentro do mesmo namespace.
_TIMEOUT_S = 10
_MAX_LISTA = 12          # itens por lista; o card fica ilegível com mais, e o payload incha


def _cfg() -> Any:
    return get_config().settings


def url() -> str:
    """URL do webhook do self-healing irmão, sem barra no fim. Vazio = não deployado aqui."""
    return (getattr(_cfg(), "selfhealing_webhook_url", "") or "").strip().rstrip("/")


def enabled() -> bool:
    """Há URL E o interruptor está ligado. NÃO faz I/O -- quem chama decide se vale tentar."""
    if not url():
        return False
    v = str(getattr(_cfg(), "selfhealing_enabled", "") or "").strip().lower()
    return v in ("1", "true", "yes", "sim", "on")


def vale_enviar(d: Diagnosis) -> bool:
    """Este diagnóstico merece um card? Só quando a régua MEDIU e disse ACIONÁVEL (CRITICO/ERRO).

    A "não avaliada" (`criticidade is None`) já foi também. Deixou de ir por FinOps: era perto
    de metade do que chegava ao self-healing, e cada uma custava várias chamadas de LLM do outro
    lado para um alerta que a régua não sabe medir. O Teams continua recebendo a não avaliada
    (falha aberta lá).

    O RISCO que o `ou` antigo cobria continua existindo e agora fica por conta da verificação:
    se a régua não carregar (`alerts.criticidade = None`, o que já aconteceu), TODO diagnóstico
    sai None e o self-healing para em silêncio, com deploy verde. Quem pega é uma verificação
    pós-deploy que carregue a régua e classifique um caso conhecido, e o rótulo que `enviar`
    devolve, que diz o motivo (`nao avaliada (regua_indisponivel)`) no log do webhook.
    """
    return d.criticidade is not None and d.criticidade.acionavel


# `at com.x.Y.metodo(Y.java:123)` -- frame Java do `code.call_stack` do Grail.
_FRAME = re.compile(r"^\s*at\s+([\w$.]+)\.([\w$<>]+)\(([^():]*)(?::(\d+))?\)")
_VERBO = re.compile(r"^\s*(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+(\S+)", re.I)
_CAUSA = re.compile(r"^\s*(?:Caused by:\s*)?([\w$.]+(?:Exception|Error|Throwable)[\w$]*)\s*:?\s*(.*)$")


def _frames(stack: str) -> list[dict]:
    """Frames do stacktrace no formato do contrato (`StackFrame`: class/method/file/line)."""
    out: list[dict] = []
    for linha in (stack or "").splitlines():
        m = _FRAME.match(linha)
        if not m:
            continue
        fr: dict = {"class": m.group(1), "method": m.group(2)}
        if m.group(3):
            fr["file"] = m.group(3)
        if m.group(4):
            fr["line"] = int(m.group(4))
        out.append(fr)
    return out[:_MAX_LISTA]


def _caminho_no_repo(arquivo: str, repo: str) -> str:
    """Caminho do grafo -> caminho no repo do ADO.

    O grafo guarda `<repo>/main/java/...`: a ingestão baixa `/src/main` pelo ZIP do ADO, que
    enraíza no ÚLTIMO segmento do escopo -- o `src/` some. O self-healing lê o arquivo no ADO, onde
    o caminho é `/src/main/java/...` (é o que os cards dele citam)."""
    rel = (arquivo or "").strip().lstrip("/")
    if repo and rel.startswith(repo + "/"):
        rel = rel[len(repo) + 1:]
    if rel.startswith(("main/", "test/")):
        rel = "src/" + rel
    return "/" + rel if rel else ""


def _do_contexto(context: dict, d: Diagnosis) -> dict:
    """Campos do contrato que o RCA JÁ coletou e que ficavam no contexto, sem chegar ao self-healing.

    A maioria dos cards do self-healing registrava "lacuna do payload do RCA" (pod/k8s, trace,
    deploy, endpoint, stacktrace). Nada aqui é coleta nova."""
    extra: dict = {}
    # Exceção REAL (span.events): tipo FQCN e mensagem. O `d.exceptions[0]` que ia antes é o texto
    # do card ("N× Curta — msg"), sem o FQCN e cortado.
    ev = next((e for e in context.get("exception_events") or []
               if isinstance(e, dict) and e.get("exception.type")), None)
    if ev:
        extra["exception_type"] = str(ev["exception.type"])
        if ev.get("exception.message"):
            extra["exception_message"] = str(ev["exception.message"])
    st = context.get("stacktrace")
    if isinstance(st, dict):
        if frames := _frames(str(st.get("code.call_stack") or "")):
            extra["stack_frames"] = frames
        if m := _CAUSA.match(str(st.get("root_cause") or "")):
            extra["exception_chain"] = [{"type": m.group(1), "message": m.group(2).strip() or None}]
    fr = [r for r in context.get("failing_requests") or [] if isinstance(r, dict)]
    if tid := next((str(r["trace.id"]) for r in fr if r.get("trace.id")), None):
        extra["trace_id"] = tid
    sig = next((s for s in d.failure_signatures or []
                if isinstance(s, dict) and s.get("endpoint") not in (None, "", "—")), None)
    if sig:
        ep = str(sig["endpoint"])
        if m := _VERBO.match(ep):
            extra["http_method"], extra["failed_endpoint"] = m.group(1).upper(), m.group(2)
        else:
            extra["failed_endpoint"] = ep
    if "http_method" not in extra:
        if met := next((str(r["http.request.method"]) for r in fr if r.get("http.request.method")), None):
            extra["http_method"] = met.upper()
    # Dependência chamada que falhou. Antes a lista de DOWNSTREAM ia em `upstream_services`, que
    # no contrato são os serviços A MONTANTE -- o sentido oposto.
    if d.downstream:
        extra["called_dependency"] = str(d.downstream[0])
    # O código que o grafo casou por classe+método/endpoint. Só vira `repo` quando é UM repo: o
    # mesmo FQCN existe em forks, e um repo errado aqui faria o self-healing ler o código errado
    # com confiança (ele usa `tip.repo` antes de qualquer outra forma de achar o repo).
    cff = [n for n in (context.get("kbgraph") or {}).get("code_for_failure") or [] if isinstance(n, dict)]
    repos = sorted({str(n["repo"]) for n in cff if n.get("repo")})
    if len(repos) == 1:
        caminhos = [_caminho_no_repo(str(n.get("file") or ""), repos[0]) for n in cff]
        extra["repo"] = {"repo": repos[0],
                         "suspected_paths": [c for c in dict.fromkeys(caminhos) if c][:_MAX_LISTA]}
    elif repos:
        extra["_repos_candidatos"] = repos
    # Recorrência: a de N dias do Davis (`recurrence`), com a janela VERDADEIRA. Antes ia a soma da
    # série de 7 dias rotulada "30d".
    rc = context.get("recurrence")
    if isinstance(rc, dict) and rc.get("count") is not None:
        extra["recurrence"] = {"occurrence_count": int(rc["count"]), "window": f"{int(rc.get('days') or 30)}d"}
    # Deploy suspeito = regressão confirmada nas métricas OU troca de versão até N h antes. Antes
    # era `bool(deploy_verdict)`: verdadeiro até quando o veredito dizia "improvável como causa".
    dctx = [x for x in context.get("deploy_context") or [] if isinstance(x, dict)]
    afet = next((x for x in dctx if x.get("papel") == "afetado"), dctx[0] if dctx else None)
    regressao = str((context.get("deploy_impact") or {}).get("situacao") or "").startswith("regress")
    if afet or regressao:
        perto = False
        if afet and afet.get("evento") == "troca" and afet.get("gap_h") is not None:
            try:
                janela = float(get_config().alerts.depth.deploy_proximity_hours)
            except Exception:  # noqa: BLE001 — sem config, a janela padrão do produto
                janela = 2.0
            perto = 0 <= float(afet["gap_h"]) <= janela
        extra["deployment_suspected"] = bool(regressao or perto)
    if afet and afet.get("versao"):
        extra["deployment_version"] = str(afet["versao"])
        if afet.get("evento") == "troca" and afet.get("desde"):
            desde = afet["desde"]
            extra["deployment_at"] = desde.isoformat() if hasattr(desde, "isoformat") else str(desde)
    return extra


def _tip(problem: DynatraceProblem, d: Diagnosis, context: dict | None = None) -> dict:
    """Monta o `ImprovementTip` a partir do que o diagnóstico (e o contexto da coleta) já têm."""
    crit = d.criticidade
    tip: dict = {
        "client_id": (getattr(_cfg(), "selfhealing_client_id", "") or "").strip() or None,
        "source": "rca",
        "problem_id": problem.problem_id or None,
        "problem_url": problem.url or None,
        "problem_state": problem.status or None,
        # `title` é o ÚNICO campo obrigatório do outro lado, e tem min_length=1: um título
        # vazio derrubaria o envio com 422. A hipótese sempre existe (mesmo no diagnóstico
        # degradado), mas o fallback fica aqui porque 422 por título vazio seria um jeito
        # bobo de perder o card.
        "title": (problem.title or d.hypothesis or "Alerta sem título")[:400],
        "summary": d.hypothesis or "",
        # A causa do DAVIS e a nossa sao coisas diferentes e as duas importam: a nossa e o
        # diagnostico do LLM sobre evidencia coletada; a do Davis e o que o proprio Dynatrace
        # concluiu. Mandar so a nossa esconderia a discordancia quando houver.
        "root_cause": d.hypothesis or problem.root_cause or "",
        "recommendation": "\n".join(d.recommended_actions[:_MAX_LISTA]),
        "severity": crit.nivel if crit else None,
        # O contrato do outro lado tem os DOIS: `affected_services` (nomes) e
        # `affected_entities` (objetos com tipo e id). Mandamos os dois a partir da mesma
        # fonte -- o id e o tipo sao o que deixa o self-healing distinguir servico de host,
        # e foi justamente `afeta alguma entidade SERVICE` o sinal mais forte que a validacao
        # contra o ServiceNow encontrou.
        "affected_services": [e.name for e in (problem.affected_entities or [])][:_MAX_LISTA],
        "affected_entities": [{"name": e.name, "entity_type": e.type or None,
                               "entity_id": e.entity_id or None}
                              for e in (problem.affected_entities or [])][:_MAX_LISTA],
        "dynatrace_tags": sorted({tag for e in (problem.affected_entities or [])
                                  for tag in (e.tags or [])})[:_MAX_LISTA],
        "detected_at": problem.start_time.isoformat() if problem.start_time else None,
        "resolved_at": problem.end_time.isoformat() if problem.end_time else None,
        "exception_message": (d.exceptions[0] if d.exceptions else None),
        "logs": [str(x) for x in d.exceptions[:_MAX_LISTA]],
        "deployment_version": (d.deploys[0] if d.deploys else None),
        "metrics": [{"name": k, "value": v} for k, v in list((d.metrics or {}).items())[:_MAX_LISTA]],
        "timeline": [{"kind": "ERROR", "description": str(s)} for s in d.spans[:_MAX_LISTA]],
        # `evidence` é dict livre no contrato: vai o que não tem campo próprio, em vez de se
        # perder. O veredito da régua entra INTEIRO -- inclusive os `ajustes` --, porque é ele
        # que explica POR QUE este alerta virou card e o de ontem não.
        "evidence": {
            "confianca": d.confidence,
            "profundidade": d.evidence_depth,
            "deploy_verdict": d.deploy_verdict,
            "business_impact": d.business_impact,
            "k8s_events": d.k8s_events[:_MAX_LISTA],
            "downstream": [str(x) for x in d.downstream[:_MAX_LISTA]],
            "criticidade": crit.model_dump() if crit else None,
        },
    }
    if d.recurrence_series:
        # Só a série de 7 dias, sem o `recurrence` do contexto: a janela é a DA SÉRIE.
        tip["recurrence"] = {"occurrence_count": sum(int(x.get("count") or 0)
                                                     for x in d.recurrence_series),
                             "window": f"{len(d.recurrence_series)}d"}
    extra = _do_contexto(context or {}, d)
    if candidatos := extra.pop("_repos_candidatos", None):
        tip["evidence"]["repos_candidatos"] = candidatos
    tip.update(extra)                       # o dado do contexto é mais preciso que o texto do card
    tip["evidence"] = {k: v for k, v in tip["evidence"].items() if v not in (None, "", [], {})}
    return {k: v for k, v in tip.items() if v not in (None, "", [], {})}


def enviar(problem: DynatraceProblem, d: Diagnosis, context: dict | None = None) -> str:
    """Entrega o diagnóstico. Devolve um rótulo curto do que aconteceu, para o log do chamador.

    `context` é o da coleta (`alerts.diagnose_with_context`): é dele que saem stacktrace, trace,
    endpoint, exceção completa e o código que o grafo casou. Sem ele, manda só o do diagnóstico.

    NUNCA levanta: ver o cabeçalho do módulo.
    """
    if not enabled():
        return "desligado"
    if not vale_enviar(d):
        if d.criticidade is None:
            return "nao avaliada (%s)" % (d.criticidade_motivo or "?")
        return "nao acionavel (%s)" % d.criticidade.nivel
    try:
        tip = _tip(problem, d, context)
    except Exception as exc:  # noqa: BLE001 — campo novo com formato inesperado nao pode custar o card
        _log.warning("self-healing: contexto ignorado ao montar o envio (%s); manda so o diagnostico.", exc)
        tip = _tip(problem, d)
    corpo = json.dumps(tip, default=str).encode()
    cab = {"Content-Type": "application/json"}
    token = (getattr(_cfg(), "selfhealing_auth_token", "") or "").strip()
    if token:
        cab["Authorization"] = f"Bearer {token}"
    # TRACE PONTA A PONTA. O `traceparent` faz o span do self-healing virar FILHO deste, e nao
    # um trace solto: no Dynatrace a cadeia problem -> diagnostico -> card -> work item aparece
    # inteira, numa linha do tempo so.
    #
    # E o que torna visivel a falha que ficou dias escondida aqui: com a cadeia desenhada,
    # "o RCA nunca chamou o self-healing" seria um trace que PARA no meio -- em vez de duas
    # investigacoes separadas, em dois pods, cruzadas a mao.
    try:
        from opentelemetry.propagate import inject
        inject(cab)
    except Exception:  # noqa: BLE001 — sem OTel, segue sem correlacao
        pass
    req = urllib.request.Request(url(), method="POST", data=corpo, headers=cab)
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT_S) as resp:
            d2 = json.loads(resp.read().decode("utf-8", "replace") or "{}")
        return "ok status=%s job=%s" % (d2.get("status"), d2.get("job_id"))
    except urllib.error.HTTPError as exc:
        # O corpo do 4xx do FastAPI diz QUAL campo recusou. Sem ele, um 422 vira "falhou" e
        # ninguém descobre que faltava um campo obrigatório.
        detalhe = ""
        try:
            detalhe = exc.read().decode("utf-8", "replace")[:300]
        except Exception:  # noqa: BLE001
            pass
        _log.warning("self-healing: HTTP %s ao entregar %s -- %s", exc.code, problem.problem_id, detalhe)
        return "HTTP %s" % exc.code
    except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
        _log.warning("self-healing: falhou ao entregar %s (%s) -- o alerta ja foi para o Teams.",
                     problem.problem_id, exc)
        return "falhou"
