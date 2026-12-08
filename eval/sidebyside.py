"""Harness side-by-side: AGENTE vs DYNATRACE REAL, por tipo de event.name (spec: EVAL-sidebyside).

Para cada event.name único das últimas horas, roda o diagnóstico do agente AO VIVO contra o Dynatrace,
salva um snapshot (contexto real + diagnóstico) e produz um relatório comparando "o que o agente trouxe
× o que existia no Dynatrace", aplicando:
  - GATE DETERMINÍSTICO (rca_agent.eval_rules) — reprova auto-delegação e falhas estruturais;
  - JUIZ LLM (rca_agent.prompts.eval_judge) — veredito qualitativo por seção (OK/PARCIAL/ERRO).

Uso:
    python -m eval.sidebyside --hours 720 --per-name 1        # ao vivo (Dynatrace + LLM reais)
    python -m eval.sidebyside --hours 720 --no-judge          # só gate determinístico (sem LLM)
    python -m eval.sidebyside --offline                       # re-roda o gate sobre snapshots salvos

Snapshots -> eval/snapshots/<categoria>/<display_id>.json  (gitignored: dado real sensível)
Relatório -> eval/reports/sidebyside_<timestamp>.md (+ .json)
"""

from __future__ import annotations

import argparse
import glob
import json
import os
from datetime import datetime

from rca_agent import alerts, eval_rules
from rca_agent.observability import get_logger, setup_observability
from rca_agent.tools import dynatrace_api, teams

_log = get_logger(__name__)

_BASE = os.path.dirname(__file__)
SNAP_DIR = os.path.join(_BASE, "snapshots")
REPORT_DIR = os.path.join(_BASE, "reports")
LABELS_DIR = os.path.join(_BASE, "labels")   # ground-truth manual opcional: labels/<display_id>.json {"root_cause": "..."}


def _accuracy(rec: dict, diagnosis: dict) -> dict:
    """RÉGUA de acurácia: a hipótese/drilldown CITAM a causa raiz esperada? Rótulo = label manual
    (eval/labels/<id>.json) senão a RCA do próprio Davis (root_cause_entity_name). Devolve
    {label, fonte, match} ou {label: None} quando não há ground-truth (não pontua)."""
    import re
    did = _g(rec, "display_id")
    label, fonte = None, "davis"
    lp = os.path.join(LABELS_DIR, f"{did}.json")
    if os.path.exists(lp):
        try:
            label = (json.load(open(lp, encoding="utf-8")) or {}).get("root_cause"); fonte = "manual"
        except Exception:  # noqa: BLE001
            label = None
    if not label:
        rc = rec.get("root_cause_entity_name")
        label = str(rc[0] if isinstance(rc, list) and rc else rc or "").strip()
    if not label:
        return {"label": None}
    toks = re.findall(r"[\w.:-]{4,}", label)                     # núcleo: maior token (ex.: 'iam-keycloak', IP)
    core = max(toks, key=len) if toks else label
    dd = " ".join(s.get("detalhe", "") for s in (diagnosis.get("drilldown") or []))
    text = f"{diagnosis.get('hypothesis', '')} {dd}".lower()
    return {"label": label, "fonte": fonte, "match": core.lower() in text or label.lower() in text}

# Sinais que o agente PODE coletar do Dynatrace — usados no "agente trouxe × realidade".
# (failing_requests/exceptions/stacktrace/baseline só rodam p/ tipos ERROR/SLOWDOWN/custom via recipe.)
_SIGNALS = ["error_logs", "events", "spans", "span_breakdown", "service_health",
            "service_infra", "host_health", "changes",
            "failing_requests", "exceptions", "stacktrace", "baseline"]


def _g(rec: dict, key: str, default: str = "") -> str:
    v = rec.get(key)
    return str(v) if v not in (None, "") else default


def _select(recs: list[dict], per_name: int) -> list[dict]:
    """Escolhe até `per_name` problems por event.name único (cobre a variedade de tipos)."""
    seen: dict[str, int] = {}
    out: list[dict] = []
    for r in recs:
        name = _g(r, "event.name", "(sem título)")
        if seen.get(name, 0) < per_name:
            seen[name] = seen.get(name, 0) + 1
            out.append(r)
    return out


def _coverage(context: dict) -> dict[str, bool]:
    """Quais sinais o agente efetivamente trouxe (não-vazios) nesta rodada."""
    return {s: bool(context.get(s)) for s in _SIGNALS}


