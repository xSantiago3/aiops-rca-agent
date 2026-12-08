"""CLI de teste local do fluxo Dynatrace -> diagnóstico -> Teams (spec: CLI-alerts).

Exemplos:
    python -m rca_agent.alerts --list --hours 720          # lista problems (real, do Dynatrace)
    python -m rca_agent.alerts --problem P-1000002       # diagnóstico + card (DRY-RUN, não envia)
    python -m rca_agent.alerts --problem P-1000002 --send  # envia de verdade ao Teams

Diagnóstico é por LLM (cadeia primário -> reserva em config/llm.yaml), com fundamentação em dados
do Dynatrace enriquecidos por logs/eventos/spans das entidades afetadas (bloco depth em alerts.yaml).
Se todos os LLMs falharem (config/cota/parse), cai automaticamente na heurística — nunca quebra.
Os enriquecimentos degradam graciosamente se o token OAuth não tiver storage:logs:read/spans:read.
"""

from __future__ import annotations

import argparse
import contextlib
import contextvars
import json
import re
import time as _tempo
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from . import recipes
from .config import get_config
from .llm import proposito
from .models import (
    HEURISTIC_MARKER,
    AffectedEntity,
    CausalStep,
    Criticidade,
    Diagnosis,
    DynatraceProblem,
    Investigation,
)
from .observability import get_logger, setup_observability
from .tools import dynatrace_api, kbgraph, kbgraph_mcp, teams

_log = get_logger(__name__)

# A REGUA vive no PACOTE (rca_agent/criticidade.py) e vai para a imagem com o `pip install`.
# Importada, nunca reimplementada: o autoteste (scripts/criticidade_regua.py) e a validacao contra
# o ServiceNow rodam sobre este mesmo modulo.
#
# Ela ja morou em scripts/, fora do pacote, e cada forma de acha-la falhou em producao, sempre com
# deploy verde, imagem certa e pod no ar, e TODO card saindo sem nivel:
#   - caminho calculado por `Path(__file__).parents[2]` aponta para site-packages na imagem, onde
#     nao ha scripts/;
#   - o .dockerignore exclui scripts/. Um template de build que ignorava o .dockerignore escondia
#     isso; quando o build passou a respeita-lo, a imagem subiu sem regua.
# Dentro do pacote nao ha caminho a calcular nem template de que depender.
#
# A ausencia continua sendo degradacao silenciosa (o filtro do Teams falha aberto), entao o
# unico jeito de saber e EXECUTAR o import dentro do pod.
try:
    from . import criticidade                           # noqa: E402
except Exception as _exc:                               # noqa: BLE001
    criticidade = None                                  # type: ignore[assignment]
    _log.warning("regua de criticidade indisponivel (%s) -- cards sairao SEM nivel", _exc)


def _g(rec: dict, *keys: str, default: str = "") -> str:
    for k in keys:
        v = rec.get(k)
        if v not in (None, ""):
            return str(v)
    return default


def to_problem(rec: dict) -> DynatraceProblem:
    ids = rec.get("affected_entity_ids") or rec.get("dt.davis.affected_entities") or []
    ids = [str(x) for x in ids] if isinstance(ids, list) else []
    names = rec.get("affected_entity_names") if isinstance(rec.get("affected_entity_names"), list) else []
    types = rec.get("affected_entity_types") if isinstance(rec.get("affected_entity_types"), list) else []
    entities = [
        AffectedEntity(
            entity_id=eid,
            name=str(names[i]) if i < len(names) and names[i] else eid,   # nome real; se faltar, cai no id
            type=str(types[i]).split(".")[-1].upper() if i < len(types) else "",  # dt.entity.service -> SERVICE
        )
        for i, eid in enumerate(ids[:10])
    ]
    mz = rec.get("management_zones")
    zones = [str(z) for z in mz] if isinstance(mz, list) else []

    start = None
    sv = _g(rec, "event.start")
    if sv:
        try:  # Dynatrace envia UTC (ISO c/ nanossegundos) -> converte p/ o fuso de exibição (BRT)
            offset = get_config().alerts.teams.tz_offset_hours
            start = (datetime.fromisoformat(sv[:19]).replace(tzinfo=timezone.utc)
                     .astimezone(timezone(timedelta(hours=offset))))
        except ValueError:
            start = None

    env = (get_config().settings.dynatrace_env_url or "").rstrip("/")
    eid = _g(rec, "event.id")
    url = f"{env}/ui/apps/dynatrace.davis.problems/problem/{eid}" if env and eid else ""

    return DynatraceProblem(
        problem_id=_g(rec, "display_id", "event.id"),
        title=_g(rec, "event.name", default="(sem título)"),
        severity=_g(rec, "event.category"),
        status=_g(rec, "event.status"),
        management_zones=zones,
        root_cause=_g(rec, "root_cause_entity_name", "dt.davis.event.root_cause_relevant"),
        affected_entities=entities,
        start_time=start,
        url=url,
    )


def _parse_json(content: str) -> dict:
    """Extrai o objeto JSON da resposta do LLM, tolerando cercas ``` e texto ao redor.

    Robusto entre providers (OpenAI, Anthropic, ...): tenta json.loads direto e, se falhar,
    decodifica o primeiro objeto {...} balanceado via raw_decode (respeita chaves dentro de strings)."""
    content = content.strip()
    try:
        return json.loads(content)                    # caminho feliz: resposta é JSON puro
    except json.JSONDecodeError:
        pass
    start = content.find("{")                          # há prosa/cerca em volta: acha o 1º objeto
    if start != -1:
        try:
            obj, _ = json.JSONDecoder().raw_decode(content[start:])
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
    raise ValueError("Resposta do LLM não contém JSON válido.")


def _as_text(v: object) -> str:
    """Extrai texto de um valor que pode vir como str, dict ({'action'/'summary'/...}) ou outro.

    GPT-5.x às vezes embrulha itens de lista em objetos; isto normaliza para string."""
    if isinstance(v, str):
        return v
    if isinstance(v, dict):
        for k in ("action", "summary", "text", "description", "value"):
            if isinstance(v.get(k), str):
                return v[k]
        return "; ".join(str(x) for x in v.values() if isinstance(x, str)) or str(v)
    return str(v)


def _coerce_diagnosis(obj: dict) -> dict:
    """Normaliza a saída do LLM para o schema Diagnosis, tolerando variações entre modelos
    (ações como objetos, evidência como string, hypothesis como lista, confidence como texto).
    Evita cair na heurística só porque o modelo formatou o JSON de um jeito diferente."""
    out = dict(obj)

    h = out.get("hypothesis")
    if isinstance(h, (list, dict)):
        out["hypothesis"] = "; ".join(_as_text(x) for x in h) if isinstance(h, list) else _as_text(h)

    try:
        c = float(out.get("confidence"))
    except (TypeError, ValueError):
        c = 0.0
    out["confidence"] = min(max(c, 0.0), 1.0)

    acts = out.get("recommended_actions") or []
    if isinstance(acts, (str, dict)):
        acts = [acts]
    out["recommended_actions"] = [_as_text(a) for a in acts if a]

    evs = out.get("evidence") or []
    if isinstance(evs, dict):
        evs = [evs]
    norm: list[dict] = []
    for e in evs:
        if isinstance(e, dict):
            norm.append({"source": str(e.get("source", "dynatrace")), "ref": str(e.get("ref", "")),
                         "summary": _as_text(e.get("summary") or e.get("text") or e)})
        elif e:
            norm.append({"source": "dynatrace", "ref": "", "summary": _as_text(e)})
    out["evidence"] = norm

    dd = out.get("drilldown") or []            # cadeia causal (sintoma -> causa raiz), tolera variações
    if isinstance(dd, dict):
        dd = [dd]
    norm_dd: list[dict] = []
    for s in dd:
        if isinstance(s, dict):
            camada = s.get("camada") or s.get("layer") or s.get("nivel") or s.get("nível") or ""
            detalhe = s.get("detalhe") or s.get("detail") or s.get("descricao") or s.get("descrição")
            norm_dd.append({"camada": str(camada), "detalhe": _as_text(detalhe or s)})
        elif s:
            norm_dd.append({"camada": "", "detalhe": _as_text(s)})
    out["drilldown"] = norm_dd
    return out


def _affected_ids(rec: dict) -> list[str]:
    """IDs das entidades afetadas do problem (para filtrar logs/eventos/spans)."""
    aff = rec.get("affected_entity_ids") or rec.get("dt.davis.affected_entities") or []
    return [str(x) for x in aff] if isinstance(aff, list) else []


def _window(rec: dict) -> tuple[str, dict]:
    """Janela DQL do incidente: event.start ± window_padding_min. Para problems FECHADOS,
    limita a window_max_hours (evita varredura enorme); para ACTIVE, vai até agora + padding.
    Devolve (timeframe_dql, meta_p/_contexto)."""
    depth = get_config().alerts.depth
    pad = timedelta(minutes=depth.window_padding_min)
    sv = _g(rec, "event.start")
    try:
        start = datetime.fromisoformat(sv[:19]).replace(tzinfo=timezone.utc)
    except ValueError:                     # sem start confiável -> janela relativa curta
        rel = f"from:now()-{depth.window_max_hours}h"
        return rel, {"relative": rel}
    frm = start - pad
    if _g(rec, "event.status") == "ACTIVE":
        to = datetime.now(timezone.utc) + pad
    else:
        to = start + timedelta(hours=depth.window_max_hours)

    def _iso(d: datetime) -> str:
        return d.strftime("%Y-%m-%dT%H:%M:%S.000Z")

    return f'from:"{_iso(frm)}", to:"{_iso(to)}"', {"from": _iso(frm), "to": _iso(to)}


def _namespace(rec: dict) -> str | None:
    """Namespace k8s do problem (p/ escopar logs de ERRO à entidade afetada, não ao tenant todo)."""
    ns = rec.get("k8s.namespace.name")
    if isinstance(ns, list) and ns:
        return str(ns[0])
    return str(ns) if isinstance(ns, str) and ns else None


