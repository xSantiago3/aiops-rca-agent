"""Sub-agente de INVESTIGAÇÃO ESCALONADA (spec: AGENT-investigation).

Rodada extra de TOOL-USE com TETO RÍGIDO, disparada só quando o 1º passe do diagnóstico é fraco
(baixa confiança ou sinais-chave vazios). O modelo escolhe UMA ferramenta por vez para buscar dados
adicionais/mais profundos do Dynatrace (seguir a trilha: downstream, GC/threads/pool, log específico);
executamos e realimentamos a observação — igual ao laço do sql_subagent, porém sobre tools em vez de SQL.

NÃO é ReAct aberto: janela de tempo fixada por nós, DQL só read-only e guardado, no máx
`escalate_max_tool_calls` chamadas. `generate_fn` é injetável para testar sem LLM.

ONDE MEXER: o teto (config depth.escalate_max_tool_calls) e o registro de tools (_dispatch).
"""

from __future__ import annotations

from typing import Any, Callable, Optional

from ..config import get_config
from ..observability import get_logger
from ..tools import dynatrace_api, kbgraph_mcp

_log = get_logger(__name__)

# Sinais que o 1º passe (alerts._enrich) pode ter coletado — informamos ao planner p/ não re-pedir.
_SIGNAL_KEYS = ["error_logs", "events", "spans", "span_breakdown",
                "service_health", "service_infra", "host_health", "changes",
                "failing_requests", "exceptions", "stacktrace", "baseline"]

_MAX_RECORDS = 20   # trunca records devolvidos ao LLM (orçamento de contexto)
_MAX_FONTE = 4000   # chars de código-fonte devolvidos ao LLM (o payload do re-diagnóstico tem 32k)
_ID_DE_NO = __import__("re").compile(r"^[A-Za-z0-9._:#$/<>-]+$")   # `repo::pacote.Classe#metodo`


class _Grafo:
    """As tools do GRAFO DE CÓDIGO no escalonamento.

    Antes o subagente só tinha Dynatrace: o drill-down parava na exceção e no endpoint, e quem
    chegava à LINHA de código era o self-healing, minutos depois. Uma sessão MCP por investigação,
    aberta só se o modelo pedir uma tool do grafo."""

    def __init__(self) -> None:
        self._s: kbgraph_mcp.Sessao | None = None

    def _sessao(self) -> kbgraph_mcp.Sessao:
        if self._s is None:
            self._s = kbgraph_mcp.Sessao()
        return self._s

    def codigo(self, node_id: str) -> Any:
        """O código-fonte da função, pelo `id` que o grafo devolveu no casamento exato.

        `read_source` pede o `elementId` do Neo4j; o casamento devolve o `id` de propriedade. O
        `run_cypher` (read-only, com guarda no grafo) traduz -- e o id só entra na consulta se tiver
        cara de id de nó."""
        if not _ID_DE_NO.match(node_id or ""):
            return {"_recusado": "node_id invalido (use um `id` de codigo_conhecido)"}
        linhas = self._sessao().chamar("run_cypher",
                                       query=f"MATCH (n:Function {{id: '{node_id}'}}) RETURN elementId(n) AS eid LIMIT 1")
        linhas = linhas if isinstance(linhas, list) else [linhas]
        eid = (linhas[0] or {}).get("eid") if linhas and isinstance(linhas[0], dict) else None
        if not eid:
            return {"_vazio": f"nó {node_id} não está no grafo"}
        fonte = self._sessao().chamar("read_source", node_id=eid, max_chars=_MAX_FONTE)
        if isinstance(fonte, dict) and isinstance(fonte.get("source"), str):
            fonte = {**fonte, "source": fonte["source"][:_MAX_FONTE]}
        return fonte

    def quem_lanca(self, excecao: str) -> Any:
        return self._sessao().chamar("who_throws", exception=excecao, limit=10)

    def quem_chama(self, path: str, method: str | None = None) -> Any:
        args = {"path": path, **({"method": method} if method else {})}
        return self._sessao().chamar("endpoint_callers", **args)
_DQL_POLL = 12      # poll curto p/ o dql guardado (contém latência/custo)