def _run_one(display_id: str, use_judge: bool) -> dict:
    """Roda o agente ao vivo para um problem e monta o registro de avaliação."""
    rec = dynatrace_api.get_problem(display_id)
    if not rec:
        return {"display_id": display_id, "error": "problem não encontrado"}
    problem = alerts.to_problem(rec)
    # pre_filtro=False: o harness mede o texto do LLM, entao o LLM roda mesmo no que a regua nao entrega
    diagnosis, context = alerts.diagnose_with_context(rec, pre_filtro=False)

    findings = eval_rules.evaluate(diagnosis, context)
    result = {
        "display_id": problem.problem_id,
        "event_name": _g(rec, "event.name"),
        "event_category": _g(rec, "event.category"),
        "status": _g(rec, "event.status"),
        "coverage": _coverage(context),
        "gate": {
            "pass": not eval_rules.has_regression(findings),
            "findings": [{"rule": f.rule, "severity": f.severity, "message": f.message,
                          "subject": f.subject} for f in findings],
        },
        "diagnosis": diagnosis.model_dump(),
        "accuracy": _accuracy(rec, diagnosis.model_dump()),
        "card_markdown": teams.render_markdown(problem, diagnosis),
    }
    if use_judge:
        try:
            from rca_agent.prompts import eval_judge
            result["judge"] = eval_judge.judge(problem, diagnosis, context)
        except Exception as exc:  # noqa: BLE001 — juiz é best-effort; degrada p/ só gate
            _log.warning("juiz LLM indisponível (%s); seguindo só com o gate.", exc)
            result["judge"] = {"error": str(exc)}

    _write_snapshot(rec, context, result)
    return result


def _write_snapshot(rec: dict, context: dict, result: dict) -> None:
    cat = result.get("event_category") or "OUTROS"
    out_dir = os.path.join(SNAP_DIR, cat)
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"{result['display_id'] or 'problem'}.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"problem": rec, "context": context, "diagnosis": result["diagnosis"],
                   "gate": result["gate"], "judge": result.get("judge")},
                  fh, ensure_ascii=False, indent=2, default=str)


def _render_report(results: list[dict]) -> str:
    total = len(results)
    passed = sum(1 for r in results if r.get("gate", {}).get("pass"))
    scored = [r for r in results if (r.get("accuracy") or {}).get("label")]
    acc = sum(1 for r in scored if (r.get("accuracy") or {}).get("match"))
    lines = [
        f"# Side-by-side — agente vs Dynatrace ({datetime.now():%d/%m/%Y %H:%M})", "",
        f"**Gate determinístico:** {passed}/{total} PASS · {total - passed} FAIL",
        (f"**Acurácia vs RCA (Davis/label):** {acc}/{len(scored)} citam a causa apontada"
         if scored else "**Acurácia:** sem ground-truth (Davis não apontou RCA / sem label)"), "",
    ]
    for r in results:
        if r.get("error"):
            lines += [f"## {r['display_id']} — ERRO: {r['error']}", ""]
            continue
        gate = r["gate"]
        badge = "✅ PASS" if gate["pass"] else "❌ FAIL"
        lines += [
            f"## {r['event_name']} — `{r['display_id']}` ({r['event_category']}) {badge}", "",
            "**Agente trouxe × realidade (sinais coletados):**",
            "  " + " · ".join(f"{'✔' if v else '✗'} {k}" for k, v in r["coverage"].items()), "",
        ]
        if gate["findings"]:
            lines.append("**Achados do gate:**")
            for f in gate["findings"]:
                mark = "❌" if f["severity"] == "error" else "⚠️"
                sub = f" — _{f['subject']}_" if f["subject"] else ""
                lines.append(f"- {mark} [{f['rule']}] {f['message']}{sub}")
            lines.append("")
        judge = r.get("judge") or {}
        if judge and "error" not in judge:
            lines.append("**Juiz LLM:**")
            for sec in ("causa_raiz", "profundidade"):
                v = judge.get(sec, {})
                if isinstance(v, dict):
                    lines.append(f"- {sec}: **{v.get('veredito', '?')}** — {v.get('justificativa', '')}")
            deleg = judge.get("auto_delegacao") or []
            if deleg:
                lines.append(f"- ⚠️ auto-delegação apontada pelo juiz: {deleg}")
            lines.append("")
        diag = r["diagnosis"]
        lines += [f"**Causa raiz:** {diag.get('hypothesis', '—')}", ""]
        dd = diag.get("drilldown", [])
        if dd:
            lines += ["**Drilldown da causa raiz:**"]
            lines += [f"{i}. **{s.get('camada', '')}** — {s.get('detalhe', '')}" for i, s in enumerate(dd, 1)]
        inv = diag.get("investigation") or {}
        if inv and (inv.get("steps") or inv.get("services") or inv.get("trace_ids")):
            lines += ["", "**Investigação (como foi feito o drilldown):**"]
            if inv.get("services"):
                lines.append(f"- Serviços analisados: {', '.join(inv['services'])}")
            if inv.get("trace_ids"):
                lines.append(f"- Trace.ids analisados: {', '.join(inv['trace_ids'])}")
            lines += [f"{i}. {step}" for i, step in enumerate(inv.get("steps", []), 1)]
        lines += [""]
    return "\n".join(lines) + "\n"