def _enrich(rec: dict) -> dict:
    """Investiga o incidente ADAPTANDO-SE ao tipo (recipe por event.name): janela REAL + logs de ERRO
    ESCOPADOS, saúde/infra, eventos, mudanças e — p/ tipos ERROR/SLOWDOWN/custom — requisições falhas,
    exceptions, stacktrace e baseline de 7 dias. Tudo EM PARALELO.

    Respeita os toggles de depth (alerts.yaml) e o recipe (recipes.select_recipe). Cada coleta degrada
    graciosamente (retorna vazio), então o contexto sempre contém ao menos o problem."""
    depth = get_config().alerts.depth
    ids = _affected_ids(rec)
    names = rec.get("affected_entity_names") if isinstance(rec.get("affected_entity_names"), list) else []
    types = rec.get("affected_entity_types") if isinstance(rec.get("affected_entity_types"), list) else []
    timeframe, window = _window(rec)
    service_ids = [i for i in ids if i.startswith("SERVICE-")]
    host_ids = [i for i in ids if i.startswith("HOST-")]
    namespace = _namespace(rec)
    recipe = recipes.select_recipe(_g(rec, "event.name"), _g(rec, "event.category"))

    # Resolve serviço(s) reais + workload/namespace k8s via spans. Se o alerta NÃO tem SERVICE concreto
    # (CUSTOM_ALERT/ambiente), resolve pelo NOME/DESCRIÇÃO (ex.: Hikari → core-checkout) e INJETA os serviços
    # resolvidos — assim os coletores span-based E a correlação de deploy passam a funcionar p/ alertas custom.
    service_k8s: list[dict] = []
    try:
        if service_ids:
            service_k8s = dynatrace_api.fetch_service_k8s(service_ids, timeframe)
        elif depth.fetch_changes:
            service_k8s = dynatrace_api.resolve_services_by_hint(
                _g(rec, "event.name"), str(rec.get("event.description") or ""), timeframe)
    except Exception as exc:  # noqa: BLE001 — best-effort
        _log.warning("resolução de serviço falhou: %s", exc)

    if not service_ids:  # alerta custom/ambiente: injeta os serviços resolvidos p/ os coletores rodarem
        resolved = list(dict.fromkeys(str(r["service"]) for r in service_k8s if r.get("service")))[:5]
        if resolved:
            service_ids = resolved
            ids = list(dict.fromkeys(ids + resolved))
            namespace = namespace or next((r["namespace"] for r in service_k8s if r.get("namespace")), None)

    # Deploy ESCOPADO ao workload do serviço afetado — span-resolved + `related_entity_names` do Davis (fonte
    # primária de workloads correlacionados; a lista é ruidosa — ns/cluster/processo — mas o match por
    # k8s.workload.name filtra o ruído). NÃO namespace-wide (fim da repetição).
    related_txt = " ".join(str(x) for x in (rec.get("related_entity_names") or []))
    related_wl = list(dict.fromkeys(re.findall(r"[a-z][a-z0-9]+(?:-[a-z0-9]+)+", related_txt.lower())))
    deploy_workloads = list(dict.fromkeys(
        [r["workload"] for r in service_k8s if r.get("workload")] + related_wl))[:8]
    # A namespace ONDE o serviço afetado falhou, por workload (dos spans). Serve para descartar o
    # deploy do MESMO Deployment em outra namespace (blue/green) -- ver `_na_namespace_do_alerta`.
    ns_do_alerta: dict[str, set[str]] = {}
    for r in service_k8s:
        if r.get("workload") and r.get("namespace"):
            ns_do_alerta.setdefault(str(r["workload"]), set()).add(str(r["namespace"]))
    # RCA do próprio Davis (root_cause_entity_name) — corrobora/ancora o diagnóstico do LLM.
    davis_rc = rec.get("root_cause_entity_name")
    davis_root_cause = str(davis_rc[0] if isinstance(davis_rc, list) and davis_rc else davis_rc or "").strip()

    tasks: dict[str, Callable[[], Any]] = {}
    if depth.fetch_logs:
        # BUG FIX: escopa os logs de ERRO à entidade (namespace k8s; senão entidades) — sem isso, o
        # ruído de nuvem de outros apps do ambiente contaminava TODO alerta.
        tasks["error_logs"] = lambda: dynatrace_api.fetch_error_logs(
            timeframe, limit=depth.max_spans, namespace=namespace, entity_ids=(None if namespace else ids))
        if ids:
            tasks["events"] = lambda: dynatrace_api.fetch_events(ids, timeframe, limit=depth.max_spans)
    if depth.fetch_traces and ids and not recipe.pula_base("spans"):
        tasks["spans"] = lambda: dynatrace_api.fetch_spans(ids, timeframe, limit=depth.max_spans)
    # METRICAS DA PROPRIA ENTIDADE, para o afetado que NAO e serviço nem host.
    #
    # Todo o resto deste bloco filtra por SERVICE-* ou HOST-*. Um alerta de recurso de NUVEM
    # (CUSTOM_DEVICE-*: App Service, plano, APIM, Cognitive Services) nao casa em nenhum
    # coletor -- sem spans, sem exceção, sem pod -- e o diagnóstico saía com 1 sinal.
    #
    # Num alerta "Azure App Service memory percentage", a entidade tinha várias métricas com
    # dado, incluindo a do próprio alerta, e nenhuma era lida.
    outras = [i for i in ids if not i.startswith(("SERVICE-", "HOST-"))]
    if depth.fetch_infra and outras:
        tasks["entity_metrics"] = lambda: dynatrace_api.fetch_entity_metrics(outras, timeframe)

    # CUSTOM_ALERT DE ESCOPO AMBIENTE. Sao centenas num trimestre, a maioria o MESMO alerta e
    # quase todos sem tocar entidade alguma. Sem SERVICE nao ha service_health, e a regua
    # devolvia `nao_avaliada` -- ou seja, o alerta que mais vira incidente num tenant era o que
    # a regua nao olhava. A definicao do alerta (DQL + limiar) esta no dt.davis.events e
    # e re-executavel; ver fetch_custom_alert_definicao.
    #
    # Roda no MESMO pool dos outros: e uma consulta a mais, em paralelo, nao latencia somada.
    if _g(rec, "event.category") == "CUSTOM_ALERT" and not service_ids:
        nome_do_alerta = _g(rec, "event.name") or str(rec.get("title") or "")
        tasks["custom_alert"] = lambda: dynatrace_api.fetch_custom_alert_definicao(
            nome_do_alerta, timeframe, estrito=True)
    # `sem_base`: tipo sem sintoma de runtime (ex.: GMUD) nao paga a coleta mais cara.
    if depth.fetch_traces and service_ids and not recipe.pula_base("span_breakdown"):
        tasks["span_breakdown"] = lambda: dynatrace_api.fetch_span_breakdown(service_ids, timeframe)
    if depth.fetch_infra and service_ids:
        tasks["service_health"] = lambda: dynatrace_api.fetch_service_health(service_ids, timeframe, estrito=True)
        tasks["service_infra"] = lambda: dynatrace_api.fetch_service_infra(service_ids, timeframe)  # CPU/mem/GC dos processos por trás do serviço
    if depth.fetch_infra and host_ids:
        tasks["host_health"] = lambda: dynatrace_api.fetch_host_health(host_ids, timeframe)
    if depth.fetch_changes:
        tasks["changes"] = lambda: dynatrace_api.fetch_change_events(timeframe)
        if deploy_workloads:  # deploys DO SERVIÇO afetado (escopado ao workload) — sem namespace-wide
            tasks["recent_deploys"] = lambda: dynatrace_api.fetch_recent_deploys(
                [], workloads=deploy_workloads, window_hours=depth.deploy_window_hours)
        if namespace or deploy_workloads:  # eventos k8s de FALHA (crashloop/OOM/probe/scheduling)
            tasks["k8s_events"] = lambda: dynatrace_api.fetch_k8s_events(
                [namespace] if namespace else [], workloads=deploy_workloads, timeframe=timeframe)
    # A CURVA que estourou o limiar, para alerta custom. Nao depende de SERVICE resolvido: a
    # metrica vem do proprio texto do alerta, entao funciona onde os coletores span-based nao.
    if _g(rec, "event.category") == "CUSTOM_ALERT":
        _desc = str(rec.get("event.description") or "")
        if dynatrace_api.metrica_do_alerta(_desc):
            tasks["serie_do_alerta"] = lambda: dynatrace_api.fetch_serie_do_alerta(_desc, timeframe)
    if depth.fetch_baseline:  # VOLUME DE RECORRÊNCIA (quantas vezes o alerta já abriu no período) — universal
        tasks["recurrence"] = lambda: dynatrace_api.fetch_recurrence(
            _g(rec, "event.name"), ids, days=depth.recurrence_days)
        tasks["recurrence_series"] = lambda: dynatrace_api.fetch_recurrence_series(  # série diária p/ sparkline
            _g(rec, "event.name"), ids, days=7)
    # Coletores EXTRAS por tipo (span-based): só quando o recipe pede E há serviço afetado.
    if service_ids:
        if depth.fetch_traces_detail and recipe.wants(recipes.FAILING_REQUESTS):
            tasks["failing_requests"] = lambda: dynatrace_api.fetch_failing_requests(
                service_ids, timeframe, limit=depth.max_traces)
            tasks["downstream"] = lambda: dynatrace_api.fetch_downstream_targets(service_ids, timeframe)
        if depth.fetch_traces_detail and recipe.wants(recipes.FAILURE_SIGNATURES):
            tasks["failure_signatures"] = lambda: dynatrace_api.fetch_failure_signatures(service_ids, timeframe)
        if depth.fetch_exceptions and recipe.wants(recipes.EXCEPTIONS):
            tasks["exceptions"] = lambda: dynatrace_api.fetch_exceptions(service_ids, timeframe)
        if depth.fetch_exceptions and recipe.wants(recipes.STACKTRACE):
            tasks["stacktrace"] = lambda: dynatrace_api.fetch_stacktrace(service_ids, timeframe)
        if depth.fetch_exceptions and recipe.wants(recipes.EXCEPTION_EVENTS):
            tasks["exception_events"] = lambda: dynatrace_api.fetch_exception_events(service_ids, timeframe)
        if depth.fetch_baseline and recipe.wants(recipes.BASELINE):
            tasks["baseline"] = lambda: dynatrace_api.fetch_baseline(service_ids, days=depth.baseline_days, estrito=True)

    # NAO HA MAIS a PERGUNTA ABERTA ao /api/chat do grafo. Ela custava uma dezena de tools e
    # centenas de milhares de tokens POR ALERTA no lado do grafo, ate 60 s, e a resposta nao
    # chegava ao card -- so ao payload do LLM, no fim da fila. O unico uso que virava DECISAO era
    # o +1 "servico sustenta jornada" da regua, que saiu: boa parte das faixas de producao so
    # existia por ele, e a maioria dos +1 citava jornada de teste.
    # O grafo continua entrando pelo casamento EXATO por codigo (fase 2, abaixo).

    results: dict = {}
    coleta: dict[str, str] = {}            # status POR SINAL (ver _classifica_falha)
    if tasks:                              # roda todas as coletas concorrentes (I/O-bound)
        # TETO de concorrência. `len(tasks)` chega a ~12, e doze conexões HTTPS simultâneas
        # contra o mesmo tenant é pressão que não compra nada: as consultas leves voltam em
        # 1-2s e as pesadas viram fila no Grail de qualquer jeito. Seis mantém o paralelismo
        # onde ele importa (I/O) sem transformar cada diagnóstico num mini teste de carga.
        # CADA COLETOR CRONOMETRADO. Este laco e o unico lugar onde o RCA fala com fora --
        # Dynatrace, Grail, grafo -- e a coleta e best-effort: uma falha vira WARNING e o
        # diagnostico segue MAIS RASO, sem ninguem saber. Ja houve `coleta 'changes' falhou:
        # timeout de 60s` se repetindo num tenant sem metrica nenhuma disso.
        # Degradacao silenciosa e o comportamento certo aqui; invisibilidade nao e.
        def _cronometrado(nome, fn):
            def dentro():
                t0 = _tempo.time()
                try:
                    r = fn()
                    _dependencia(nome, _tempo.time() - t0, True)
                    return r
                except Exception:
                    _dependencia(nome, _tempo.time() - t0, False)
                    raise
            return dentro

        with ThreadPoolExecutor(max_workers=min(len(tasks), 6)) as ex:
            # `copy_context().run`: a thread do pool NAO herda o contexto de quem submete. Sem
            # isto, o `dependencia.falhou` saia sem trace (o span do diagnostico ficava para
            # tras) e o `proposito()` do LLM, que e ContextVar, chegava vazio. Um contexto por
            # tarefa, copiado na hora do submit.
            futures = {ex.submit(contextvars.copy_context().run, _cronometrado(key, fn)): key
                       for key, fn in tasks.items()}
            for fut in as_completed(futures):
                key = futures[fut]
                try:
                    val = fut.result()
                    results[key] = val
                    coleta[key] = "ok" if val else "vazio"
                except Exception as exc:   # noqa: BLE001 — coleta best-effort, não quebra o fluxo
                    coleta[key] = _classifica_falha(exc)
                    _log.warning("coleta '%s' falhou: %s", key, exc)
    for sinal in _COLETORES_POSSIVEIS:     # o que NAO foi nem pedido (depth ou recipe desligou)
        coleta.setdefault(sinal, "desligado")

    context: dict = {
        "problem": rec,
        "affected_entities": [
            {"id": i,
             "name": names[n] if n < len(names) else None,
             "type": types[n] if n < len(types) else None}
            for n, i in enumerate(ids)
        ],
        "window": window,
        "recipe": recipe.key,              # tipo de investigação escolhido (p/ log/rastreio)
        "_focus": recipe.focus,            # ênfase injetada no prompt do diagnóstico (privado)
        "service_workloads": deploy_workloads,  # workloads k8s do(s) serviço(s) afetado(s) — casa deploy↔serviço
        "service_ids": service_ids,          # serviços efetivos (incl. resolvidos) — p/ impacto de deploy
    }
    if davis_root_cause:                   # RCA do próprio Davis (corrobora/ancora o LLM)
        context["davis_root_cause"] = davis_root_cause
    context["coleta"] = coleta             # #2: o que rodou, o que veio vazio e o que nem rodou
    for key, val in results.items():       # só anexa coletas não-vazias (mantém o contexto enxuto)
        if val:
            context[key] = val
    if context.get("recent_deploys"):
        context["recent_deploys"] = _na_namespace_do_alerta(context["recent_deploys"], ns_do_alerta, "owner")
    # #9: UMA linha por incidente, parseavel, para agregar qualidade POR TIPO depois. Antes o
    # recipe so aparecia no texto do card ("investigacao tipo X"), que e fragil de extrair.
    _log.info("rca.coleta problem=%s recipe=%s %s",
              _g(rec, "display_id") or _g(rec, "event.id") or "-", recipe.key,
              " ".join("%s=%s" % (k, v) for k, v in sorted(coleta.items())))

    # ESTADO de deploy p/ a IA DECIDIR correlacionar ou NÃO (sempre, mesmo sem deploy recente): versão em
    # produção + idade + tipo da última mudança (troca/restart/estável) + gap ao problem. Inclui workloads de
    # DEPENDÊNCIAS (downstream resolvido) além do afetado. Best-effort, 1 consulta.
    if depth.fetch_changes and deploy_workloads:
        try:
            pstart = datetime.fromisoformat(str(_g(rec, "event.start"))[:19]).replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            pstart = None
        dep_wl = [w for d in (context.get("downstream") or []) for w in (d.get("callee_workloads") or [])]
        afetados = set(deploy_workloads)
        dc_wl = list(dict.fromkeys(list(deploy_workloads) + dep_wl))[:12]
        try:
            dctx = dynatrace_api.fetch_deploy_context(dc_wl, pstart, window_hours=depth.deploy_window_hours)
        except Exception as exc:  # noqa: BLE001 — best-effort
            _log.warning("deploy_context falhou: %s", exc)
            dctx = []
        dctx = _na_namespace_do_alerta(dctx, ns_do_alerta, "workload")
        for d in dctx:
            d["papel"] = "afetado" if d.get("workload") in afetados else "dependencia"
        if dctx:
            context["deploy_context"] = dctx

    # REPO DO ALERTA pela IMAGEM do deploy -- antes do casamento exato, que passa a filtrar por ele.
    #
    # O mesmo FQCN e o mesmo path existem em forks de repo (o mesmo `Service#metodo` em 3 repos), e
    # o nome do Deployment não diz o repo. A IMAGEM que roda na namespace do alerta diz -- o repo
    # certo, que o self-healing só achava por símbolo, minutos depois. Num tenant grande, a maioria
    # casa pelo nome exato, uma parte pelo normalizado ou por sufixo (provável); o resto é infra ou
    # repo fora do grafo.
    #
    # Os TRÊS passos do grafo (repo pela imagem, casamento exato, consultas estruturadas) perguntam
    # `kbgraph.disponivel()`: uma falha de rede em qualquer um pausa os seguintes -- e os dos próximos
    # alertas -- por 60 s. Era a pergunta em prosa, na fase 1, que fazia esse papel.
    if kbgraph.disponivel():
        alvo = next((d for d in context.get("deploy_context") or []
                     if d.get("papel") == "afetado" and d.get("imagem")), None)
        if alvo:
            rr = kbgraph.repo_pela_imagem(str(alvo["imagem"]))
            if rr:
                context["repo_resolvido"] = {**rr, "imagem": alvo["imagem"],
                                              "workload": alvo.get("workload"), "ns": alvo.get("ns")}

    # CASAMENTO EXATO no Knowledge Graph irmão -- SEGUNDO PASSO, de propósito.
    #
    # Não pode rodar no pool acima porque as PISTAS que ele usa (a exceção e o endpoint que
    # falharam) saem de `failure_signatures`, que é um dos coletores daquele pool. Rodar em
    # paralelo perguntaria ao grafo sem saber o que perguntar.
    #
    # A correlação é por IDENTIDADE DE CÓDIGO, nunca por entidade do Dynatrace: o grafo não
    # ingere nada do Dynatrace e não deve. Ele conhece `com.x.y.Z.metodo` e
    # `getPartnersByShopCode`; o Dynatrace nos dá exatamente esses dois.
    #
    # Custo: rotas determinísticas (índice full-text + match por id), milissegundos. Se o
    # grafo não existe, `enabled()` é False e nem tenta. Nada aqui levanta exceção.
    #
    # LIGA SOZINHO quando o grafo é instalado depois: quem grava GRAPH_API_URL no
    # Secret do agente é o deploy do grafo, com rollout.
    #
    # Se o grafo estiver fora, `code_context` para na PRIMEIRA falha de rede (ver kbgraph._FALHOU):
    # sao rotas de 6 s, e a fase 2 nao paga mais que uma.
    if kbgraph.disponivel():
        kb = kbgraph.pistas_do_contexto(context, names)
        if kb:
            context.setdefault("kbgraph", {}).update(kb)

    # CONSULTAS ESTRUTURADAS ao graph-mcp -- raio de impacto e o que mudou no repo -- só quando o repo
    # do alerta pode ser AFIRMADO (`_repo_afirmavel`). JSON determinístico, sem LLM: o mesmo dado que a
    # pergunta aberta custava centenas de milhares de tokens para devolver em prosa.
    alvo_repo = _repo_afirmavel(context)
    if alvo_repo and kbgraph_mcp.enabled() and kbgraph.disponivel():
        context.update(_grafo_estruturado(alvo_repo[0]))
    # "Sem dado de: grafo de código (fora do ar)" no card -- no lugar do `kbgraph_chat=timeout`.
    if kbgraph.enabled() and not kbgraph.disponivel():
        coleta["grafo"] = "fora"

    # CAUSALIDADE de deploy (antes do LLM p/ ele usar): se há deploy do serviço afetado, compara erro/p50
    # depois vs D-1/D-7. Uma consulta extra, só quando há deploy. Best-effort.
    deps = context.get("recent_deploys") or []
    if deps and service_ids:
        recent = max(deps, key=lambda x: str(x.get("deploy_em") or ""))
        try:
            dts = datetime.fromisoformat(str(recent.get("deploy_em"))[:19]).replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            dts = None
        try:
            imp = dynatrace_api.fetch_deploy_impact(service_ids[:5], dts,
                                                    win_h=int(depth.deploy_proximity_hours) or 2)
        except Exception as exc:  # noqa: BLE001
            _log.warning("deploy_impact falhou: %s", exc)
            imp = {}
        if imp:
            context["deploy_impact"] = {**imp, "workload": recent.get("owner"), "versao": recent.get("versao")}

    # IMPACTO NO NEGÓCIO (bizevents): o throughput de negócio do workload afetado caiu durante o incidente vs a
    # mediana sazonal (mesma hora, 7d)? Responde 'quanto o negócio parou'. Ancora no INÍCIO do problem. Best-effort.
    if depth.fetch_changes and deploy_workloads:
        try:
            pstart = datetime.fromisoformat(str(_g(rec, "event.start"))[:19]).replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            pstart = None
        try:
            biz = dynatrace_api.fetch_business_impact(deploy_workloads, pstart)
        except Exception as exc:  # noqa: BLE001 — best-effort
            _log.warning("business_impact falhou: %s", exc)
            biz = {}
        if biz:
            context["business_impact"] = biz

    # MOTIVO da falha via bizevents (uso do cliente): junta os bizevents das requisições que FALHARAM (por
    # trace.id, que os failing_requests já trazem) e extrai só a mensagem de erro do response.body. Best-effort.
    fr = context.get("failing_requests") or []
    tids = list(dict.fromkeys(str(x.get("trace.id")) for x in fr if x.get("trace.id")))
    if service_ids:                                # amplia o conjunto de trace.ids falhos p/ o join (cross-layer)
        try:
            tids = list(dict.fromkeys(tids + dynatrace_api.fetch_failed_trace_ids(service_ids, timeframe)))
        except Exception as exc:  # noqa: BLE001
            _log.warning("failed_trace_ids falhou: %s", exc)
    if tids or deploy_workloads:
        try:
            fp = dynatrace_api.fetch_failure_payloads(tids, workloads=deploy_workloads, timeframe=timeframe)
        except Exception as exc:  # noqa: BLE001 — best-effort
            _log.warning("failure_payloads falhou: %s", exc)
            fp = []
        if fp:
            context["failure_payloads"] = fp
    return context