def _as_ids(v: Any) -> list[str]:
    """Normaliza args de entidades para list[str] (o LLM às vezes manda string única)."""
    if isinstance(v, str):
        return [v]
    if isinstance(v, list):
        return [str(x) for x in v if x]
    return []


def _trim(obs: Any) -> Any:
    """Limita o tamanho da observação devolvida ao LLM (listas grandes)."""
    return obs[:_MAX_RECORDS] if isinstance(obs, list) else obs


def _guarded_dql(query: str, timeframe: str) -> Any:
    """DQL READ-ONLY guardado: só 'fetch'/'timeseries'; exige a janela do incidente; poll curto.
    Erros nunca quebram — viram observação que o modelo pode corrigir na próxima iteração."""
    q = (query or "").strip()
    low = q.lower()
    if not (low.startswith("fetch ") or low.startswith("fetch\n") or low.startswith("timeseries")):
        return {"_recusado": "só consultas read-only são permitidas (comece com 'fetch' ou 'timeseries')"}
    if "from:" not in low:
        return {"_recusado": f"inclua a janela do incidente na query, ex.: {timeframe}"}
    try:
        recs = dynatrace_api.dql(q, poll_attempts=_DQL_POLL)
    except Exception as exc:  # noqa: BLE001 — best-effort; observação de erro p/ o modelo
        return {"_erro": str(exc)[:200]}
    return recs[:_MAX_RECORDS]


def _dispatch(action: dict, *, timeframe: str, ids: list[str],
              service_ids: list[str], host_ids: list[str], namespace: str | None = None,
              grafo: "_Grafo | None" = None) -> Any:
    """Executa a tool escolhida pelo modelo (janela fixada por nós). Tool desconhecida degrada."""
    tool = action.get("tool")
    args = action.get("args") or {}
    if tool in ("codigo", "quem_lanca", "quem_chama"):
        if grafo is None:
            return {"_indisponivel": "grafo de código não está ligado neste tenant"}
        if tool == "codigo":
            return grafo.codigo(str(args.get("node_id") or ""))
        if tool == "quem_lanca":
            return grafo.quem_lanca(str(args.get("exception") or ""))
        return grafo.quem_chama(str(args.get("path") or ""), args.get("method") or None)
    if tool == "spans":
        return _trim(dynatrace_api.fetch_spans(_as_ids(args.get("entity_ids")) or ids, timeframe,
                                               limit=min(int(args.get("limit", 30) or 30), 50)))
    if tool == "span_breakdown":
        return _trim(dynatrace_api.fetch_span_breakdown(_as_ids(args.get("service_ids")) or service_ids, timeframe))
    if tool == "failing_requests":
        return _trim(dynatrace_api.fetch_failing_requests(_as_ids(args.get("service_ids")) or service_ids,
                                                          timeframe, limit=min(int(args.get("limit", 8) or 8), 20)))
    if tool == "exceptions":
        return _trim(dynatrace_api.fetch_exceptions(_as_ids(args.get("service_ids")) or service_ids, timeframe))
    if tool == "stacktrace":
        return dynatrace_api.fetch_stacktrace(_as_ids(args.get("service_ids")) or service_ids, timeframe)
    if tool == "baseline":
        return dynatrace_api.fetch_baseline(_as_ids(args.get("service_ids")) or service_ids,
                                            days=min(int(args.get("days", 7) or 7), 30))
    if tool == "service_health":
        return dynatrace_api.fetch_service_health(_as_ids(args.get("service_ids")) or service_ids, timeframe)
    if tool == "service_infra":
        return dynatrace_api.fetch_service_infra(_as_ids(args.get("service_ids")) or service_ids, timeframe)
    if tool == "host_health":
        return dynatrace_api.fetch_host_health(_as_ids(args.get("host_ids")) or host_ids, timeframe)
    if tool == "error_logs":
        return _trim(dynatrace_api.fetch_error_logs(
            timeframe, limit=min(int(args.get("limit", 25) or 25), 50),
            namespace=namespace, entity_ids=(None if namespace else ids)))
    if tool == "events":
        return _trim(dynatrace_api.fetch_events(_as_ids(args.get("entity_ids")) or ids, timeframe))
    if tool == "changes":
        return _trim(dynatrace_api.fetch_change_events(timeframe))
    if tool == "dql":
        return _guarded_dql(str(args.get("query", "")), timeframe)
    return {"_desconhecida": tool}


