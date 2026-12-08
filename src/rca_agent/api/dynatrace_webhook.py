"""Webhook do Dynatrace (spec: API-webhook-dynatrace).

Recebe a Problem Notification via **Workflows** (ação "HTTP request", corpo = `{{ event() }}`)
e dispara o MESMO fluxo do CLI: Dynatrace -> diagnóstico (LLM com failover) -> entrega (teams.send).

Processamento ASSÍNCRONO (BackgroundTasks): responde 202 na hora e diagnostica depois, para
não estourar o timeout da ação HTTP do Workflow (o diagnóstico leva ~20-40s: DQL + LLM).

Autenticação: header de segredo compartilhado cujo NOME é configurável por cliente via WEBHOOK_HEADER
(default X-RCA-Token; um cliente pode usar X-<Cliente>-Token, etc.), validado contra DT_WEBHOOK_TOKEN
(.env). Se DT_WEBHOOK_TOKEN estiver vazio, o endpoint aceita sem checar (só p/ teste local).

Entrega: respeita o DRY_RUN do .env — com DRY_RUN=true, diagnostica mas NÃO envia (loga o preview);
com DRY_RUN=false, entrega de verdade pelo backend configurado (email/webhook/file).

ONDE MEXER: nome do header/segredo e o mapeamento payload -> display_id (_extract_display_id).
"""

from __future__ import annotations  # anotações de tipo adiantadas

import contextlib  # span do alerta (vazio sem OTel)
import time  # espera do gate de persistência
from typing import Any  # corpo JSON genérico

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request  # rotas + tarefa em background

from ..alerts import diagnose_with_context, to_problem  # reusa o fluxo Fase 1 (diagnóstico + mapeamento)
from ..config import get_config  # config (segredo, roteamento)
from ..observability import get_logger  # logging
from .. import otel  # evento do que o throttle calou antes do diagnóstico
from ..tools import dynatrace_api, selfheal, teams  # Dynatrace + self-healing + entrega

_log = get_logger(__name__)

router = APIRouter(prefix="/webhook", tags=["dynatrace"])  # rotas sob /webhook


def _extract_display_id(payload: dict) -> str:
    """Acha o display_id (P-...) no corpo do Workflow ({{ event() }} ou campos escolhidos)."""
    for key in ("display_id", "problem_id", "ProblemID"):   # nomes possíveis no topo
        v = payload.get(key)
        if v:
            return str(v)
    ev = payload.get("event")                                # às vezes o evento vem aninhado em "event"
    if isinstance(ev, dict):
        for key in ("display_id", "problem_id"):
            if ev.get(key):
                return str(ev[key])
    return ""


def _span_do_alerta(display_id: str):
    """Span pai `rca.alerta`: diagnóstico, entrega e self-healing do MESMO alerta num trace só.

    É também o que faz o `traceparent` que o `selfheal.enviar` injeta valer alguma coisa: sem um
    span ATIVO na hora do envio, o inject não tem o que propagar, e o trace do self-healing nascia
    solto, sem pai."""
    try:
        from .. import otel
        tr = otel.tracer()
        if tr is not None:
            return tr.start_as_current_span("rca.alerta", attributes={"aiops.problem": display_id})
    except Exception:  # noqa: BLE001
        pass
    return contextlib.nullcontext()


def _process(payload: dict) -> None:
    """Diagnostica e entrega (roda em background). Re-busca o problem por DQL; usa o payload como fallback."""
    with _span_do_alerta(_extract_display_id(payload)):
        _processar(payload)