def _na_namespace_do_alerta(linhas: list[dict], ns_do_alerta: dict[str, set[str]], chave: str) -> list[dict]:
    """Por workload com namespace CONHECIDA, fica só com as linhas de deploy daquela namespace.

    O mesmo Deployment roda em várias namespaces com versões e até repos diferentes (blue/green).
    O deploy de `app-green` às 15h não explica o alerta de `app`. Workload
    sem namespace conhecida, ou sem NENHUMA linha na namespace do alerta, mantém tudo: o filtro só
    corta quando há a linha certa para ficar no lugar."""
    if not ns_do_alerta:
        return linhas
    com_a_certa = {str(x.get(chave)) for x in linhas
                   if str(x.get("ns") or "") in ns_do_alerta.get(str(x.get(chave)), set())}
    return [x for x in linhas
            if str(x.get(chave)) not in com_a_certa
            or str(x.get("ns") or "") in ns_do_alerta.get(str(x.get(chave)), set())]


def _classifica_falha(exc: Exception) -> str:
    """Traduz a excecao de uma coleta no MOTIVO, nao so em "falhou".

    A diferenca e material para o diagnostico: um `failing_requests` vazio porque a consulta rodou
    e nao achou nada AUTORIZA dizer "nao houve requisicao falha"; vazio porque o token nao tem
    `spans:read` NAO autoriza -- e antes desta mudanca os dois chegavam iguais ao LLM (ausentes).
    """
    t = str(exc).lower()
    if "403" in t or "forbidden" in t or "permission" in t or "scope" in t or "insufficient" in t:
        return "sem_permissao"
    if "401" in t or "unauthorized" in t or "token" in t:
        return "sem_credencial"
    if "timeout" in t or "timed out" in t:
        return "timeout"
    return "erro"


# Todo sinal que PODE existir num contexto. Serve para dizer "desligado" em vez de simplesmente
# omitir: sem esta lista o LLM nao consegue separar "o coletor rodou e nao achou" de "este tipo de
# alerta nem pede esse coletor".
_COLETORES_POSSIVEIS = (
    "error_logs", "events", "spans", "span_breakdown", "service_health", "service_infra",
    "host_health", "changes", "recent_deploys", "k8s_events", "recurrence", "recurrence_series",
    "failing_requests", "downstream", "failure_signatures", "exceptions", "stacktrace",
    "exception_events", "baseline", "serie_do_alerta",
    "custom_alert", "entity_metrics",
)


def _coletores_sem_status(tasks_conhecidos: set) -> set:
    """Coletor que existe em `tasks` e NAO esta em _COLETORES_POSSIVEIS nunca recebe status.

    Existe porque a lista e escrita a mao e o codigo ganha coletor novo: sem esta checagem ela
    apodrece em silencio, e o sinal novo fica invisivel no mapa `coleta` -- de volta ao problema
    que o mapa veio resolver. Usada pelo teste; barata o bastante para rodar sempre.
    """
    return tasks_conhecidos - set(_COLETORES_POSSIVEIS)


def _diagnose_llm(context: dict) -> Diagnosis:
    """Diagnóstico via cadeia de LLMs (primário -> reserva), fundamentado no contexto do Dynatrace.
    Ensina o roteiro de 7 passos ADAPTÁVEL por tipo (focus vem do recipe em context['_focus'])."""
    from .llm import invoke_chat

    depth = get_config().alerts.depth
    lang = get_config().alerts.teams.language or "pt-BR"
    focus = context.get("_focus") or ""
    system = (
        "Você é um SRE sênior fazendo a ANÁLISE DE CAUSA RAIZ de um incidente em produção. Recebe dados "
        "REAIS do Dynatrace que VOCÊ JÁ COLETOU. O mapa `coleta` diz o que ACONTECEU com cada sinal: "
        "'ok' (veio dado), 'vazio' (a consulta RODOU e não achou nada — a ausência é FATO e você "
        "PODE afirmá-la), 'sem_permissao'/'sem_credencial'/'timeout'/'erro' (NÃO rodou — a ausência "
        "NÃO é fato; declare como limite do dado) e 'desligado' (este tipo de alerta dispensa o "
        "sinal). NUNCA conclua 'não houve X' a partir de um sinal que não rodou. "
        "Sinais disponíveis (podem faltar; use os presentes): "
        "problem + entidades afetadas + janela; error_logs (logs de ERRO ESCOPADOS à entidade — se vierem "
        "marcados '_escopo: ambiente' NÃO são necessariamente da entidade afetada, trate com cautela); "
        "service_health (golden signals: falhas, tempo de resposta, requisições); host_health (CPU/mem do "
        "host); k8s_events (eventos KUBERNETES de FALHA: crashloop/OOMKilled/Unhealthy=probe/FailedScheduling "
        "— se há OOMKilled/CrashLoop, a causa é o pod/recursos, não o código da aplicação); "
        "service_infra (CPU/mem/GC dos processos); span_breakdown (p50/p90/máx e falhas por "
        "span.name — QUAL endpoint está lento); failing_requests (as requisições que FALHARAM: trace.id, "
        "endpoint, status HTTP, duração, code.namespace/function e server.address = destino downstream); "
        "downstream (destinos das chamadas que FALHARAM: server.address + status HTTP + a EXCEÇÃO REAL do "
        "serviço CALLEE — se o callee tem a exceção de origem, a CAUSA RAIZ está DOWNSTREAM, não no serviço "
        "afetado; diga isso explicitamente); "
        "exceptions (assinatura de falha agregada: code.namespace/function + status × contagem); "
        "exception_events (EXCEÇÕES REAIS dos spans: exception.type + exception.message × contagem — "
        "SEMPRE cite a classe e a MENSAGEM real da exceção quando presentes, ex.: pool/timeout de conexão); "
        "failure_signatures (CORRELAÇÃO por assinatura: serviço · endpoint · código HTTP · exceção × contagem — "
        "use p/ dizer QUAL endpoint falhou, com QUE código e QUE exceção; a exceção já vem com a CAUSA "
        "priorizada sobre wrappers de framework); "
        "stacktrace (code.call_stack + root_cause: o último 'Caused by:' = a exceção de ORIGEM da cadeia); "
        "baseline (falhas/requisições por dia nos últimos dias + "
        "failure_rate_avg_pct — p/ dizer se é PICO NOVO ou CRÔNICO); recurrence (VOLUME DE RECORRÊNCIA: "
        "quantas vezes ESTE alerta já abriu em N dias — use p/ dizer se é crônico/recorrente ou pontual); "
        "changes (deploys na janela); "
        "impacto_codigo (quantos repos DEPENDEM deste no código e os mais acoplados — raio de impacto); "
        "mudancas_codigo (commits e PRs HUMANOS do repo nos últimos dias, lidos do ADO; correlação é "
        "TEMPORAL, não causal — e commit POSTERIOR ao 'desde' da versão em produção no deploy_context NÃO está "
        "em produção naquela namespace, então NÃO pode ser a causa); "
        "repo_resolvido (o REPOSITÓRIO DE CÓDIGO do serviço afetado, pelo nome da IMAGEM que roda na "
        "namespace do alerta: como=imagem|imagem-normalizada é certo e pode ser afirmado; "
        "como=imagem-sufixo vem com provavel=true — diga 'provável'); "
        "kbgraph (CONTEXTO DE CÓDIGO do Knowledge Graph do cliente — NÃO é Dynatrace. "
        "TRATE COMO EVIDÊNCIA A CITAR, não como conclusão: cite a classe, o arquivo e a linha pelo nome. "
        "A causa raiz é SUA conclusão a partir dos dados do Dynatrace; o grafo diz o que o código PODE "
        "fazer, nunca o que aconteceu. "
        "`code_for_failure` é o casamento exato por classe/método ou endpoint (com arquivo e linha); "
        "se vier `code_for_failure_repos` com mais de um repositório, são CANDIDATOS de repos diferentes "
        "com o mesmo código — NÃO afirme qual é; cite o arquivo/linha como 'em um destes repos'. "
        "`por_nome` é busca aproximada por nome (fraca); `grafo_tools` é só rastreio de como o grafo achou); "
        "davis_root_cause (a ENTIDADE que o PRÓPRIO Davis/Dynatrace apontou como causa raiz — trate como forte "
        "corroboração: se seu diagnóstico apontar outra coisa, explique por quê); "
        "deploy_impact (comparação do erro/latência do serviço DEPOIS do deploy vs D-1/D-7 sazonal — se "
        "'regressão confirmada', o deploy É a causa provável, com número: cite 'falha X%→Y%' e a versão); "
        "recent_deploys (deploys recentes via smartscape: workload/versão/quando — os marcados 'serviço "
        "afetado' são o deploy DA entidade afetada); "
        "deploy_context (ESTADO do deploy p/ VOCÊ DECIDIR correlacionar com o deploy OU NÃO — presente mesmo "
        "SEM deploy recente; por workload: versao em produção, idade_h (há quanto tempo essa versão roda), "
        "versao_anterior, evento ('troca'=versão nova subiu / 'restart'=MESMA versão, só reiniciou o pod, NÃO "
        "é deploy / 'estavel'=nada recente), gap_h (horas entre o deploy e o início do problem; + = ANTES, "
        "− = DEPOIS) e papel (afetado|dependencia). REGRA DE CORRELAÇÃO: trate o deploy como causa provável "
        "SOMENTE se evento=='troca' do workload AFETADO, com gap_h pequeno e ≥0 E regressão no deploy_impact. "
        "Se for 'restart', se a versão está ESTÁVEL há dias (idade_h alto), se gap_h é grande ou NEGATIVO "
        "(subiu DEPOIS do alerta), diga EXPLICITAMENTE que o deploy é IMPROVÁVEL como causa e POR QUÊ (ex.: "
        "'versão 2.24.3 em produção há 45d; o RS de 19/07 foi restart, não deploy'). Uma 'troca' recente de "
        "uma DEPENDÊNCIA (papel=dependencia) perto do início também é suspeita — mencione); "
        "business_impact (IMPACTO NO NEGÓCIO via eventos de negócio/bizevents — simulações, propostas, logins: "
        "variacao_pct do throughput na janela vs a mediana da MESMA hora nos últimos 7 dias, com situacao e os "
        "principais fluxos (tipos). Se 'queda de negócio confirmada/parcial', QUANTIFIQUE o impacto ao cliente no "
        "passo de sintoma/impacto, ex.: 'simulações caíram 87% durante o incidente'. Só vem quando há sinal "
        "claro; ausência NÃO significa 'sem impacto' — num incidente de erro o tráfego continua mas falha); "
        "failure_payloads (MOTIVO REAL da falha extraído do PAYLOAD dos eventos de negócio/bizevents das "
        "requisições que falharam — a mensagem/código de erro do response.body, ex.: erro de validação, "
        "regra de negócio, exceção; 'N× <mensagem>'. É a explicação mais direta do PORQUÊ e de POR QUE TANTAS "
        "falhas — cite a mensagem e a contagem no drilldown); "
        "e, quando "
        "presente, escalated_investigation (dados extras que você já buscou seguindo a trilha). "
        "ROTEIRO DE 7 PASSOS (adapte ao tipo; pule o que não se aplica): 1) detalhamento do evento; "
        "2) sintoma no serviço/endpoints; 3) classe/mensagem de exception; 4) stacktrace; 5) requisições/"
        "traces que falharam (endpoints percorridos, tempo, downstream); 6) infraestrutura (host/processo/"
        "pods); 7) comparativo com o baseline. "
        "Seu ÚNICO objetivo é EXPLICAR A CAUSA RAIZ no MAIOR nível de detalhe possível — NÃO sugira ações "
        "nem liste evidências avulsas. Faça um DRILLDOWN: uma cadeia causal do SINTOMA observável até a "
        "CAUSA RAIZ mais profunda que os dados permitem determinar. Gere JSON ESTRITO (objeto único) com: "
        "hypothesis (string, 1 linha: a causa raiz QUANTIFICADA — serviço + %/volume de falha ou latência "
        "+ endpoint real + mecanismo/exception; ex.: 'auth-svc: 247 falhas em 1.4k req (18%) no POST /token "
        "por TimeoutException ao Keycloak'. NUNCA só o nome do evento); "
        "confidence (número 0..1); "
        'drilldown (LISTA ORDENADA de 3 a 7 camadas, cada uma {"camada":"...","detalhe":"..."}). '
        "As camadas vão do sintoma ao fundo, ex.: Sintoma -> Serviço/entidade -> Endpoint/operação -> "
        "Exception/dependência -> Mecanismo -> Causa raiz. Em CADA 'detalhe' cite número/trecho CONCRETO "
        "dos dados (ex.: 'POST /quote/{id}/bestPrice falha 100% com HTTP 500 em ~7ms', "
        "'exception OncePerRequestFilter.doFilter ×19', 'p90 subiu de 406ms para 2,57s (+532%) no /token', "
        "'server.address=gw-kong', 'baseline: 96,9% de falha média em 7d -> crônico', 'failures 0 -> 247 "
        "após deploy 10:12'). Quando houver failing_requests, cite ao menos um trace.id inspecionado. "
        "Cada camada deve responder 'por que' a anterior aconteceu (5-porquês), até o mecanismo técnico. "
        "REGRA CRÍTICA: você JÁ investigou o Dynatrace — é PROIBIDO escrever que 'é preciso investigar/"
        "verificar/analisar no Dynatrace' (purepaths, breakdown, métricas, logs, traces, spans, timeline). "
        "Se a cadeia terminar em algo FORA da sua visibilidade (ex.: interior de banco/LDAP externo, "
        "fornecedor, sistema não instrumentado), a ÚLTIMA camada declara isso como fronteira da análise "
        "(não como tarefa para a pessoa). Fundamente-se APENAS nos dados fornecidos; não invente. "
        + (f"FOCO DESTE TIPO DE ALERTA: {focus} " if focus else "")
        + f"Escreva hypothesis e drilldown.detalhe em {lang}. Responda só com o JSON."
    )
    # Não manda chaves privadas (_focus etc.) ao modelo — já viraram instrução no system.
    public = {k: v for k, v in context.items() if not k.startswith("_")}
    payload = _prioritized_payload(public, depth.context_char_budget)  # prioriza sinais de alto valor
    resp = invoke_chat([("system", system), ("user", "Dados do Dynatrace:\n" + payload)])
    return Diagnosis(**_coerce_diagnosis(_parse_json(resp.content)))