def _default_generate(state: dict) -> str:
    """Gerador padrão: chama a cadeia de LLMs com o prompt do planner (import preguiçoso)."""
    from ..llm import invoke_chat
    from ..prompts import investigation
    return invoke_chat(investigation.build_messages(state), purpose="plan").content


def run_investigation(
    rec: dict,
    context: dict,
    *,
    generate_fn: Callable[[dict], Any] | None = None,   # injetável p/ teste (recebe state, devolve JSON/str)
    max_calls: Optional[int] = None,
) -> dict:
    """Roda a investigação dirigida com teto rígido. Devolve {"escalated":[...], "tools_used":[...]}
    ou {} se nada útil foi coletado. NUNCA levanta (best-effort) — o diagnóstico segue com o que tiver."""
    from ..alerts import _affected_ids, _namespace, _parse_json, _window  # lazy: evita import circular

    depth = get_config().alerts.depth
    max_calls = max_calls if max_calls is not None else depth.escalate_max_tool_calls
    gen = generate_fn or _default_generate

    timeframe, window = _window(rec)
    ids = _affected_ids(rec)
    service_ids = [i for i in ids if i.startswith("SERVICE-")]
    host_ids = [i for i in ids if i.startswith("HOST-")]
    namespace = _namespace(rec)

    problem = context.get("problem", rec)
    base_state = {
        "problem": {"id": problem.get("display_id") or problem.get("event.id"),
                    "titulo": problem.get("event.name"), "categoria": problem.get("event.category")},
        "affected_entities": context.get("affected_entities", []),
        "window": {"timeframe": timeframe, **(window or {})},
        "ja_coletado": [k for k in _SIGNAL_KEYS if context.get(k)],
    }
    grafo = _Grafo() if kbgraph_mcp.enabled() else None
    if grafo is not None:
        # O que o grafo JÁ casou, para o modelo poder pedir o código pelo `id` (tool `codigo`).
        repo = (context.get("repo_resolvido") or {}).get("repo")
        base_state["codigo_conhecido"] = [
            {"id": n.get("id"), "classe": str(n.get("fqcn") or "").rsplit(".", 1)[-1], "metodo": n.get("name"),
             "repo": n.get("repo"), "linha": n.get("line")}
            for n in (context.get("kbgraph") or {}).get("code_for_failure") or []
            if isinstance(n, dict) and n.get("id") and (not repo or n.get("repo") in (None, repo))][:5]
        if repo:
            base_state["repo_do_alerta"] = repo

    findings: list[dict] = []
    tools_used: list[str] = []
    observations: list[dict] = []

    for _ in range(max(0, int(max_calls))):
        state = {**base_state, "observacoes": observations, "_com_grafo": grafo is not None}
        try:
            raw = gen(state)
            action = _parse_json(raw) if isinstance(raw, str) else raw
        except Exception as exc:  # noqa: BLE001 — geração/parse falhou: encerra a rodada
            _log.warning("investigação: geração/parse falhou (%s); encerrando.", exc)
            break
        if not isinstance(action, dict) or action.get("done") or not action.get("tool"):
            break
        try:
            obs = _dispatch(action, timeframe=timeframe, ids=ids,
                            service_ids=service_ids, host_ids=host_ids, namespace=namespace, grafo=grafo)
        except Exception as exc:  # noqa: BLE001 — tool falhou: vira observação, não quebra
            obs = {"_erro": str(exc)[:200]}
        tools_used.append(action["tool"])
        findings.append({"tool": action["tool"], "args": action.get("args") or {}, "observacao": obs})
        observations.append({"tool": action["tool"], "resultado": obs})
        _log.info("investigação: tool '%s' executada (%d/%d).", action["tool"], len(tools_used), max_calls)

    return {"escalated": findings, "tools_used": tools_used} if findings else {}