def _write_report(results: list[dict]) -> str:
    os.makedirs(REPORT_DIR, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    md_path = os.path.join(REPORT_DIR, f"sidebyside_{ts}.md")
    with open(md_path, "w", encoding="utf-8") as fh:
        fh.write(_render_report(results))
    with open(os.path.join(REPORT_DIR, f"sidebyside_{ts}.json"), "w", encoding="utf-8") as fh:
        json.dump(results, fh, ensure_ascii=False, indent=2, default=str)
    return md_path


def _run_offline() -> list[dict]:
    """Re-roda o gate sobre os snapshots já salvos (sem rede/LLM)."""
    results: list[dict] = []
    for path in sorted(glob.glob(os.path.join(SNAP_DIR, "*", "*.json"))):
        with open(path, "r", encoding="utf-8") as fh:
            snap = json.load(fh)
        diag, ctx = snap.get("diagnosis", {}), snap.get("context", {})
        findings = eval_rules.evaluate(diag, ctx)
        rec = snap.get("problem", {})
        results.append({
            "display_id": _g(rec, "display_id"), "event_name": _g(rec, "event.name"),
            "event_category": _g(rec, "event.category"), "status": _g(rec, "event.status"),
            "coverage": _coverage(ctx),
            "gate": {"pass": not eval_rules.has_regression(findings),
                     "findings": [{"rule": f.rule, "severity": f.severity, "message": f.message,
                                   "subject": f.subject} for f in findings]},
            "diagnosis": diag, "accuracy": _accuracy(rec, diag), "judge": snap.get("judge"),
        })
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="Side-by-side do agente vs Dynatrace real, por event.name.")
    parser.add_argument("--hours", type=int, default=720, help="Janela p/ listar problems")
    parser.add_argument("--limit", type=int, default=100, help="Máx de problems a listar antes de agrupar")
    parser.add_argument("--per-name", type=int, default=1, help="Quantos problems por event.name único")
    parser.add_argument("--no-judge", action="store_true", help="Não usar o juiz LLM (só gate determinístico)")
    parser.add_argument("--offline", action="store_true", help="Re-rodar o gate sobre snapshots salvos")
    args = parser.parse_args()

    setup_observability()

    if args.offline:
        results = _run_offline()
        if not results:
            print(f"[sidebyside] Nenhum snapshot em {SNAP_DIR}. Rode ao vivo primeiro.")
            return
    else:
        try:
            recs = dynatrace_api.list_problems(hours=args.hours, limit=args.limit)
        except Exception as exc:  # noqa: BLE001
            print(f"[sidebyside] Dynatrace indisponível ({exc}). Use --offline ou configure o .env.")
            return
        selected = _select(recs, args.per_name)
        print(f"[sidebyside] {len(selected)} problems selecionados ({len(recs)} listados). Rodando ao vivo...")
        results = [_run_one(_g(r, "display_id", "event.id"), use_judge=not args.no_judge) for r in selected]

    md_path = _write_report(results)
    passed = sum(1 for r in results if r.get("gate", {}).get("pass"))
    fails = [r["display_id"] for r in results if not r.get("gate", {}).get("pass")]
    print(f"[sidebyside] Relatório: {md_path}")
    print(f"[sidebyside] Gate: {passed}/{len(results)} PASS" + (f" · FAIL: {fails}" if fails else ""))


if __name__ == "__main__":
    main()