# Ordem de PRIORIDADE do contexto p/ o LLM: se estourar o budget, dropa os de MENOR valor (spans/events
# crus) em vez de cortar cego o fim do JSON — assim causa/deploy/downstream/exceções nunca somem.
_CTX_PRIORITY = (
    "problem", "davis_root_cause", "business_impact", "failure_payloads", "deploy_impact", "deploy_context",
    "downstream", "failure_signatures",
    "exception_events", "exceptions", "stacktrace", "k8s_events", "service_health", "span_breakdown",
    # contexto de CÓDIGO do grafo irmão. Ficava no fim da fila, depois de spans/eventos crus, e
    # em incidente rico era o primeiro a ser cortado pelo budget -- sem log. É o único sinal que
    # diz ONDE no código; vem logo depois dos sinais de mecanismo do próprio Dynatrace.
    "repo_resolvido", "kbgraph", "mudancas_codigo", "impacto_codigo",
    "failing_requests", "service_infra", "host_health", "baseline", "recurrence", "changes", "recent_deploys",
    "serie_do_alerta", "coleta",
    "affected_entities", "window", "recipe", "error_logs", "spans", "events", "escalated_investigation",
    # métricas da própria entidade (recurso de nuvem, que não tem span nem exceção)
    "entity_metrics",
    # definição do custom alert (DQL + limiar), quando o alerta não toca entidade alguma
    "custom_alert",
)


def _prioritized_payload(public: dict, budget: int) -> str:
    """Serializa o contexto por PRIORIDADE, pulando as chaves que estourariam o budget (mantém as de maior
    valor). Evita o corte cego `[:budget]` que dropava silenciosamente as chaves finais em incidentes ricos."""
    keys = [k for k in _CTX_PRIORITY if k in public] + [k for k in public if k not in _CTX_PRIORITY]
    ordered: dict = {}
    cortadas: list[str] = []
    for k in keys:
        cand = {**ordered, k: public[k]}
        if ordered and len(json.dumps(cand, ensure_ascii=False, default=str)) > budget:
            cortadas.append(k)                          # pula a chave que estoura; segue com as mais prioritárias
            continue
        ordered = cand
    if cortadas:
        # Sinal coletado e NÃO mostrado ao LLM: antes isso era invisível, e o card parecia raso
        # sem ninguém saber que a evidência existia. Uma linha parseável por diagnóstico.
        _log.info("rca.payload_cortado budget=%d chaves=%s", budget, ",".join(cortadas))
    return json.dumps(ordered, ensure_ascii=False, default=str)[:budget]


def _fmt_num(v: object) -> str:
    """Formata número p/ exibição (separador de milhar pt-BR; 2 casas só quando fracionário)."""
    try:
        n = float(v)
    except (TypeError, ValueError):
        return str(v)
    s = f"{int(round(n)):,}" if (abs(n) >= 100 or n == int(n)) else f"{n:.2f}"
    return s.replace(",", ".")


def _dur_ms(ns: object) -> str:
    """Formata uma duração de span (nanossegundos no Grail) para 'X ms' legível."""
    try:
        return f"{_fmt_num(float(str(ns)) / 1e6)} ms"
    except (TypeError, ValueError):
        return _fmt_num(ns)


def _endpoint_label(context: dict) -> str:
    """Operação + exemplo REAL do endpoint (não o genérico 'POST'). Prefere '{método} {endpoint.name}'
    da 1ª requisição que falhou (failing_requests); cai para span.name do breakdown; senão ''."""
    for r in context.get("failing_requests") or []:
        ep = r.get("endpoint.name") or r.get("url.path")
        if ep:
            method = str(r.get("http.request.method") or "").strip()
            return f"{method} {ep}".strip()
    bd = context.get("span_breakdown") or []
    if bd and bd[0].get("span.name"):
        return str(bd[0]["span.name"])
    return ""


def _exc_label(e: dict) -> str:
    """Assinatura de exception legível: 'namespace.function' (ou só namespace se não houver função)."""
    ns = str(e.get("code.namespace") or "?")
    fn = e.get("code.function")
    return f"{ns}.{fn}" if fn else ns


def _heuristic_headline(rec: dict, context: dict) -> str:
    """Frase de causa raiz POPULADA a partir dos sinais coletados (sem LLM): serviço + falhas/%/volume +
    endpoint real + p90 + exception + baseline crônico. Usada quando o LLM está fora (modo degradado)."""
    name = _g(rec, "event.name", default="Problem")
    ae = context.get("affected_entities") or []
    svc = str((ae[0].get("name") or ae[0].get("id")) if ae else "").strip()
    sh = context.get("service_health") or {}
    bd = context.get("span_breakdown") or []
    ex = context.get("exceptions") or []
    parts: list[str] = []

    fails, reqs = sh.get("failures"), sh.get("requests")
    if fails and reqs and reqs.get("max"):
        pct = 100 * fails["max"] / reqs["max"] if reqs["max"] else 0
        parts.append(f"{_fmt_num(fails['max'])} falhas em {_fmt_num(reqs['max'])} req (~{_fmt_num(pct)}%)")
    elif fails:
        parts.append(f"{_fmt_num(fails['max'])} falhas/intervalo")
    elif sh.get("response_time"):
        parts.append(f"tempo de resposta máx {_fmt_num(sh['response_time']['max'] / 1000)} ms")

    ep = _endpoint_label(context)
    if ep:
        parts.append(f"no {ep}")
    if bd and bd[0].get("p90"):
        parts.append(f"p90 {_dur_ms(bd[0]['p90'])}")
    if ex:
        parts.append(f"exception {_exc_label(ex[0])}")
    bl = context.get("baseline") or {}
    rate = bl.get("failure_rate_avg_pct")
    if isinstance(rate, (int, float)) and rate >= 20:
        parts.append(f"padrão crônico (~{_fmt_num(rate)}% falha em {bl.get('days', 7)}d)")
    if not parts:  # tipos de recurso/infra
        hh, si = context.get("host_health") or {}, context.get("service_infra") or {}
        if hh.get("cpu"):
            parts.append(f"CPU do host máx {_fmt_num(hh['cpu']['max'])}%")
        elif si.get("cpu"):
            parts.append(f"CPU do processo máx {_fmt_num(si['cpu']['max'])}%")

    headline = f"{svc}: {name}" if svc else name
    return headline + (" — " + ", ".join(parts) if parts else "")