def _processar(payload: dict) -> None:
    display_id = _extract_display_id(payload)
    rec: dict | None = None
    if display_id:
        try:
            rec = dynatrace_api.get_problem(display_id)      # dados canônicos (mais ricos) do Grail
        except Exception as exc:  # noqa: BLE001
            _log.warning("webhook: falha ao re-buscar %s por DQL (%s); usando payload.", display_id, exc)
    if not rec:                                              # fallback: usa o que o Workflow mandou
        rec = payload.get("event") if isinstance(payload.get("event"), dict) else payload
    try:
        problem = to_problem(rec)
        skip = {s.upper() for s in get_config().alerts.filters.skip_statuses}
        if (problem.status or "").upper() in skip:            # fechou durante a espera -> não gasta LLM
            _log.info("webhook: problem %s já '%s' ao fim da espera — descartado (sem diagnóstico).",
                      display_id or problem.problem_id, problem.status)
            return
        # THROTTLE ANTES DO DIAGNÓSTICO (FinOps). O alerta que o throttle diário vai
        # calar no Teams não precisa de coleta nem de LLM, e também não vai ao self-healing: é a
        # repetição, no mesmo dia, de um (entidade + tipo) que já foi entregue `limite` vezes.
        # A condição é a mesma do GATE 3 do `teams.send` (uma função só, para não divergir).
        calado, ja_hoje, limite = teams.silenciado_pelo_throttle(problem)
        if calado:
            _log.info("webhook: problem %s silenciado pelo throttle ANTES do diagnóstico (%d entrega(s) "
                      "hoje, limite %d) -- sem coleta, sem LLM e sem self-healing.",
                      problem.problem_id, ja_hoje, limite)
            otel.evento("alerta.silenciado_pelo_throttle", problem_id=problem.problem_id,
                        entregues_hoje=ja_hoje, limite=limite, severidade=problem.severity or "")
            return
        diagnosis, contexto = diagnose_with_context(rec)     # o contexto alimenta o self-healing
        target = get_config().alerts.route({}).name          # canal Teams pela regra default
        result = teams.send(target, problem, diagnosis)      # dry_run=None -> respeita DRY_RUN do .env
        _log.info("webhook: problem %s processado (enviado=%s dry_run=%s).",
                  result.problem_id, result.sent, result.dry_run)
        # SELF-HEALING: depois do Teams, e nunca antes. O aviso ao humano e o que nao pode
        # falhar; o card e melhoria. `enviar` nunca levanta (ver o cabecalho do modulo), mas o
        # try fica de guarda porque uma excecao aqui faria um alerta JA ENTREGUE parecer que
        # falhou no log. Passo auxiliar nao pode derrubar o essencial.
        if selfheal.enabled():
            try:
                _log.info("webhook: self-healing do problem %s -> %s",
                          result.problem_id, selfheal.enviar(problem, diagnosis, contexto))
            except Exception as exc:  # noqa: BLE001
                _log.warning("webhook: self-healing falhou para %s (%s) -- alerta ja entregue.",
                             result.problem_id, exc)
    except Exception as exc:  # noqa: BLE001
        _log.exception("webhook: erro ao processar problem '%s': %s", display_id, exc)


def _gate_then_process(payload: dict, delay_seconds: int) -> None:
    """GATE DE PERSISTÊNCIA: espera `delay_seconds` e só então processa (roda em background).
    Ao acordar, o _process re-busca o status atual; se o problem já fechou, é descartado sem LLM."""
    if delay_seconds > 0:
        _log.info("webhook: aguardando %ds antes de diagnosticar (gate de persistência)...", delay_seconds)
        time.sleep(delay_seconds)
    _process(payload)


@router.post("/dynatrace", status_code=202)
def on_problem(payload: dict[str, Any], background: BackgroundTasks, request: Request) -> dict:
    """Recebe a Problem Notification (Dynatrace Workflows) e AGENDA o diagnóstico (responde 202)."""
    settings = get_config().settings
    secret = settings.dt_webhook_token
    header_name = settings.webhook_header                     # multi-tenant: X-RCA-Token, X-<Cliente>-Token, ...
    received = request.headers.get(header_name, "")           # header names são case-insensitive
    if secret and received != secret:                         # valida o segredo, se configurado
        raise HTTPException(status_code=401, detail=f"{header_name} inválido.")
    if not payload:                                          # corpo vazio = configuração errada
        raise HTTPException(status_code=400, detail="Payload vazio (esperado o corpo do evento Davis).")

    display_id = _extract_display_id(payload)
    delay = max(0, int(settings.webhook_delay_seconds))       # gate de persistência (0 = imediato)
    background.add_task(_gate_then_process, payload, delay)    # processa fora do request (não bloqueia)
    _log.info("webhook: recebido problem '%s' — processamento agendado (espera=%ds).",
              display_id or "(sem display_id)", delay)
    return {"accepted": True, "problem_id": display_id or None, "delay_seconds": delay}