def _duration_label(rec: dict) -> str:
    """'Ativo há Xh Ym' para problems ACTIVE (de event.start até agora); '' se fechado/sem start."""
    if _g(rec, "event.status") != "ACTIVE":
        return ""
    try:
        start = datetime.fromisoformat(_g(rec, "event.start")[:19]).replace(tzinfo=timezone.utc)
    except ValueError:
        return ""
    mins = max(0, int((datetime.now(timezone.utc) - start).total_seconds() // 60))
    h, m = divmod(mins, 60)
    return f"{h}h {m}min" if h else f"{m}min"


# Sinais REAIS coletados do Dynatrace que embasam o diagnóstico (aparecem no card). Inclui `recurrence`
# (histórico do alerta) — é dado coletado, não invenção. NÃO conta: o `drilldown` (isso é a CONCLUSÃO, não
# evidência — senão todo card pareceria bem embasado) nem atributos do próprio evento (Categoria/Impacto/
# Ativo há, que vêm de graça no evento). Assim, um alerta com só recorrência = 1 sinal (não "0").
_EVIDENCE_SIGNALS = ("service_health", "service_infra", "host_health", "spans", "span_breakdown",
                     "failing_requests", "exceptions", "exception_events", "stacktrace",
                     "baseline", "error_logs", "failure_signatures", "recent_deploys", "recurrence",
    "downstream", "k8s_events", "deploy_impact", "failure_payloads", "entity_metrics",
                     # CONTA como sinal: quando o grafo responde, a evidência é de fato mais
                     # profunda -- e quando ele não existe, "média (3 sinais)" fica honesto em
                     # vez de esconder que faltava o contexto de código.
                     "kbgraph",
                     # A curva do alerta custom e dado coletado. O mapa `coleta` NAO entra:
                     # e metadado sobre a coleta, nao evidencia sobre o incidente.
                     "serie_do_alerta")


def _tem_sinal(context: dict, sinal: str) -> bool:
    """O sinal veio com EVIDÊNCIA, não só com uma chave preenchida.

    Só o `kbgraph` precisa de regra própria: `por_nome` é a busca aproximada (prefixo de cada
    pedaço do nome do pod, em OR) e não identifica código -- contá-la fazia qualquer card com o
    grafo ligado ganhar um sinal. Conta o casamento exato por código."""
    v = context.get(sinal)
    if sinal == "kbgraph":
        return bool(isinstance(v, dict) and v.get("code_for_failure"))
    return bool(v)


def _n_sinais(context: dict) -> int:
    return sum(1 for s in _EVIDENCE_SIGNALS if _tem_sinal(context, s))


def _evidence_depth(context: dict) -> str:
    """PROFUNDIDADE DA EVIDÊNCIA (determinística): quantos sinais REAIS o agente coletou p/ este incidente.
    Separada da CONFIANÇA NA CAUSA (auto-declarada pelo LLM): um alerta pode ter alta confiança numa
    afirmação rasa (ex.: 'memória a 96% > 95%') com evidência 'rasa'. Assim o card não mostra 93% ao lado
    de um card vazio sem qualificar. Devolve 'rasa|média|rica (N sinais)'."""
    n = _n_sinais(context)
    label = "rica" if n >= 5 else ("média" if n >= 2 else "rasa")
    txt = f"{label} ({n} {'sinal' if n == 1 else 'sinais'})"
    if n < 5 and (motivo := _por_que_raso(context)):
        # DIZER O MOTIVO importa: sem ele, quem lê um card magro conclui que o agente falhou.
        # Na maioria das vezes o agente fez o certo -- a entidade afetada é que não tem o que
        # coletar. Um recurso de nuvem não tem span, exceção nem pod; um serviço de banco não
        # tem repo no grafo. Card que não explica isso vira reclamação legítima.
        txt += f" — {motivo}"
    return txt


# Tipos de afetado que simplesmente NÃO possuem certos sinais. Não é falta de coleta: é
# ausência na origem. Um card de Azure App Service e outro de serviço de banco pareciam
# "capados" e estavam corretos para o que existia.
_SEM_SINAL_POR_TIPO = (
    ("CUSTOM_DEVICE-", "afetado é recurso de nuvem: não há spans, exceções nem pods a coletar"),
    ("AZURE_VM-", "afetado é VM de nuvem: sem spans nem exceções de aplicação"),
    ("CLOUD_APPLICATION-", "afetado é aplicação de nuvem: sinais de span/exceção podem não existir"),
)


def _por_que_raso(context: dict) -> str:
    """Explicação DETERMINÍSTICA de por que há poucos sinais. '' quando não há explicação óbvia."""
    ids = [e.get("id") or "" for e in (context.get("affected_entities") or []) if isinstance(e, dict)]
    for pref, motivo in _SEM_SINAL_POR_TIPO:
        if any(i.startswith(pref) for i in ids):
            return motivo
    if ids and all(i.startswith("SERVICE-") for i in ids) and not context.get("spans"):
        # serviço sem span costuma ser serviço de banco/fila: o Dynatrace mede a operação,
        # não a pilha de chamadas da aplicação
        return "serviço sem spans na janela (típico de banco/fila): sem exceção ou stacktrace a coletar"
    return ""


def _calibrated_confidence(llm_conf: float, context: dict) -> float:
    """CONFIANÇA CALIBRADA: a exibida NUNCA excede o que a evidência sustenta. Combina a confiança do LLM
    (insumo) com (1) a profundidade — teto por nº de sinais (rasa≤1→0.5; média 2-4→0.75; rica 5+→sem teto);
    e (2) se alcançou um MECANISMO concreto (exceção real, regressão de deploy, exceção do downstream,
    assinatura de falha) — sem mecanismo, teto 0.6. Efeito: card raso não sai com 90%; escalonar (mais
    sinais) CONQUISTA teto maior."""
    n = _n_sinais(context)
    cap = 0.5 if n <= 1 else (0.75 if n < 5 else 1.0)
    has_mechanism = bool(
        context.get("exception_events") or context.get("exceptions") or context.get("failure_signatures")
        or context.get("stacktrace") or context.get("downstream")
        or str((context.get("deploy_impact") or {}).get("situacao", "")).startswith("regress"))
    if not has_mechanism:
        cap = min(cap, 0.6)
    try:
        return round(min(float(llm_conf), cap), 2)
    except (TypeError, ValueError):
        return round(cap, 2)


def _build_metrics(rec: dict, context: dict) -> dict[str, str]:
    """Números determinísticos p/ o card (não dependem do LLM), a partir do que já foi coletado.

    Detalha o incidente seja qual for o tipo: volume de requisições, falhas, tempo de resposta
    (serviço) e CPU/memória (host), + usuários afetados. Reaproveita service_health/host_health."""
    m: dict[str, str] = {}
    if dur := _duration_label(rec):  # impacto: há quanto tempo o problem está ativo
        m["Ativo há"] = dur
    rc = context.get("recurrence") or {}   # VOLUME DE RECORRÊNCIA (crônico vs pontual)
    if rc.get("count"):
        n, dd = rc["count"], rc.get("days", 30)
        escopo = "mesma entidade" if rc.get("scoped") else "global"
        m["Recorrência"] = f"{_fmt_num(n)}× em {dd}d ({escopo})" if n > 1 else f"1ª vez em {dd}d"
    users = rec.get("dt.davis.affected_users_count")
    if isinstance(users, (int, float)) and users:
        m["Usuários afetados"] = _fmt_num(users)
    # Campos do EVENTO Davis — presentes em QUALQUER alerta (mesmo sem serviço: availability/custom-device).
    # Garante que todo card chegue com contexto, não só "Ativo há".
    if cat := _g(rec, "event.category"):
        m["Categoria"] = cat
    if (impact := rec.get("dt.davis.impact_level")):
        m["Impacto"] = ", ".join(impact) if isinstance(impact, list) else str(impact)
    ae = context.get("affected_entities") or []
    types_ = sorted({(e.get("type") or "").split(":")[-1].split(".")[-1] for e in ae if e.get("type")})
    if any(types_):
        m["Tipo de entidade"] = ", ".join(t for t in types_ if t)
    if ae:
        m["Entidades afetadas"] = _fmt_num(len(ae))
    if (rce := rec.get("root_cause_entity_name")):
        m["Causa raiz (Davis)"] = str(rce)
    evs = rec.get("dt.davis.event_ids")
    if isinstance(evs, list) and len(evs) > 1:
        m["Eventos correlacionados"] = _fmt_num(len(evs))
    sh = context.get("service_health") or {}
    hh = context.get("host_health") or {}
    si = context.get("service_infra") or {}
    bd = context.get("span_breakdown") or []
    bl = context.get("baseline") or {}
    reqs, fails = sh.get("requests") or {}, sh.get("failures") or {}
    if reqs.get("sum") is not None:            # TOTAL de requisições na janela
        m["Total de requisições (janela)"] = _fmt_num(reqs["sum"])
    if reqs.get("max") is not None:
        m["Requisições (pico/intervalo)"] = _fmt_num(reqs["max"])
    if fails.get("sum") is not None:           # QUANTAS afetadas = requisições que falharam na janela
        m["Requisições afetadas (janela)"] = _fmt_num(fails["sum"])
    if fails.get("max") is not None:
        m["Falhas (pico/intervalo)"] = _fmt_num(fails["max"])
    # ANÁLISE COMPARATIVA: failure rate da JANELA vs baseline de N dias + desvio (linhas separadas).
    rate_now = None
    if fails.get("sum") is not None and reqs.get("sum"):
        rate_now = 100 * fails["sum"] / reqs["sum"]
        m["Failure rate (janela)"] = f"{_fmt_num(rate_now)}%"
    if bl.get("failure_rate_avg_pct") is not None:
        m[f"Baseline {bl.get('days', 7)}d"] = f"{_fmt_num(bl['failure_rate_avg_pct'])}%"
        if rate_now is not None and bl["failure_rate_avg_pct"]:
            m["Desvio (janela vs baseline)"] = f"{_fmt_num(rate_now / bl['failure_rate_avg_pct'])}× o normal"
    if sh.get("response_time"):
        m["Tempo de resposta (máx)"] = f"{_fmt_num(sh['response_time']['max'] / 1000)} ms"  # µs -> ms
    if isinstance(bd, list) and bd:  # endpoint/operação mais lento (breakdown), com endpoint REAL
        top = bd[0]
        label = _endpoint_label(context) or top.get("span.name")
        if label:
            m["Endpoint mais lento (p90)"] = f"{label} — {_dur_ms(top.get('p90'))}"
    if hh.get("cpu"):
        m["CPU (máx)"] = f"{_fmt_num(hh['cpu']['max'])}%"
    elif si.get("cpu"):  # sem host afetado, usa a CPU do processo por trás do serviço
        m["CPU processo (máx)"] = f"{_fmt_num(si['cpu']['max'])}%"
    if hh.get("memory"):
        m["Memória (máx)"] = f"{_fmt_num(hh['memory']['max'])}%"
    elif si.get("memory"):
        m["Memória processo (máx)"] = f"{_fmt_num(si['memory']['max'])}%"
    if si.get("gc"):
        m["GC suspensão (máx)"] = _fmt_num(si["gc"]["max"])
    return m


def _build_investigation(rec: dict, context: dict) -> Investigation:
    """Trilha DETERMINÍSTICA do drilldown (não-LLM): quais serviços/entidades foram analisados, quais
    trace.ids das requisições falhas foram inspecionados e o PASSO A PASSO do que foi coletado + o achado.
    Fiel ao que realmente veio do Dynatrace (não inventa) — é o 'como foi investigado' do card."""
    ae = context.get("affected_entities") or []
    services: list[str] = []
    for e in ae:
        nm, eid = e.get("name") or e.get("id"), e.get("id")
        services.append(f"{nm} ({eid})" if eid and eid != nm else str(nm))

    fr = context.get("failing_requests") or []
    for tgt in sorted({r.get("server.address") for r in fr if r.get("server.address")}):
        services.append(f"{tgt} (downstream)")

    trace_ids: list[str] = []
    for r in fr:
        t = r.get("trace.id")
        if t and t not in trace_ids:
            trace_ids.append(t)
        if len(trace_ids) >= 6:
            break

    name = _g(rec, "event.name", default="Problem")
    cat, status = _g(rec, "event.category"), _g(rec, "event.status")
    steps: list[str] = [f"Evento coletado: {name} ({cat or 'N/A'}, status {status or '-'}) "
                        f"· investigação tipo '{context.get('recipe', '?')}'."]
    w = context.get("window") or {}
    if w.get("from"):
        steps.append(f"Janela analisada: {w['from']} → {w.get('to', 'agora')}.")

    sh = context.get("service_health") or {}
    if sh:
        bits = []
        if sh.get("failures"):
            bits.append(f"falhas máx {_fmt_num(sh['failures']['max'])}")
        if sh.get("response_time"):
            bits.append(f"tempo resp. máx {_fmt_num(sh['response_time']['max'] / 1000)} ms")
        if sh.get("requests"):
            bits.append(f"req. máx {_fmt_num(sh['requests']['max'])}")
        if bits:
            steps.append("Sintoma (saúde do serviço): " + ", ".join(bits) + ".")

    bd = context.get("span_breakdown") or []
    if bd:
        top = bd[0]
        label = _endpoint_label(context) or top.get("span.name", "?")
        steps.append(f"Endpoints (breakdown): mais crítico '{label}' "
                     f"p90 {_dur_ms(top.get('p90'))}, falhas {_fmt_num(top.get('failures'))} "
                     f"(+{len(bd) - 1} outros).")

    ex = context.get("exceptions") or []
    if ex:
        t = ex[0]
        steps.append(f"Exceptions (agregadas): {_exc_label(t)} "
                     f"status {t.get('http.response.status_code', '?')} "
                     f"×{t.get('count', '?')} ({len(ex)} assinatura(s)).")

    st = context.get("stacktrace") or {}
    if st:
        steps.append(f"Stacktrace: topo {st.get('code.namespace', '?')}.{st.get('code.function', '?')} "
                     f"({st.get('_frames_total', '?')} frames) no endpoint {st.get('endpoint.name', '?')}.")

    if fr:
        f0 = fr[0]
        steps.append(f"Requisições falhas inspecionadas: {len(fr)} — ex. {f0.get('endpoint.name', '?')} "
                     f"HTTP {f0.get('http.response.status_code', '?')} em {_fmt_num(float(f0.get('duration', 0)) / 1e6)} ms. "
                     f"trace.ids: {', '.join(trace_ids[:3])}"
                     f"{' …' if len(trace_ids) > 3 else ''}.")

    hh = context.get("host_health") or {}
    si = context.get("service_infra") or {}
    if hh.get("cpu") or hh.get("memory"):
        steps.append(f"Infra (host): CPU máx {_fmt_num((hh.get('cpu') or {}).get('max', 0))}%, "
                     f"memória máx {_fmt_num((hh.get('memory') or {}).get('max', 0))}%.")
    elif si.get("cpu"):
        gc = f", GC máx {_fmt_num(si['gc']['max'])}" if si.get("gc") else ""
        steps.append(f"Infra (processo): CPU máx {_fmt_num(si['cpu']['max'])}%{gc}.")

    bl = context.get("baseline") or {}
    if bl:
        rate = bl.get("failure_rate_avg_pct")
        steps.append(f"Baseline {bl.get('days', '?')}d: "
                     + (f"failure rate médio {_fmt_num(rate)}%" if rate is not None else "coletado")
                     + (f", falhas/dia méd {_fmt_num(bl['failures']['avg'])}" if bl.get("failures") else "")
                     + ".")

    if context.get("changes"):
        steps.append(f"Mudanças na janela: {len(context['changes'])} deploy(s)/evento(s) de mudança.")

    lg = context.get("error_logs") or []
    if lg:
        ambiente = any(x.get("_escopo") for x in lg if isinstance(x, dict))
        steps.append(f"Logs de ERRO: {len(lg)} "
                     + ("(ambiente — NÃO escopados à entidade)" if ambiente else "(escopados à entidade)")
                     + ".")
    elif get_config().alerts.depth.fetch_logs:
        steps.append("Logs de ERRO escopados: nenhum (apps não logam ERROR no Grail; "
                     "a evidência de erro vem dos spans).")

    esc = context.get("escalated_investigation") or {}
    if esc.get("tools_used"):
        steps.append(f"Investigação escalonada: {len(esc['tools_used'])} tool-call(s) "
                     f"({', '.join(esc['tools_used'])}).")

    return Investigation(services=services, trace_ids=trace_ids, steps=steps)


def _build_exceptions(context: dict) -> list[str]:
    """Formata a lista de EXCEÇÕES reais (span.events) p/ o card: 'N× Tipo — mensagem'.
    ORIGEM: ordena as CAUSAS reais antes dos wrappers de framework (propagação); dentro de cada grupo,
    por contagem. Usa a classe curta (último segmento do FQN) + a mensagem truncada."""
    def _cnt(e: dict) -> int:
        try:
            return int(e.get("count") or 0)
        except (TypeError, ValueError):
            return 0
    events = sorted(
        context.get("exception_events") or [],
        key=lambda e: (dynatrace_api.is_wrapper_exception(e.get("exception.type")), -_cnt(e)),
    )
    out: list[str] = []
    for e in events:
        typ = str(e.get("exception.type") or "").strip()
        short = typ.rsplit(".", 1)[-1] or "Exception"   # DataNotFoundException (sem o pacote)
        msg = str(e.get("exception.message") or "").strip()
        cnt = e.get("count")
        line = f"{cnt}× {short}" if cnt not in (None, "") else short
        if msg:
            line += f" — {msg}"
        out.append(line)
    return out


def _build_spans(context: dict) -> list[str]:
    """Spans/requisições que FALHARAM p/ a seção 'Spans analisados' do card:
    trace.id · endpoint · HTTP · duração · destino downstream (server.address)."""
    out: list[str] = []
    for r in (context.get("failing_requests") or [])[:8]:
        tid = str(r.get("trace.id") or "")[:16]
        ep = r.get("endpoint.name") or r.get("url.path") or r.get("span.name") or "—"
        parts = [f"trace {tid}"] if tid else []
        parts.append(str(ep))
        if r.get("http.response.status_code"):
            parts.append(f"HTTP {r.get('http.response.status_code')}")
        if r.get("duration") not in (None, ""):
            parts.append(_dur_ms(r.get("duration")))
        if r.get("server.address"):
            parts.append(f"→{r.get('server.address')}")
        out.append(" · ".join(parts))
    return out


def _build_deploys(rec: dict, context: dict) -> list[str]:
    """Deploys DO SERVIÇO afetado p/ a seção '🚀 Deploys recentes': workload → versão (data · idade).
    Os deploys já vêm escopados ao workload do serviço afetado (não namespace-wide), então cada alerta
    mostra o deploy do SEU serviço. Marca '⚠️ Nmin antes' quando subiu ATÉ deploy_proximity_hours antes do
    problem (sinal causal forte); os demais são referência ('último deploy do serviço, há Nd')."""
    deploys = context.get("recent_deploys") or []
    if not deploys:
        return []
    prox = timedelta(hours=get_config().alerts.depth.deploy_proximity_hours)
    now = datetime.now(timezone.utc)
    try:
        start = datetime.fromisoformat(str(_g(rec, "event.start"))[:19]).replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        start = None

    rows: list[dict] = []
    for dp in deploys:
        try:
            dt_dep = datetime.fromisoformat(str(dp.get("deploy_em"))[:19]).replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            dt_dep = None
        close_min = None
        if start and dt_dep and timedelta(0) <= (start - dt_dep) <= prox:
            close_min = int((start - dt_dep).total_seconds() // 60)
        rows.append({"owner": str(dp.get("owner") or ""), "ver": dp.get("versao"),
                     "dt": dt_dep, "raw": dp.get("deploy_em"), "close_min": close_min})

    rows.sort(key=lambda r: (r["close_min"] is None, -(r["dt"].timestamp() if r["dt"] else 0)))
    out: list[str] = []
    seen: set[tuple] = set()
    for r in rows:
        key = (r["owner"], r["ver"])          # dedup: mesmo workload+versão (ex.: em 2 namespaces) = 1 linha
        if key in seen:
            continue
        seen.add(key)
        if r["dt"]:
            age = (now - r["dt"]).days
            when = r["dt"].strftime("%d/%m %H:%M") + (f", há {age}d" if age >= 1 else "")
        else:
            when = str(r["raw"])
        prefix = f"⚠️ {r['close_min']}min antes — " if r["close_min"] is not None else ""
        out.append(f"{prefix}{r['owner']} → {r['ver']} ({when})")
        if len(out) >= 8:
            break
    return out


_MAX_CODIGO = 3     # o card mostra o PONTO de falha, não a lista de funções da classe


# Commits de MÁQUINA no `repo_changes`: o bump de versão do pipeline. Num repo típico, a maioria
# dos commits da semana era "Automation Service | Version Update to -> X.Y.Z [skip ci]".
_COMMIT_DE_MAQUINA = re.compile(r"\[skip ci\]|^version update", re.I)
_AUTOR_DE_MAQUINA = re.compile(r"automation service|build service|project collection build", re.I)


def _grafo_estruturado(repo: str) -> dict:
    """`impacto_codigo` (code_dependents) e `mudancas_codigo` (repo_changes, 7 dias), enxutos.

    Uma sessão MCP para as duas. Falha de rede para na primeira (a segunda esperaria o mesmo
    timeout); o status de cada uma vai numa linha `rca.grafo_estruturado` parseável."""
    out: dict = {}
    status: dict[str, str] = {}
    s = kbgraph_mcp.Sessao()
    for chave, tool, args in (("impacto_codigo", "code_dependents", {"repo": repo, "limit": 5}),
                              ("mudancas_codigo", "repo_changes", {"repo": repo, "days": 7, "limit": 30})):
        try:
            r = s.chamar(tool, **args)
        except Exception as exc:  # noqa: BLE001 — enriquecimento: o diagnóstico segue sem
            status[chave] = _classifica_falha(exc)
            _log.warning("grafo estruturado: %s falhou (%s)", tool, exc)
            break
        enxuto = _enxuga_impacto(r) if chave == "impacto_codigo" else _enxuga_mudancas(r)
        status[chave] = "ok" if enxuto else "vazio"
        if enxuto:
            out[chave] = enxuto
    _log.info("rca.grafo_estruturado repo=%s %s", repo, " ".join(f"{k}={v}" for k, v in status.items()))
    return out


def _enxuga_impacto(r: Any) -> dict:
    if not isinstance(r, dict) or not r.get("total"):
        return {}
    top = [{"repo": d.get("repo"), "via_endpoints": d.get("via_endpoints"), "via_feign": d.get("via_feign")}
           for d in r.get("dependents") or [] if isinstance(d, dict) and d.get("repo")][:5]
    return {"total": int(r["total"]), "top": top}


def _enxuga_mudancas(r: Any) -> dict:
    if not isinstance(r, dict):
        return {}
    commits = [{"commit": c.get("commit"), "quando": c.get("quando"), "autor": c.get("autor"),
                "mensagem": str(c.get("mensagem") or "")[:140]}
               for c in r.get("commits") or [] if isinstance(c, dict)
               and not _AUTOR_DE_MAQUINA.search(str(c.get("autor") or ""))
               and not _COMMIT_DE_MAQUINA.search(str(c.get("mensagem") or ""))][:8]
    prs = [{"id": p.get("id"), "titulo": str(p.get("titulo") or "")[:140], "autor": p.get("autor"),
            "fechada_em": p.get("fechada_em")}
           for p in r.get("pull_requests") or [] if isinstance(p, dict)][:5]
    if not (commits or prs):
        return {}
    return {"janela_dias": r.get("janela_dias"), "commits": commits, "pull_requests": prs,
            "nota": r.get("nota") or ""}


def _repo_afirmavel(context: dict) -> tuple[str, str] | None:
    """(repo, como sabemos) quando o repo do alerta pode ser AFIRMADO; None quando não.

    Uma regra só para tudo que o card diz sobre código (onde, o que mudou, impacto, quem mexeu):
      - o repo resolvido pela IMAGEM do deploy na namespace do alerta, que não seja `provavel`;
      - senão, o repo único do código casado pelo grafo (sem candidatos de outros repos);
      - senão, None -- o mesmo FQCN existe em forks, e chutar o fork é pior que não dizer."""
    rr = context.get("repo_resolvido") or {}
    if isinstance(rr, dict) and rr.get("repo") and not rr.get("provavel"):
        return str(rr["repo"]), f"pela imagem do deploy ({rr.get('ns') or '?'})"
    kb = context.get("kbgraph") or {}
    repos = {str(n["repo"]) for n in kb.get("code_for_failure") or [] if isinstance(n, dict) and n.get("repo")}
    if len(repos) == 1 and not kb.get("code_for_failure_repos"):
        return repos.pop(), "único repo com este código no grafo"
    return None


def _build_codigo(context: dict) -> list[dict]:
    """🧭 ONDE NO CÓDIGO: repo, classe.método, arquivo:linha e o link para a linha no ADO.

    Só o que dá para AFIRMAR. O mesmo `Service#metodo` pode existir em vários forks; mostrar o
    arquivo do fork errado é pior que não mostrar. Então entra:
      - o código do repo resolvido pela IMAGEM do deploy (`repo_resolvido`, que não seja `provavel`);
      - senão, o código casado se TODO ele é de um repo só;
      - senão, nada (o LLM ainda recebe os candidatos marcados).
    Antes deste card, isso só aparecia no card do self-healing, minutos depois."""
    kb = context.get("kbgraph") or {}
    achados = [n for n in kb.get("code_for_failure") or [] if isinstance(n, dict) and n.get("repo")]
    alvo = _repo_afirmavel(context)
    if not (achados and alvo):
        return []
    repo, como = alvo
    out: list[dict] = []
    for n in achados:
        if str(n["repo"]) != repo:
            continue
        caminho = kbgraph.caminho_no_repo(str(n.get("file") or ""), repo)
        linha = n.get("line") if isinstance(n.get("line"), int) else None
        fim = n.get("end_line") if isinstance(n.get("end_line"), int) else None
        out.append({"repo": repo, "classe": str(n.get("fqcn") or "").rsplit(".", 1)[-1],
                    "metodo": str(n.get("name") or ""), "arquivo": caminho.rsplit("/", 1)[-1],
                    "caminho": caminho, "linha": linha, "linha_fim": fim, "como": como,
                    "url": kbgraph.link_da_linha(repo, caminho, linha, fim) if caminho else ""})
        if len(out) >= _MAX_CODIGO:
            break
    return out


def _build_k8s_events(context: dict) -> list[str]:
    """Linhas dos eventos k8s de falha (de context['k8s_events']): 'Unhealthy · pod-x · 12× · <mensagem>'."""
    out: list[str] = []
    for e in context.get("k8s_events") or []:
        line = f"{e.get('reason')} · {e.get('objeto') or '—'} · {_fmt_num(e.get('count'))}×"
        if e.get("mensagem"):
            msg = str(e["mensagem"]).strip()
            if len(msg) > 300:            # não corta no meio da palavra; reticências só se muito longo
                msg = msg[:300].rsplit(" ", 1)[0] + "…"
            line += f" · {msg}"
        out.append(line)
    return out


def _build_downstream(context: dict) -> list[str]:
    """Linhas do downstream (de context['downstream']): 'gw-kong · HTTP 500 · 15× · → PSQLException: …'."""
    out: list[str] = []
    for d in context.get("downstream") or []:
        line = f"{d.get('address') or '—'} · HTTP {d.get('status')} · {_fmt_num(d.get('count'))}×"
        if d.get("callee_exception"):
            line += f" · → {d['callee_exception']}"
        out.append(line)
    return out


def _build_deploy_impact(context: dict) -> str:
    """Frase da causalidade de deploy (de context['deploy_impact']): 'workload versão: regressão confirmada
    (erro) · falha 1%→18% · p50 +120%'. Vazio quando não há deploy do serviço ou sem regressão computável."""
    imp = context.get("deploy_impact") or {}
    if not imp:
        return ""
    parts = [f"{imp.get('workload')} {imp.get('versao')}: {imp.get('situacao')}"]
    base = imp.get("erro_d1") if imp.get("erro_d1") is not None else imp.get("erro_antes")
    if imp.get("erro_depois") is not None and base is not None:
        parts.append(f"falha {_fmt_num(base)}%→{_fmt_num(imp['erro_depois'])}%")
    p = imp.get("piora_p50_pct")
    if p is not None and abs(p) >= 5:
        parts.append(f"p50 {'+' if p > 0 else ''}{_fmt_num(p)}%")
    return " · ".join(parts)


def _fmt_idade(horas: float | None) -> str:
    """'45d' / '3h' / '20min' a partir de horas (para idade/gap do deploy)."""
    if horas is None:
        return "?"
    h = abs(horas)
    if h >= 24:
        return f"{int(round(h / 24))}d"
    if h >= 1:
        return f"{int(round(h))}h"
    return f"{int(round(h * 60))}min"


def _ts_utc(v: object) -> "datetime | None":
    """ISO do Grail (`...000000000Z`) ou do ADO (`AAAA-MM-DDTHH:MM:SS`, UTC sem fuso) -> datetime UTC."""
    s = str(v or "").strip()
    if not s:
        return None
    try:
        return datetime.fromisoformat(s[:19]).replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _build_mudou(context: dict) -> str:
    """🧾 O que mudou: a versão que roda NA NAMESPACE DO ALERTA x os commits recentes do repo.

    A regra que separa informação de ruído: commit POSTERIOR ao "desde" da versão em produção naquela
    namespace NÃO está nela -- não pode ser a causa. Num caso típico, o repo tinha commits da véspera,
    mas a namespace rodava a mesma versão havia semanas. Listar os commits como "o que mudou"
    mandaria o plantão investigar código que não está lá."""
    afet = next((d for d in context.get("deploy_context") or [] if d.get("papel") == "afetado"), None)
    mud = context.get("mudancas_codigo") or {}
    commits = [c for c in mud.get("commits") or [] if _ts_utc(c.get("quando"))]
    if not (afet or commits):
        return ""
    # A VERSÃO e a idade do deploy já estão na linha "🚀 Deploy" (`_build_deploy_verdict`); repetir
    # aqui deixava duas linhas dizendo o mesmo. Esta linha diz só o
    # que aquela não diz: o que ENTROU no deploy, e o que está no repo e NÃO está em produção.
    partes: list[str] = []
    desde = _ts_utc(afet.get("desde")) if afet else None
    ns = (afet or {}).get("ns") or "?"
    if afet and afet.get("evento") == "troca" and desde:
        entrou = [c for c in commits if desde - timedelta(hours=72) <= _ts_utc(c["quando"]) <= desde]
        if entrou:
            c = entrou[0]
            partes.append(f"entrou no deploy {afet.get('versao') or ''}: “{c['mensagem']}” — {c.get('autor') or '?'}".replace("  ", " "))
    if desde:
        fora = [c for c in commits if _ts_utc(c["quando"]) > desde]
        if fora:
            partes.append(f"{len(fora)} commit(s) recente(s) no repo **ainda não** estão em {ns}")
    elif commits:
        partes.append(f"{len(commits)} commit(s) no repo em {mud.get('janela_dias') or 7} dias "
                      "(sem dado de deploy para dizer se estão em produção)")
    return " · ".join(partes)


def _build_impacto(context: dict) -> str:
    """📣 Raio de impacto: quantos repos dependem deste no código, e os mais acoplados."""
    imp = context.get("impacto_codigo") or {}
    if not imp.get("total"):
        return ""
    top = ", ".join(f"{d['repo']} ({d['via_endpoints']})" if d.get("via_endpoints") else str(d["repo"])
                    for d in (imp.get("top") or [])[:3] if d.get("repo"))   # 3 no card; os 5 vão ao LLM
    return f"**{imp['total']}** repo(s) dependem deste" + (f" · mais acoplados: {top}" if top else "")


# Nome legível de cada coletor no card ("Sem dado de: ..."). Coletor fora daqui não aparece: a
# linha é para quem opera, e "custom_alert" ou "serie_do_alerta" não dizem nada a essa pessoa.
_NOME_DO_SINAL = {
    "error_logs": "logs de erro", "spans": "spans", "failing_requests": "requisições falhas",
    "exceptions": "exceções", "exception_events": "exceções", "stacktrace": "stacktrace",
    "failure_signatures": "falhas por endpoint", "downstream": "downstream", "service_health": "saúde do serviço",
    "service_infra": "infra do processo", "host_health": "host", "baseline": "basal 7d",
    "recent_deploys": "deploys", "changes": "mudanças", "k8s_events": "eventos k8s",
    "recurrence": "recorrência", "span_breakdown": "endpoints lentos", "grafo": "grafo de código",
    "entity_metrics": "métricas da entidade", "events": "eventos",
}
_MOTIVO_DA_LACUNA = {"timeout": "timeout", "sem_permissao": "sem permissão", "sem_credencial": "sem credencial",
                     "erro": "erro", "fora": "fora do ar"}


def _build_lacunas(context: dict) -> str:
    """O que NÃO deu para ver, e por quê -- no lugar da 'profundidade da evidência'.

    "Profundidade: rica (9 sinais)" é métrica interna: a maioria dos cards saía "rica" e mesmo
    assim quem lia achava o card raso. Para quem opera, o útil é o oposto: o que o agente
    TENTOU e não conseguiu ver, para não tomar ausência por fato. 'vazio' (rodou e não achou) e
    'desligado' (o tipo de alerta não pede) não entram -- não são lacuna."""
    por_motivo: dict[str, list[str]] = {}
    for sinal, status in sorted((context.get("coleta") or {}).items()):
        if status in _MOTIVO_DA_LACUNA and sinal in _NOME_DO_SINAL:
            nomes = por_motivo.setdefault(_MOTIVO_DA_LACUNA[status], [])
            if _NOME_DO_SINAL[sinal] not in nomes:
                nomes.append(_NOME_DO_SINAL[sinal])
    return " · ".join(f"{', '.join(n)} ({m})" for m, n in por_motivo.items())


_FALHA_DE_POD = ("OOMKill", "CrashLoop", "BackOff", "Unhealthy", "Evicted", "FailedScheduling")
_MAX_PASSOS = 3


def _build_passos(context: dict, d: Diagnosis) -> list[str]:
    """🛠 Primeiros passos -- DETERMINÍSTICOS, com comando pronto, e só os que o dado sustenta.

    Os passos do LLM saíram do card porque eram genéricos ("investigue no Dynatrace"). Estes voltam como regra, cada um disparado por um sinal que o card mostra:
      1. deploy suspeito (troca de versão perto do alerta, ou regressão confirmada) -> rollback;
      2. a falha vem do serviço CHAMADO (exceção do callee no downstream) -> olhar lá primeiro;
      3. pod reiniciando / sem memória / sem probe -> describe do Deployment;
      4. o código que falhou, quando se sabe qual (`d.codigo`);
      5. a consulta do próprio alerta, quando é um custom alert.
    Nada de DQL inventada: só a do alerta, que é real."""
    passos: list[str] = []
    afet = next((x for x in context.get("deploy_context") or [] if x.get("papel") == "afetado"), None)
    wl, ns = (afet or {}).get("workload"), (afet or {}).get("ns")
    if afet and wl and ns:
        regressao = str((context.get("deploy_impact") or {}).get("situacao") or "").startswith("regress")
        janela = float(getattr(get_config().alerts.depth, "deploy_proximity_hours", 2.0) or 2.0)
        gap = afet.get("gap_h")
        perto = afet.get("evento") == "troca" and gap is not None and 0 <= float(gap) <= janela
        if regressao or perto:
            ant = afet.get("versao_anterior")
            if ant:
                passos.append(f"Avaliar rollback de {afet.get('versao')} → {ant}: "
                              f"`kubectl -n {ns} rollout undo deployment/{wl}`")
            else:
                passos.append(f"Ver o histórico de versões antes de reverter: "
                              f"`kubectl -n {ns} rollout history deployment/{wl}`")
    callee = next((x for x in context.get("downstream") or []
                   if isinstance(x, dict) and x.get("callee_exception") and x.get("address")), None)
    if callee:
        passos.append(f"A exceção de origem está no serviço chamado `{callee['address']}` "
                      f"({callee['callee_exception']}): começar por ele")
    if wl and ns and any(any(r in str(e.get("reason") or "") for r in _FALHA_DE_POD)
                         for e in context.get("k8s_events") or [] if isinstance(e, dict)):
        passos.append(f"Ver reinícios, limites e probes: `kubectl -n {ns} describe deployment/{wl}`")
    if d.codigo:
        c = d.codigo[0]
        onde = f"{c.get('arquivo')}:{c['linha']}" if c.get("linha") else str(c.get("arquivo") or "")
        alvo = f"[{onde}]({c['url']})" if c.get("url") else onde
        passos.append(f"Ler `{c.get('classe')}.{c.get('metodo')}` em {alvo}")
    consulta = str((context.get("custom_alert") or {}).get("consulta") or "").strip()
    if consulta:
        curta = " ".join(consulta.split())
        passos.append("Rodar a consulta do próprio alerta: `" + (curta[:220] + "…" if len(curta) > 220 else curta) + "`")
    return passos[:_MAX_PASSOS]


def _build_quem(context: dict) -> str:
    """👥 Quem mexeu por último: os autores HUMANOS de commits e PRs dos últimos dias."""
    mud = context.get("mudancas_codigo") or {}
    vistos: dict[str, list] = {}
    for c in mud.get("commits") or []:
        if c.get("autor"):
            vistos.setdefault(str(c["autor"]), []).append(_ts_utc(c.get("quando")))
    for pr in mud.get("pull_requests") or []:
        if pr.get("autor"):
            vistos.setdefault(str(pr["autor"]), []).append(_ts_utc(pr.get("fechada_em")))
    if not vistos:
        return ""
    ordem = sorted(vistos.items(), key=lambda kv: max((x for x in kv[1] if x), default=datetime.min.replace(
        tzinfo=timezone.utc)), reverse=True)[:3]
    fmt = []
    for autor, quandos in ordem:
        ultimo = max((x for x in quandos if x), default=None)
        fmt.append(f"{autor} ({len(quandos)}×" + (f", {ultimo:%d/%m})" if ultimo else ")"))
    return ", ".join(fmt)


def _build_deploy_verdict(context: dict) -> str:
    """Veredito de DEPLOY p/ o card (de context['deploy_context'] + deploy_impact): diz se o deploy É ou NÃO a
    causa provável, COM o motivo — dá contexto p/ a IA correlacionar ou não. Ex.:
    'troca 2.24.0→2.24.3 há 12min · regressão confirmada (latência) · p50 +38%' | '2.24.3 em produção há 45d,
    sem deploy recente — improvável como causa' | '2.24.3: restart há 2d (mesma versão) — não é deploy novo'.
    Também sinaliza troca recente de DEPENDÊNCIA. Vazio se não há contexto de deploy."""
    dctx = context.get("deploy_context") or []
    if not dctx:
        return ""
    afet = [d for d in dctx if d.get("papel") == "afetado"] or dctx
    d = afet[0]                                   # dctx já vem ordenado: troca > restart > estável
    versao, ev = d.get("versao") or "?", d.get("evento")
    imp = context.get("deploy_impact") or {}
    if ev == "troca":
        ant = d.get("versao_anterior")
        troca = f"troca {ant}→{versao}" if ant else f"deploy {versao}"
        gap = d.get("gap_h")
        quando = ""
        if gap is not None:
            quando = f" há {_fmt_idade(gap)} antes do alerta" if gap >= 0 else f" {_fmt_idade(gap)} APÓS o alerta"
        if str(imp.get("situacao") or "").startswith("regress"):
            base = f"{troca}{quando} · {_build_deploy_impact(context)}"
        elif imp:
            base = f"{troca}{quando} · sem regressão nas métricas"
        else:
            base = f"{troca}{quando}"
    elif ev == "restart":
        base = f"{versao}: restart (mesma versão; em produção há {_fmt_idade(d.get('idade_h'))}) — não é deploy novo"
    else:  # estavel
        base = f"{versao} em produção há {_fmt_idade(d.get('idade_h'))}, sem deploy recente — improvável como causa"
    dep = next((x for x in dctx if x.get("papel") == "dependencia" and x.get("evento") == "troca"), None)
    if dep:
        base += f" · ⚠️ dependência {dep.get('workload')} trocou p/ {dep.get('versao')}"
    return base


def _build_business_impact(context: dict) -> str:
    """Linha de IMPACTO NO NEGÓCIO p/ o card (de context['business_impact']): só quando há SINAL real (queda/
    pico) — 'sem impacto observável' não vira linha (evita insinuar que não houve impacto num incidente de erro,
    onde o tráfego continua mas falha). Ex.: 'queda de negócio confirmada · -87% vs mediana 7d · simulação,
    proposta'. Números agregados apenas (nunca corpo do evento)."""
    b = context.get("business_impact") or {}
    sit = str(b.get("situacao") or "")
    if not sit or sit.startswith("sem impacto"):
        return ""
    parts = [sit]
    v = b.get("variacao_pct")
    if v is not None:
        parts.append(f"{'+' if v > 0 else ''}{_fmt_num(v)}% vs mediana 7d")
    tipos = [t for t in (b.get("tipos") or []) if t][:2]
    if tipos:
        parts.append(", ".join(tipos))
    return " · ".join(parts)


def _build_failure_payloads(context: dict) -> list[str]:
    """Linhas do MOTIVO da falha extraído do payload dos bizevents (de context['failure_payloads']):
    'N× <mensagem de erro real do response.body>'. Só a mensagem — nunca o corpo/headers completos."""
    out: list[str] = []
    for f in context.get("failure_payloads") or []:
        motivo = str(f.get("motivo") or "").strip()
        if motivo:
            out.append(f"{_fmt_num(f.get('count'))}× {motivo}")
    return out


def _horas_da_janela(context: dict) -> float:
    """Duracao da janela do incidente, em horas. A regua normaliza TUDO por hora -- sem isto,
    um pico de 15 min e uma degradacao de 8h com o mesmo total de erros dariam o mesmo nivel."""
    w = context.get("window") or {}
    try:
        a = datetime.fromisoformat(str(w["from"]).replace("Z", "+00:00"))
        b = datetime.fromisoformat(str(w["to"]).replace("Z", "+00:00"))
        h = (b - a).total_seconds() / 3600.0
        return h if h > 0 else 1.0
    except Exception:                                   # noqa: BLE001
        return float(get_config().alerts.depth.window_max_hours or 24)


def _dependencia(nome: str, segundos: float, ok: bool) -> None:
    """Latencia e desfecho de UMA chamada externa. Nunca levanta.

    Metrica e nao so log porque a pergunta util e "o Grail piorou esta semana?", e isso e
    percentil sobre serie -- nao se responde lendo linha de log.
    """
    try:
        from . import otel
        from opentelemetry import metrics
        h = otel._CONTADORES.get("dep")
        if h is None:
            h = metrics.get_meter("aiops").create_histogram(
                "aiops.dependencia.duracao", unit="s",
                description="Duracao das chamadas externas do agente")
            otel._CONTADORES["dep"] = h
        h.record(round(segundos, 3),
                 {"tool": otel.TOOL, "slug": otel.slug(), "dependencia": nome,
                  "desfecho": "ok" if ok else "falha"})
        if not ok:
            otel.evento("dependencia.falhou", dependencia=nome, duracao_s=round(segundos, 1))
    except Exception:  # noqa: BLE001
        return


def _registrar_decisao(d: Diagnosis, context: dict) -> None:
    """O RASTRO DA DECISAO: como o diagnostico foi obtido, e o que a regua decidiu.

    DUAS COISAS QUE HOJE SOMEM:

    1. O alerta que NAO virou acionavel. So se enxerga o que passou -- e o falso negativo,
       por definicao, mora no que foi filtrado. Sem isto, "a regua esta deixando passar coisa
       importante?" nao tem como ser respondido a nao ser esperando alguem reclamar.

    2. Se o diagnostico veio do LLM ou da HEURISTICA degradada. O card sai parecido nos dois
       casos; a qualidade, nao. Sem a marca, uma queda de qualidade depois de trocar de modelo
       -- ou do LLM ficar fora do ar -- e invisivel ate alguem desconfiar do texto.
    """
    try:
        from . import otel
        crit = d.criticidade
        # `origem` vem do diagnose_with_context; a marca na hipotese fica para o Diagnosis montado
        # fora dele. `pre_filtrado` = a regua decidiu antes e o LLM nao foi chamado (FinOps).
        origem = d.origem or ("heuristica" if HEURISTIC_MARKER in (d.hypothesis or "") else "llm")
        otel.evento(
            "diagnostico.decidido",
            problem=str((context.get("problem") or {}).get("display_id") or ""),
            origem=origem,
            confianca=round(float(d.confidence or 0), 2),
            profundidade=d.evidence_depth or "",
            nivel=(crit.nivel if crit else "nao_avaliada"),
            regra=(crit.regra if crit else -1),
            acionavel=bool(crit and crit.acionavel),
            # entregavel != acionavel: a ATENCAO de latencia vai ao Teams sem faixa vermelha
            entregavel=bool(crit is None or crit.entregavel),
            motivo=d.criticidade_motivo or "",
            ajustes="; ".join(crit.ajustes) if crit else "",
        )
        from opentelemetry import metrics
        c = otel._CONTADORES.get("decisao")
        if c is None:
            c = metrics.get_meter("aiops").create_counter(
                "aiops.alerta.decidido", description="Alertas por nivel e desfecho")
            otel._CONTADORES["decisao"] = c
        c.add(1, {"tool": otel.TOOL, "slug": otel.slug(),
                  "nivel": (crit.nivel if crit else "nao_avaliada"),
                  "acionavel": "sim" if (crit and crit.acionavel) else "nao",
                  "origem": origem})
    except Exception:  # noqa: BLE001
        return


# Desfecho de coleta que e FALHA, nao ausencia de dado (ver _classifica_falha). "vazio" rodou e nao
# achou; estes nao rodaram ate o fim.
_COLETA_FALHOU = frozenset({"timeout", "erro", "sem_permissao", "sem_credencial"})


def _avaliar_criticidade(rec: dict, context: dict) -> Criticidade | None:
    """O nivel da regua, sem o motivo. Ver _avaliar_criticidade_com_motivo."""
    return _avaliar_criticidade_com_motivo(rec, context)[0]


# A frase que o Dynatrace escreve no "metric event": "The (HTTP 5xx errors) value of 3.33 % was
# above the baseline of 1.37 %." So ACIMA, e com a MESMA unidade (%) dos dois lados: queda ("below")
# nao e o desvio que a regua mede, e unidades diferentes nao dao razao.
_FRASE_METRIC_EVENT = re.compile(
    r"value of ([\d]+(?:[.,][\d]+)?)\s*%\s*was above the (?:baseline|threshold) of ([\d]+(?:[.,][\d]+)?)\s*%", re.I)


def _razao_do_metric_event(rec: dict) -> tuple[float, float] | None:
    """(valor, referencia) do texto do metric event, ou None quando o texto nao traz a frase."""
    m = _FRASE_METRIC_EVENT.search(" ".join(str(_g(rec, "event.description") or "").split()))
    if not m:
        return None
    valor, referencia = (float(x.replace(",", ".")) for x in m.groups())
    return (valor, referencia) if referencia > 0 else None


def _avaliar_criticidade_com_motivo(rec: dict, context: dict) -> tuple[Criticidade | None, str]:
    """Roda a regua (rca_agent/criticidade.py) sobre ESTE alerta. Devolve (nivel, motivo).

    Devolve None quando NAO DA para avaliar -- sem metrica de requisicao nao ha volumetria, e
    nivel inventado sem dado e pior que nivel nenhum. Na validacao contra o ServiceNow, alguns
    incidentes caiam exatamente aqui: tiveram correlacao mas o servico nao tem metrica.
    None PASSA no filtro do Teams (falha aberta), e o `motivo` diz por que:

      sem_volumetria            nem requisicao nem custom alert mensuravel
      coletor_falhou:<x>:<st>   um coletor que a regua LE nao terminou (timeout, erro, permissao)
      regua_indisponivel        o modulo da regua nao carregou
      regua_falhou              a regua levantou excecao

    COLETOR QUE FALHOU DA None, NUNCA NIVEL SOBRE DADO PARCIAL. Sem o basal, `classificar`
    recebia 0 e as regras 2, 3 e 5 a 8 (multiplos do basal) nao tinham como disparar: o nivel
    saia SUBESTIMADO e o filtro o derrubava. O basal falha, com o volume presente, numa fracao
    pequena das coletas -- o bastante para esconder alerta. E o inverso tambem pesa: ja houve
    incidente real que so chegou ao Teams porque um coletor caiu e ele saiu None -- com a
    retentativa de DQL, viraria INFO calculado sobre o que sobrou, e sumiria.

    A recorrencia e excecao: sem ela so o TETO cronico (CRITICO -> ERRO) deixa de valer, e os dois
    sao acionaveis. O nivel sai, com o ajuste da recorrencia a vista.

    A regua vive em rca_agent/criticidade.py, importada e NAO reimplementada: a validacao contra
    incidentes reais rodou sobre aquele arquivo, e uma copia aqui deixaria de valer no dia em
    que as duas divergissem sem ninguem notar.
    """
    if criticidade is None:
        return None, "regua_indisponivel"
    coleta = context.get("coleta") or {}
    for chave in ("service_health", "baseline"):
        if coleta.get(chave) in _COLETA_FALHOU:
            return None, f"coletor_falhou:{chave}:{coleta[chave]}"
    sh = context.get("service_health") or {}
    reqs_s, fails_s = sh.get("requests") or {}, sh.get("failures") or {}
    reqs = int(reqs_s.get("sum") or 0)
    horas = _horas_da_janela(context)
    bl = context.get("baseline") or {}
    basal = float(bl.get("failure_rate_avg_pct") or 0.0)

    if not reqs:
        # SEGUNDA FONTE DE VOLUMETRIA: a definicao do proprio CUSTOM_ALERT. Antes daqui saia
        # `return None` direto, e era por isso que quase nenhum custom alert recebia nivel --
        # inclusive os que viraram incidente no ServiceNow.
        #
        # O volume aqui e de NEGOCIO (ex.: simulacoes/min sobre bizevents), nao requisicao
        # HTTP, e o basal e o LIMIAR QUE O ALERTA DECLARA. Isso encaixa na regua sem mudar uma
        # regra: "acima do limiar do proprio alerta" e exatamente o desvio que ela ja mede.
        ca = context.get("custom_alert") or {}
        razao = None
        if ca.get("volume"):
            reqs = int(ca["volume"])
            erros = int(ca.get("erros") or 0)
            basal = float(ca.get("limiar_pct") or 0.0)
        elif (razao := _razao_do_metric_event(rec)) is not None:
            # TERCEIRA FONTE: o "metric event" sem volume diz no texto o valor e a referencia que
            # ele mesmo usou. Vem do registro do problem, nao de coletor: e dado completo.
            pass
        elif coleta.get("custom_alert") in _COLETA_FALHOU:
            return None, f"coletor_falhou:custom_alert:{coleta['custom_alert']}"
        else:
            return None, "sem_volumetria"
    else:
        razao = None
        erros = int(fails_s.get("sum") or 0)

    # EIXO DE LATENCIA: latencia da janela / mediana de 7d do MESMO servico. None quando
    # qualquer um dos dois lados falta -- a regua trata None como "sem dado" e nao ajusta.
    desvio = None
    rt_janela = (sh.get("response_time") or {}).get("avg")
    rt_basal = bl.get("response_time_median")
    if isinstance(rt_janela, (int, float)) and isinstance(rt_basal, (int, float)) and rt_basal > 0:
        desvio = round(rt_janela / rt_basal, 2)

    # NATUREZA DA ENTIDADE -- o sinal mais forte que a validacao encontrou, e vem de graca do
    # tipo que o proprio Dynatrace informa: alerta que nao toca servico algum e uma fracao
    # pequena dos que viraram incidente, e bem maior entre os que nao viraram.
    ae = context.get("affected_entities") or []
    tipos = [str(e.get("type") or "") + str(e.get("id") or "") for e in ae]
    so_infra = bool(ae) and not any("SERVICE" in x.upper() for x in tipos)
    escopo_amb = any("ENVIRONMENT" in x.upper() for x in tipos)

    # O veredito do GRAFO ("servico sustenta jornada", `kbgraph.criticidade_servico`) NAO entra
    # mais: o +1 saiu -- ver criticidade.classificar.
    rc = context.get("recurrence") or {}
    if razao is not None:
        valor, referencia = razao
        try:
            nivel, regra, taxa, ajustes = criticidade.classificar_por_razao(
                _g(rec, "event.name") or str(rec.get("title") or ""), valor, referencia,
                fechado=_g(rec, "event.status") != "ACTIVE",
                recorrencia=int(rc.get("count") or 0),
                so_infraestrutura=so_infra, escopo_ambiente=escopo_amb)
        except Exception as exc:                        # noqa: BLE001
            _log.warning("regua de criticidade falhou (%s) -- alerta segue sem nivel", exc)
            return None, "regua_falhou"
        if coleta.get("recurrence") in _COLETA_FALHOU:
            ajustes = [*ajustes, "recorrencia nao medida (%s): teto cronico nao avaliado" % coleta["recurrence"]]
        return Criticidade(nivel=nivel, regra=regra, taxa=round(taxa, 3), ajustes=ajustes,
                           reqs=0, erros=0, basal=referencia), ""
    try:
        nivel, regra, taxa, ajustes = criticidade.classificar(
            _g(rec, "event.name") or str(rec.get("title") or ""),
            reqs, erros, basal,
            horas=horas,
            fechado=_g(rec, "event.status") != "ACTIVE",
            recorrencia=int(rc.get("count") or 0),
            latencia_desvio=desvio,
            so_infraestrutura=so_infra,
            escopo_ambiente=escopo_amb,
        )
    except Exception as exc:                            # noqa: BLE001
        # A regua e um ENFEITE do card: ela nao pode impedir o alerta de sair. Um alerta sem
        # flag ainda avisa; um alerta que nao chega, nao.
        _log.warning("regua de criticidade falhou (%s) -- alerta segue sem nivel", exc)
        return None, "regua_falhou"
    if coleta.get("recurrence") in _COLETA_FALHOU:
        ajustes = [*ajustes, "recorrencia nao medida (%s): teto cronico nao avaliado" % coleta["recurrence"]]
    return Criticidade(nivel=nivel, regra=regra, taxa=round(taxa, 3), ajustes=ajustes,
                       reqs=reqs, erros=erros, basal=basal, latencia_desvio=desvio,
                       eixo_latencia=any(str(a).startswith(criticidade.AJUSTE_LATENCIA) for a in ajustes)), ""


def diagnose(rec: dict, *, pre_filtro: bool = True) -> Diagnosis:
    """Enriquece o contexto e tenta a cadeia de LLMs; se todos falharem, cai na heurística.
    Anexa métricas determinísticas (volume/falhas/latência/infra) ao diagnóstico p/ o card."""
    d, _ = diagnose_with_context(rec, pre_filtro=pre_filtro)
    return d


def _should_escalate(d: Diagnosis, context: dict) -> bool:
    """Decide se dispara a investigação escalonada: config ligada E (confiança baixa OU sinais-chave
    vazios). Ex.: problem com serviço afetado mas sem breakdown/health coletado no 1º passe."""
    depth = get_config().alerts.depth
    if not depth.escalate_on_low_confidence:
        return False
    if d.confidence < depth.escalate_confidence_threshold:
        return True
    has_service = any(str(e.get("id", "")).startswith("SERVICE-") for e in context.get("affected_entities", []))
    return has_service and not (context.get("span_breakdown") or context.get("service_health"))


def _merge_escalation(context: dict, extra: dict) -> dict:
    """Mescla o resultado do escalonamento no contexto: mantém 'escalated_investigation' (p/ o LLM) E injeta
    cada observação nos coletores determinísticos ainda VAZIOS (spans/exceptions/failing_requests/…), pra o
    card também refletir o que a rodada extra coletou."""
    ctx = {**context, "escalated_investigation": extra}
    for item in extra.get("escalated") or []:
        tool, obs = item.get("tool"), item.get("observacao")
        if tool and obs and not ctx.get(tool):
            ctx[tool] = obs
    return ctx


def _motivo_para_pular_llm(crit: Criticidade | None, context: dict) -> str:
    """Por que o LLM NAO precisa rodar neste alerta. Vazio = precisa.

    FINOPS: a regua decide se o card vai ao Teams, e ela nao usa NADA do texto do LLM -- so a
    volumetria, o basal, a latencia e a natureza da entidade. Rodar o LLM antes dela era pagar o
    diagnostico inteiro de um alerta que o filtro do Teams joga fora. Em producao, cerca de metade
    dos diagnosticos nao era entregue, e quase todos esses cumpriam as tres condicoes abaixo.

    As TRES condicoes, e por que cada uma:

    1. A regua deu nivel. Nao avaliada (None) e entregue (falha aberta), entao precisa do LLM.
    2. O nivel nao e entregavel, e o filtro do Teams esta ligado. Com `somente_acionavel`
       desligado, tudo vai ao Teams, entao tudo precisa do LLM.
    3. `service_health` e `baseline` vieram `ok`. O escalonamento do LLM pode preencher esses dois
       quando chegam vazios (`_merge_escalation`), e com eles a regua recalcula e o nivel pode
       subir. Com os dois `ok`, nada que o LLM faca muda a entrada da regua.

    O self-healing nao perde nada: ele so recebe o acionavel (`selfheal.vale_enviar`), e
    acionavel e sempre entregavel.
    """
    flt = get_config().alerts.filters
    if not getattr(flt, "llm_so_no_entregavel", True) or not flt.somente_acionavel:
        return ""
    if crit is None or crit.entregavel:
        return ""
    coleta = context.get("coleta") or {}
    if coleta.get("service_health") != "ok" or coleta.get("baseline") != "ok":
        return ""
    return f"regua {crit.nivel} regra {crit.regra} nao e entregavel"


def _diagnose_pre_filtrado(rec: dict, context: dict, motivo: str) -> Diagnosis:
    """Diagnostico SEM LLM para o alerta que a regua ja decidiu nao entregar.

    Reaproveita a cadeia da heuristica (montada dos dados ja coletados), mas sem a marca de
    "modelo fora do ar": o LLM estava de pe e nao foi chamado de proposito. Misturar os dois
    poria um alarme falso de LLM indisponivel no gate de regressao, que usa a marca.

    A heuristica so rodava com o LLM fora; aqui ela roda em boa parte dos alertas. Se quebrar num
    formato de coleta inesperado, o diagnostico segue so com o nome do evento: o alerta nao vai
    ao Teams de qualquer jeito, mas o evento `diagnostico.decidido` tem de sair.
    """
    try:
        base = _diagnose_heuristic(rec, context)
        passos = [s for s in base.drilldown if HEURISTIC_MARKER not in s.detalhe]
        titulo, confianca = _heuristic_headline(rec, context), base.confidence
    except Exception as exc:  # noqa: BLE001
        _log.warning("diagnóstico sem LLM: a cadeia heurística falhou (%s); segue só com o nome do evento.", exc)
        passos, titulo, confianca = [], str(_g(rec, "event.name", default="Problem")), 0.5
    passos.append(CausalStep(camada="Causa raiz",
                             detalhe=f"não analisada pelo LLM: {motivo}, então o alerta não vai ao Teams."))
    return Diagnosis(hypothesis=titulo, confidence=confianca, drilldown=passos, origem="pre_filtrado")


def _span_do_diagnostico(rec: dict):
    """Span pai `rca.diagnose`: junta coleta, chamadas de LLM e decisao do mesmo alerta num trace.

    Sem ele, cada `chat <modelo>` era um trace solto, e "quanto custou ESTE alerta" exigia casar
    span por horario."""
    try:
        from . import otel
        tr = otel.tracer()
        if tr is not None:
            return tr.start_as_current_span(
                "rca.diagnose", attributes={"aiops.problem": str(_g(rec, "display_id") or "")})
    except Exception:  # noqa: BLE001
        pass
    return contextlib.nullcontext()


def diagnose_with_context(rec: dict, *, pre_filtro: bool = True) -> tuple[Diagnosis, dict]:
    """Igual a diagnose(), mas devolve também o CONTEXTO enriquecido (dados reais do Dynatrace).
    Usado pelo harness de regressão (eval/sidebyside.py) p/ o gate e o side-by-side sem coletar 2x.

    `pre_filtro=False` roda o LLM mesmo no alerta que a régua não entrega. É o que o harness quer:
    ele mede a qualidade do texto do LLM, e um diagnóstico sem LLM não tem o que medir."""
    with _span_do_diagnostico(rec) as sp:
        d, context = _diagnosticar(rec, pre_filtro=pre_filtro)
        try:
            if sp is not None and sp.is_recording():
                crit = d.criticidade
                sp.set_attribute("aiops.recipe", str(context.get("recipe") or ""))
                sp.set_attribute("aiops.origem", d.origem or "")
                sp.set_attribute("aiops.nivel", crit.nivel if crit else "nao_avaliada")
                sp.set_attribute("aiops.entregavel", bool(crit is None or crit.entregavel))
        except Exception:  # noqa: BLE001
            pass
    return d, context


def _diagnosticar(rec: dict, *, pre_filtro: bool) -> tuple[Diagnosis, dict]:
    depth = get_config().alerts.depth
    context = _enrich(rec)
    # A RÉGUA ANTES DO LLM: ela não lê o texto do LLM, então o veredito já sai daqui. Ver
    # _motivo_para_pular_llm. No caminho do LLM ela roda DE NOVO no fim, porque o escalonamento
    # pode ter preenchido coletores que ela lê.
    crit, crit_motivo = _avaliar_criticidade_com_motivo(rec, context)
    pular = _motivo_para_pular_llm(crit, context) if pre_filtro else ""
    if pular:
        _log.info("diagnóstico SEM LLM: %s.", pular)
        d = _diagnose_pre_filtrado(rec, context, pular)
    else:
        try:
            with proposito("diagnose"):
                d = _diagnose_llm(context)
            d.origem = "llm"
            _log.info("diagnóstico via LLM (confiança %.2f)", d.confidence)
            # Escalonamento BOUNDED: até escalate_max_rounds rodadas, budget GLOBAL de tool-calls, early-stop
            # quando a confiança não melhora ou a rodada não traz sinal novo. Só dispara em confiança baixa/
            # sinais faltando (raro após a coleta rica do 1º passe) → latência típica inalterada.
            rounds, budget = 0, depth.escalate_max_tool_calls
            while rounds < depth.escalate_max_rounds and budget > 0 and _should_escalate(d, context):
                from .agents import investigation_subagent  # lazy: evita import circular
                extra = investigation_subagent.run_investigation(rec, context, max_calls=budget)
                used = len(extra.get("tools_used", [])) if extra else 0
                if not used:
                    break                                   # early-stop: rodada sem sinal novo
                budget -= used
                rounds += 1
                _log.info("escalonamento rodada %d: %d tool-call(s) %s", rounds, used, extra.get("tools_used"))
                context = _merge_escalation(context, extra)
                prev = d.confidence
                with proposito("rediagnose"):
                    d = _diagnose_llm(context)               # re-síntese com o contexto mais rico
                d.origem = "llm"
                _log.info("re-diagnóstico (rodada %d, confiança %.2f)", rounds, d.confidence)
                if d.confidence <= prev:
                    break                                    # early-stop: sem ganho de confiança
        except Exception as exc:  # noqa: BLE001
            _log.warning("nenhum LLM disponível (%s); usando diagnóstico heurístico.", exc)
            d = _diagnose_heuristic(rec, context)
            d.origem = "heuristica"
        crit, crit_motivo = _avaliar_criticidade_com_motivo(rec, context)
    d.confidence = _calibrated_confidence(d.confidence, context)  # exibida ≤ o que a evidência sustenta
    d.metrics = _build_metrics(rec, context)
    d.investigation = _build_investigation(rec, context)  # trilha determinística (services/trace.ids/passos)
    d.exceptions = _build_exceptions(context)              # lista de exceções reais (span.events) p/ o card
    d.failure_signatures = context.get("failure_signatures") or []  # correlação serviço·endpoint·código·exceção
    d.spans = _build_spans(context)                       # spans/traces que falharam (seção 'Spans analisados')
    d.deploys = _build_deploys(rec, context)              # deploys recentes correlacionados (⚠️ se perto do alerta)
    d.deploy_impact = _build_deploy_impact(context)       # causalidade: regressão confirmada depois vs D-1/D-7
    d.deploy_verdict = _build_deploy_verdict(context)     # veredito: deploy É/NÃO a causa (troca vs restart/estável)
    d.business_impact = _build_business_impact(context)   # impacto no negócio (bizevents): queda vs mediana sazonal
    d.failure_payloads = _build_failure_payloads(context) # motivo da falha extraído do payload dos bizevents
    d.downstream = _build_downstream(context)             # destinos downstream + exceção real do callee
    d.k8s_events = _build_k8s_events(context)             # eventos k8s de falha (crashloop/OOM/probe)
    d.codigo = _build_codigo(context)                     # 🧭 onde no código (repo/arquivo/linha + link)
    d.mudou = _build_mudou(context)                       # 🧾 versão na namespace do alerta x commits do repo
    d.impacto = _build_impacto(context)                   # 📣 quem depende deste no código
    d.quem = _build_quem(context)                         # 👥 quem mexeu por último
    d.passos = _build_passos(context, d)                  # 🛠 primeiros passos com comando pronto
    d.lacunas = _build_lacunas(context)                   # o que não deu para ver
    d.evidence_depth = _evidence_depth(context)           # profundidade da evidência (≠ confiança na causa)
    d.recurrence_series = context.get("recurrence_series") or []  # série diária p/ a sparkline do card
    d.criticidade, d.criticidade_motivo = crit, crit_motivo  # veredito da régua p/ a flag do card
    _registrar_decisao(d, context)
    return d, context


def _diagnose_heuristic(rec: dict, context: dict | None = None) -> Diagnosis:
    """Fallback SEM LLM: monta o DRILLDOWN a partir dos dados JÁ COLETADOS (nunca manda a pessoa
    'olhar no Dynatrace' — isso seria delegar o que o agente já fez). Degrada com honestidade,
    sinalizando na hipótese/última camada que o modelo ficou indisponível."""
    context = context or {}
    cat = _g(rec, "event.category")
    status = _g(rec, "event.status")
    name = _g(rec, "event.name", default="Problem")
    sh = context.get("service_health") or {}
    hh = context.get("host_health") or {}
    si = context.get("service_infra") or {}
    bd = context.get("span_breakdown") or []
    ex = context.get("exceptions") or []
    fr = context.get("failing_requests") or []
    bl = context.get("baseline") or {}

    steps = [CausalStep(camada="Sintoma",
                        detalhe=f"{name} (categoria {cat or 'N/A'}, status {status or '-'}).")]
    if sh.get("response_time"):
        steps.append(CausalStep(camada="Tempo de resposta",
            detalhe=f"tempo de resposta do serviço atingiu máx {_fmt_num(sh['response_time']['max'] / 1000)} ms na janela."))
    if sh.get("failures"):
        steps.append(CausalStep(camada="Falhas",
            detalhe=f"falhas no serviço atingiram máx {_fmt_num(sh['failures']['max'])} por intervalo."))
    if bd and isinstance(bd, list):
        top = bd[0]
        label = _endpoint_label(context) or top.get("span.name", "?")
        steps.append(CausalStep(camada="Endpoint",
            detalhe=f"operação mais crítica: {label} (p90 {_dur_ms(top.get('p90'))}, "
                    f"falhas {_fmt_num(top.get('failures'))})."))
    if fr:
        f0 = fr[0]
        tids = ", ".join(t for t in (r.get("trace.id") for r in fr) if t)[:120]
        steps.append(CausalStep(camada="Requisições falhas",
            detalhe=f"{len(fr)} requisição(ões) falharam, ex. {f0.get('endpoint.name', '?')} "
                    f"HTTP {f0.get('http.response.status_code', '?')} (trace.ids: {tids})."))
    if ex:
        t = ex[0]
        steps.append(CausalStep(camada="Exception",
            detalhe=f"assinatura predominante {_exc_label(t)} "
                    f"status {t.get('http.response.status_code', '?')} ×{t.get('count', '?')}."))
    if hh.get("cpu"):
        steps.append(CausalStep(camada="Infra (host)", detalhe=f"CPU do host atingiu máx {_fmt_num(hh['cpu']['max'])}%."))
    if si.get("cpu"):
        gc = f", GC suspensão máx {_fmt_num(si['gc']['max'])}" if si.get("gc") else ""
        steps.append(CausalStep(camada="Infra (processo)",
            detalhe=f"CPU do processo máx {_fmt_num(si['cpu']['max'])}%{gc}."))
    if bl:
        rate = bl.get("failure_rate_avg_pct")
        steps.append(CausalStep(camada="Baseline",
            detalhe=(f"failure rate médio de {_fmt_num(rate)}% nos últimos {bl.get('days', '?')} dias "
                     f"({'crônico' if isinstance(rate, (int, float)) and rate >= 20 else 'variação recente'})."
                     if rate is not None else f"baseline de {bl.get('days', '?')} dias coletado.")))
    if context.get("changes"):
        steps.append(CausalStep(camada="Mudança correlacionada",
            detalhe="há deploy/mudança na janela do incidente coincidindo com o início do problem."))
    steps.append(CausalStep(camada="Causa raiz",
        detalhe=(f"análise detalhada indisponível ({HEURISTIC_MARKER}: modelo de linguagem fora); "
                 "cadeia acima montada a partir dos dados já coletados do Dynatrace.")))

    return Diagnosis(
        hypothesis=f"{_heuristic_headline(rec, context)} [{HEURISTIC_MARKER}]",
        confidence=0.6 if status else 0.5,
        drilldown=steps,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Teste local: Dynatrace -> diagnóstico -> Teams.")
    parser.add_argument("--list", action="store_true", help="Lista problems recentes")
    parser.add_argument("--problem", default="", help="display_id do problem (ex.: P-1000002)")
    parser.add_argument("--hours", type=int, default=168, help="Janela em horas (--list)")
    parser.add_argument("--limit", type=int, default=20, help="Máximo de problems (--list)")
    parser.add_argument("--send", action="store_true", help="Enviar de verdade ao Teams (senão, dry-run)")
    parser.add_argument("--forcar-llm", action="store_true",
                        help="Roda o LLM mesmo quando a régua já decidiu que o alerta não vai ao Teams")
    args = parser.parse_args()

    setup_observability()

    if args.list:
        recs = dynatrace_api.list_problems(hours=args.hours, limit=args.limit)
        print(f"{len(recs)} problems (últimas {args.hours}h):")
        for r in recs:
            print(f"  {_g(r, 'display_id'):<14} {_g(r, 'event.category'):<14} "
                  f"{_g(r, 'event.status'):<8} {_g(r, 'event.start'):<30} {_g(r, 'event.name')}")
        return

    if args.problem:
        rec = dynatrace_api.get_problem(args.problem)
        if not rec:
            print(f"Problem '{args.problem}' não encontrado (últimos 30 dias).")
            return
        problem = to_problem(rec)
        diagnosis = diagnose(rec, pre_filtro=not args.forcar_llm)
        target = get_config().alerts.route({}).name  # canal Teams pela regra default
        result = teams.send(target, problem, diagnosis, dry_run=(not args.send))
        print(f"\nproblem={result.problem_id} teams='{result.teams_target}' "
              f"dry_run={result.dry_run} enviado={result.sent}")
        return

    parser.print_help()


if __name__ == "__main__":
    main()
