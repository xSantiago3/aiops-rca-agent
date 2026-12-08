"""Sink do Microsoft Teams via webhook do Workflows (spec: TOOL-teams).

Monta um Adaptive Card com o diagnóstico do problem e posta no canal (envelope do Workflows).
Respeita o DRY-RUN: se ligado, MOSTRA o card e o canal-alvo SEM enviar.

ONDE MEXER: o layout do card (build_card) e o estilo. Webhook/canal ficam em alerts.yaml + .env.
"""

from __future__ import annotations  # anotações de tipo adiantadas

import json  # serializa o card para o arquivo (backend=file)
import os  # cria a pasta de saída (backend=file)
from html import escape  # escapa valores no HTML do e-mail
from typing import Any  # tipo genérico

from .. import dedupe  # throttle diário (gate de entrega)
from ..config import EmailConfig, get_config  # config (alerts.yaml + segredos)
from ..models import HEURISTIC_MARKER, AlertResult, Diagnosis, DynatraceProblem  # schemas
from ..observability import get_logger  # logger
from .. import otel  # evento do que foi silenciado
from .base import ToolError  # erro padrão de tool

_log = get_logger(__name__)  # logger deste módulo

# Cor do card por severidade do Dynatrace (Adaptive Card "style"/"color").
_SEVERITY_COLOR = {
    "AVAILABILITY": "attention",   # vermelho
    "ERROR": "attention",          # vermelho
    "PERFORMANCE": "warning",      # amarelo
    "RESOURCE_CONTENTION": "warning",
    "CUSTOM_ALERT": "accent",
}

# Ícone (emoji) por severidade — aparece no cabeçalho do card.
_SEVERITY_ICON = {
    "AVAILABILITY": "🔴",
    "ERROR": "🛑",
    "PERFORMANCE": "⏱️",
    "RESOURCE_CONTENTION": "📈",
    "CUSTOM_ALERT": "🔔",
}


def _subject_tag() -> str:  # tag do tenant no assunto (multi-tenant): ex. "[RCA]", "[Tenant X]" ou ""
    return (get_config().settings.subject_tag or "").strip()


def _fact(title: str, value: str) -> dict[str, str]:  # um par título/valor do FactSet
    return {"title": title, "value": value or "—"}


def _is_degraded(diagnosis: Diagnosis) -> bool:  # diagnóstico veio do heurístico (LLM fora)?
    return HEURISTIC_MARKER in (diagnosis.hypothesis or "")


def _confidence_text(diagnosis: Diagnosis) -> str:  # texto de confiança (ou aviso de modo degradado)
    if _is_degraded(diagnosis):
        return "⚠️ degradado (LLM indisponível)"
    return f"{diagnosis.confidence:.0%}"


def _depth_color(depth: str) -> str:  # cor da profundidade da evidência (rica=verde, média=amarelo, rasa=vermelho)
    if depth.startswith("rica"):
        return "good"
    if depth.startswith("média"):
        return "warning"
    return "attention"


def _pct(value: str) -> float | None:
    """Número de uma métrica percentual ('18.72%'/'96%' -> float). None se não for %."""
    s = str(value or "").strip()
    if not s.endswith("%"):
        return None
    try:
        return float(s[:-1].strip().replace(",", "."))
    except ValueError:
        return None


def _vbar_chart(series: list[dict]) -> list[dict[str, Any]]:
    """Gráfico de BARRAS VERTICAIS (recorrência por dia), série [{day,count}]: colunas com altura ∝ contagem via
    Container.minHeight + verticalContentAlignment=Bottom, com a CONTAGEM em cima e a DATA (dd/mm) embaixo de
    cada barra. Barra do PICO em vermelho ('attention'), demais em azul ('accent')."""
    pts = [{"day": str(d.get("day") or ""), "count": max(0, int(d.get("count") or 0))}
           for d in series if isinstance(d, dict)]
    if not pts:
        return []
    mx = max(p["count"] for p in pts) or 1
    columns = []
    for p in pts:
        height = 8 + round(p["count"] / mx * 56)                    # 8..64px (barras grandes e visíveis)
        style = "attention" if (p["count"] == mx and mx > 0) else "accent"   # pico do período em vermelho
        columns.append({
            "type": "Column", "width": "stretch", "verticalContentAlignment": "Bottom", "spacing": "Small",
            "items": [
                {"type": "TextBlock", "text": str(p["count"]), "size": "Small", "weight": "Bolder",
                 "horizontalAlignment": "Center", "spacing": "None"},                       # contagem em cima
                {"type": "Container", "minHeight": f"{height}px", "style": style,
                 "roundedCorners": True, "showBorder": True,
                 "items": [{"type": "TextBlock", "text": " ", "size": "Small", "spacing": "None"}]},
                {"type": "TextBlock", "text": p["day"], "size": "Small", "isSubtle": True,
                 "horizontalAlignment": "Center", "spacing": "None", "wrap": False},         # data embaixo
            ]})
    return [
        {"type": "TextBlock", "text": "Recorrência por dia", "weight": "Bolder",
         "size": "Small", "spacing": "Medium", "wrap": True},
        {"type": "ColumnSet", "columns": columns, "spacing": "Small"},
        {"type": "TextBlock",
         "text": f"{sum(p['count'] for p in pts)} em {len(pts)} dias · pico em vermelho",
         "size": "Small", "isSubtle": True, "spacing": "None", "wrap": True},
    ]


def _kpis(diagnosis: Diagnosis) -> list[tuple[str, str, str]]:
    """Escolhe até 4 KPIs (rótulo, valor, cor) das métricas p/ a faixa de destaque no topo do card.
    Adapta-se ao tipo: serviço mostra falhas/afetadas/recorrência; recurso mostra CPU/memória."""
    m = diagnosis.metrics or {}
    out: list[tuple[str, str, str]] = []
    if m.get("Failure rate (janela)"):
        out.append(("Failure rate", m["Failure rate (janela)"], "attention"))
    if m.get("Requisições afetadas (janela)"):
        out.append(("Afetadas", m["Requisições afetadas (janela)"], "attention"))
    elif m.get("Usuários afetados"):
        out.append(("Usuários afet.", m["Usuários afetados"], "attention"))
    for k, lbl in (("CPU (máx)", "CPU"), ("CPU processo (máx)", "CPU proc."),
                   ("Memória (máx)", "Memória"), ("Memória processo (máx)", "Mem. proc.")):
        if m.get(k) and len(out) < 3:
            out.append((lbl, m[k], "warning"))
            break
    if m.get("Recorrência"):
        parts = m["Recorrência"].split(" em ")            # "170× em 30d (mesma entidade)"
        val = parts[0]                                    # "170×"
        janela = parts[1].split()[0] if len(parts) > 1 else ""  # "30d"
        # janela no RÓTULO (ex.: "Recorrência 30d") p/ não confundir com o total do gráfico (7 dias)
        out.append((f"Recorrência {janela}".strip(), val, "warning" if "×" in val else "good"))
    if len(out) < 4 and m.get("Ativo há"):
        out.append(("Ativo há", m["Ativo há"], "default"))
    return out[:4]


def _kpi_row(kpis: list[tuple[str, str, str]]) -> dict[str, Any]:
    """Faixa de KPIs (ColumnSet de 'cartões') — números grandes e visíveis no topo (fora do 'ver mais').
    Cartão centralizado, com borda/cantos; o número em Monospace + separador."""
    columns = [{
        "type": "Column", "width": "stretch", "items": [{
            "type": "Container", "style": "emphasis", "roundedCorners": True, "showBorder": True,
            "horizontalAlignment": "Center", "items": [
                {"type": "TextBlock", "text": label.upper(), "size": "Small", "isSubtle": True,
                 "spacing": "None", "wrap": True},
                {"type": "TextBlock", "text": value, "size": "Large", "weight": "Bolder",
                 "color": color, "spacing": "None", "wrap": True, "fontType": "Monospace", "separator": True},
            ]}]} for label, value, color in kpis]
    return {"type": "ColumnSet", "columns": columns, "spacing": "Medium"}


def _entity_label(e: Any) -> str:  # "nome (SERVICE-xxxx)" — nome legível + id completo do Dynatrace
    name = e.name or e.entity_id
    if e.entity_id and e.entity_id != name:
        return f"{name} ({e.entity_id})"
    return name


def _toggle(title: str, cid: str, count: int | None = None) -> dict[str, Any]:
    """Botão '<title> · N  ›  ver mais' com SEPARADOR (linha) acima — abre a seção `cid`."""
    label = f"{title}" + (f"  ·  {count}" if count else "") + "   ›   ver mais"
    return {"type": "ActionSet", "spacing": "Medium", "separator": True, "actions": [
        {"type": "Action.ToggleVisibility", "title": label, "targetElements": [cid]}]}


def _section_bullets(title: str, bullets: list[Any], cid: str) -> list[dict[str, Any]]:
    """Seção com bullets. Cada item pode ser str OU (texto, cor) p/ destacar (ex.: ⚠️ em 'warning')."""
    items: list[dict[str, Any]] = []
    for b in bullets:
        text, color = b if isinstance(b, tuple) else (b, None)
        blk: dict[str, Any] = {"type": "TextBlock", "wrap": True, "spacing": "Small", "text": f"• {text}"}
        if color:
            blk["color"] = color
        items.append(blk)
    return [_toggle(title, cid, len(bullets)),
            {"type": "Container", "id": cid, "isVisible": False, "spacing": "None",
             "roundedCorners": True, "showBorder": True, "items": items}]


def _section_facts(title: str, facts: list[tuple[str, str]], cid: str) -> list[dict[str, Any]]:
    """Seção em FactSet (título/valor alinhados) — bem mais legível que bullets p/ métricas."""
    return [_toggle(title, cid, len(facts)),
            {"type": "Container", "id": cid, "isVisible": False, "spacing": "None",
             "roundedCorners": True, "showBorder": True, "items": [
                {"type": "FactSet", "facts": [_fact(k, v) for k, v in facts]}]}]


def _section_steps(title: str, steps: list[tuple[str, str]], cid: str) -> list[dict[str, Any]]:
    """Seção em PASSOS: cada passo = cabeçalho (camada, em destaque) + corpo (detalhe) — p/ o drilldown."""
    items: list[dict[str, Any]] = []
    for camada, detalhe in steps:
        if camada:
            items.append({"type": "TextBlock", "text": camada, "weight": "Bolder", "color": "accent",
                          "spacing": "Medium", "wrap": True})
            items.append({"type": "TextBlock", "text": detalhe, "wrap": True, "spacing": "None", "isSubtle": True})
        else:
            items.append({"type": "TextBlock", "text": f"• {detalhe}", "wrap": True, "spacing": "Small"})
    return [_toggle(title, cid, len(steps)),
            {"type": "Container", "id": cid, "isVisible": False, "spacing": "None",
             "roundedCorners": True, "showBorder": True, "items": items}]


# --------------------------------------------------------------------------------------- #
# FAIXA DE CRITICIDADE -- o primeiro elemento do card, antes do titulo
#
# POR QUE NO TOPO: quem recebe o card no Teams decide em segundos se aquilo e com ele. A regua
# (`criticidade.py`) foi calibrada contra incidentes abertos no ServiceNow e este e o lugar onde
# o veredito dela vira acao.
#
# DOIS PESOS, nao um:
#   VERMELHO  CRITICO e ERRO -- "alguem deve agir". Na calibracao, quase todo incidente caiu em
#             ERRO e raros em CRITICO: marcar so CRITICO deixaria a maioria de fora.
#   AMARELO   ATENCAO -- "investigar em ate 4h". Sem este nivel a regua perderia incidentes de
#             lentidao, que nao tem taxa de erro alta.
#
# NADA quando a regua nao avaliou (criticidade=None, sem metrica de requisicao). Ausencia de
# faixa nao pode significar "e seguro" e "nao consegui olhar" ao mesmo tempo -- aqui a escolha
# foi deliberada: card limpo, sem mencao.
_CRIT_FAIXA = {
    "CRITICO": ("attention", "🚨", "ACIONAVEL — CRITICO"),
    "ERRO": ("attention", "🚨", "ACIONAVEL — ERRO"),
    "ATENCAO": ("warning", "⚠️", "ATENCAO — investigar em ate 4h"),
}


# O QUE CADA REGRA DA REGUA (`criticidade.nivel_base`) EXIGIU -- em uma frase, com o limiar.
# Mora aqui, e nao na regua, porque e texto de card; `test_teams` trava que toda regra que a
# regua pode devolver tem frase (regra nova sem frase quebra o teste, nao o card).
_REGRA_TEXTO = {
    0: "amostra < 20 requisições na janela",
    1: "taxa ≥ 50% com ≥ 4.000 req/h",
    2: "≥ 1.000 erros/h e taxa ≥ 3× o basal",
    3: "≥ 1.000 erros/h e taxa ≥ 1,5× o basal",
    4: "taxa ≥ 50% com ≥ 100 req, acima do basal",
    5: "≥ 100 erros/h e taxa ≥ 3× o basal",
    6: "≥ 100 erros/h e taxa ≥ 1,5× o basal",
    7: "≥ 10 erros/h e taxa ≥ 3× o basal",
    8: "taxa ≥ 3× o basal, sustentada por 1h",
    9: "nenhum limiar de erro atingido",
    10: "taxa ≥ 50%, mas é o normal deste serviço",
    # sem volumetria: a razão entre o valor e a referência que o próprio alerta declara
    11: "valor ≥ 20× a referência do próprio alerta",
    12: "valor ≥ 5× a referência do próprio alerta",
    13: "valor < 5× a referência do próprio alerta",
}
_REGRAS_POR_RAZAO = (11, 12, 13)
_MAX_AJUSTES_CHARS = 220      # a faixa e o topo do card: o motivo cabe, a auditoria inteira vai no log


def _porque(c: Any) -> str:
    """'Por quê: regra N (o limiar) · os ajustes' -- o que a faixa tinha so no log.

    Sem isto o time via "ACIONAVEL — ERRO" e os numeros, mas nao QUAL regra disparou nem o que
    subiu o nivel. Um ajuste para cima que dependia de dado ruim (jornada de teste) passava
    despercebido. Com o ajuste a vista, quem le julga em segundos se o card merece a pessoa."""
    regra = getattr(c, "regra", None)
    partes = []
    if regra in _REGRA_TEXTO:
        partes.append("regra %d (%s)" % (regra, _REGRA_TEXTO[regra]))
    ajustes = "; ".join(str(a) for a in (getattr(c, "ajustes", None) or []) if a)
    if ajustes:
        if len(ajustes) > _MAX_AJUSTES_CHARS:
            ajustes = ajustes[:_MAX_AJUSTES_CHARS - 1].rstrip() + "…"
        partes.append(ajustes)
    return ("Por quê: " + " · ".join(partes)) if partes else ""


def _faixa_criticidade(diagnosis: Diagnosis) -> list[dict[str, Any]]:
    """A faixa colorida do topo. Lista vazia = a regua nao avaliou, ou deu INFO."""
    c = getattr(diagnosis, "criticidade", None)
    if not c:
        return []
    faixa = _CRIT_FAIXA.get(str(c.nivel).upper())
    if not faixa:
        return []                                   # INFO nao marca: seria ruido em tudo
    cor, icone, titulo = faixa
    # O PORQUE junto do veredito: faixa sem numero vira carimbo, e carimbo o time aprende a
    # ignorar. Aqui vai o que a regua VIU -- e da para conferir se ela errou.
    if getattr(c, "regra", None) in _REGRAS_POR_RAZAO and c.basal:
        # sem volumetria: nao ha "erros em req" a mostrar -- o que a regua viu foi a razao
        partes = ["valor %.2f%% · referência do alerta %.2f%% (%.1f×)" % (c.taxa, c.basal, c.taxa / c.basal)]
    else:
        partes = ["%s erros em %s req (%.2f%%)" % (f"{c.erros:,}".replace(",", "."),
                                                   f"{c.reqs:,}".replace(",", "."), c.taxa)]
        if c.basal:
            partes.append("basal 7d %.3f%%" % c.basal)
    if c.latencia_desvio:
        partes.append("latencia %.1fx a mediana" % c.latencia_desvio)
    detalhe = "  ·  ".join(partes)
    textos = [
        {"type": "TextBlock", "text": titulo, "weight": "Bolder",
         "size": "Medium", "color": cor, "wrap": True},
        {"type": "TextBlock", "text": detalhe, "spacing": "None",
         "isSubtle": True, "wrap": True},
    ]
    if porque := _porque(c):
        textos.append({"type": "TextBlock", "text": porque, "spacing": "None",
                       "isSubtle": True, "wrap": True, "size": "Small"})
    return [{
        "type": "Container",
        "style": cor,
        "bleed": True,
        "items": [
            {"type": "ColumnSet", "columns": [
                {"type": "Column", "width": "auto",
                 "items": [{"type": "TextBlock", "text": icone, "size": "Large"}]},
                {"type": "Column", "width": "stretch", "items": textos},
            ]},
        ],
    }]


_VOTOS = (("👍 Causa certa", "certo"), ("👎 Causa errada", "errado"), ("🔕 Ruído", "ruido"))


def _botoes_de_voto(problem_id: str | None) -> list[dict[str, Any]]:
    """👍 / 👎 / 🔕 -- o voto de quem recebeu o card, gravado no grafo do tenant (/api/feedback).

    É o rótulo que a calibração da régua não tem (o ServiceNow dá poucos incidentes pontuáveis
    por trimestre). O link abre uma página de CONFIRMAÇÃO no grafo; só o POST de lá grava. Sem
    `graph_public_url` (o endereço que o NAVEGADOR alcança), não há botão."""
    import re as _re
    import urllib.parse as _up
    base = (getattr(get_config().settings, "graph_public_url", "") or "").strip().rstrip("/")
    if not base or not _re.match(r"^P-\d{4,16}$", problem_id or ""):
        return []
    return [{"type": "Action.OpenUrl", "title": titulo,
             "url": f"{base}/api/feedback?" + _up.urlencode({"problem": problem_id, "voto": voto})}
            for titulo, voto in _VOTOS]


def _onde_no_codigo(diagnosis: Diagnosis) -> dict[str, Any] | None:
    """🧭 Onde no código: `Classe.metodo` — Arquivo.java:260–283, o repo e COMO ele foi achado.

    O "como" fica à vista porque é o que separa "este é o código" de "pode ser este": o repo vem
    da imagem do deploy na namespace do alerta, ou do grafo ter um repo só com esse código."""
    itens = [c for c in getattr(diagnosis, "codigo", None) or [] if c.get("metodo")]
    if not itens:
        return None
    linhas: list[dict[str, Any]] = [{"type": "TextBlock", "text": "🧭 Onde no código", "weight": "Bolder"}]
    for c in itens:
        pos = ""
        if c.get("linha"):
            pos = f":{c['linha']}" + (f"–{c['linha_fim']}" if c.get("linha_fim") and c["linha_fim"] != c["linha"] else "")
        onde = f"{c.get('arquivo') or '?'}{pos}"
        if c.get("url"):                     # link só no arquivo:linha -- negrito dentro de link o Teams não pinta
            onde = f"[{onde}]({c['url']})"
        linhas.append({"type": "TextBlock", "text": f"**{c.get('classe') or '?'}.{c['metodo']}** — {onde}",
                       "wrap": True, "spacing": "Small"})
    linhas.append({"type": "TextBlock", "text": f"repo `{itens[0]['repo']}` · {itens[0].get('como') or ''}".rstrip(" ·"),
                   "isSubtle": True, "wrap": True, "spacing": "None", "size": "Small"})
    return {"type": "Container", "spacing": "Small", "items": linhas}


_MAX_METRICAS = 10   # o "ver mais" de métricas não tinha teto; o card tem de caber nos 28 KB do Teams


def build_card(problem: DynatraceProblem, diagnosis: Diagnosis) -> dict[str, Any]:
    """Constrói um Adaptive Card rico a partir do problem + diagnóstico."""
    sev = (problem.severity or "ALERTA").upper()
    color = _SEVERITY_COLOR.get(sev, "accent")
    icon = _SEVERITY_ICON.get(sev, "🔔")
    conf = diagnosis.confidence
    degraded = _is_degraded(diagnosis)
    conf_color = "attention" if degraded else (
        "good" if conf >= 0.75 else ("warning" if conf >= 0.5 else "attention"))
    when = problem.start_time.strftime("%d/%m/%Y %H:%M") if problem.start_time else "—"
    # subtítulo (sob o título): id · severidade · status · início — evita poluir o FactSet
    subtitle = "  ·  ".join(p for p in (problem.problem_id, sev, problem.status, when) if p and p != "—")

    # A faixa vem ANTES do cabecalho: e a primeira coisa que a pessoa ve.
    body: list[dict[str, Any]] = _faixa_criticidade(diagnosis) + [
        {  # cabeçalho: ícone + título + subtítulo (id · severidade)
            "type": "ColumnSet",
            "columns": [
                {"type": "Column", "width": "auto",
                 "items": [{"type": "TextBlock", "text": icon, "size": "ExtraLarge"}]},
                {"type": "Column", "width": "stretch", "items": [
                    {"type": "TextBlock", "text": problem.title, "weight": "Bolder",
                     "size": "Large", "wrap": True, "color": color},
                    {"type": "TextBlock", "text": subtitle,
                     "isSubtle": True, "spacing": "None", "wrap": True},
                ]},
            ],
        },
    ]

    # POSICIONAMENTO: KPIs + gráficos LOGO após o cabeçalho (destaque visual),
    # depois metadados, confiança/profundidade e só então a "Investigação inicial".
    kpis = _kpis(diagnosis)          # faixa de KPIs (números grandes, visíveis) — maior ganho visual
    if kpis:
        body.append(_kpi_row(kpis))
    # A barra "janela vs média 7d" SAIU: dois gráficos competindo pela mesma atenção, e o
    # comparativo dizia menos que o de recorrência -- o failure rate da janela já aparece nos
    # KPIs, em número, sem precisar de barra. Fica um gráfico só.
    body += _vbar_chart(diagnosis.recurrence_series)  # barras verticais de recorrência por dia (pico em vermelho)

    # AFETADO em uma linha. Antes: FactSet com TODA entidade como "nome (SERVICE-...)" e as management
    # zones -- id do Dynatrace não ajuda quem opera, e o nome já está na hipótese e no título.
    _nomes = [e.name or e.entity_id for e in problem.affected_entities if (e.name or e.entity_id)]
    if _nomes:
        _mais = f" e mais {len(_nomes) - 1}" if len(_nomes) > 1 else ""
        body.append({"type": "TextBlock", "text": f"Afetado: **{_nomes[0]}**{_mais}",
                     "isSubtle": True, "spacing": "Small", "wrap": True})
    body.append({  # CONFIANÇA NA CAUSA (auto-declarada pelo LLM) — quão certo do que afirmou
        "type": "TextBlock", "text": f"Confiança na causa: **{_confidence_text(diagnosis)}**",
        "color": conf_color, "spacing": "Small", "wrap": True,
    })
    # O QUE NÃO DEU PARA VER -- no lugar da "profundidade da evidência" (métrica interna: a maioria
    # saía "rica" e o card parecia raso igual). Só aparece quando um coletor falhou de verdade.
    if getattr(diagnosis, "lacunas", ""):
        body.append({"type": "TextBlock", "text": f"Sem dado de: {diagnosis.lacunas}",
                     "color": "warning", "spacing": "None", "wrap": True, "size": "Small"})
    _di = diagnosis.deploy_verdict or diagnosis.deploy_impact  # VEREDITO de deploy (é/não a causa) — visível
    if _di:
        _low = _di.lower()
        _dic = ("attention" if "regress" in _low
                else ("good" if ("improv" in _low or "não é deploy" in _low or "melhor" in _low) else "default"))
        body.append({"type": "TextBlock", "text": f"🚀 Deploy: **{_di}**",
                     "color": _dic, "spacing": "Small", "wrap": True})
    if diagnosis.business_impact:  # 📉 IMPACTO NO NEGÓCIO (bizevents) — o "e daí pro cliente" — visível
        _bic = "attention" if "queda" in diagnosis.business_impact.lower() else "warning"
        body.append({"type": "TextBlock", "text": f"📉 Impacto no negócio: **{diagnosis.business_impact}**",
                     "color": _bic, "spacing": "Small", "wrap": True})

    body.append({  # investigação inicial (topline) — SEMPRE visível (a resposta em 1 linha)
        "type": "Container", "style": "emphasis", "spacing": "Medium",
        "roundedCorners": True, "showBorder": True, "items": [
            {"type": "TextBlock", "text": "🔎 Investigação inicial", "weight": "Bolder"},
            {"type": "TextBlock", "text": diagnosis.hypothesis or problem.root_cause or "—", "wrap": True},
        ],
    })
    if codigo := _onde_no_codigo(diagnosis):     # 🧭 SEMPRE visível: é o "onde" da resposta acima
        body.append(codigo)
    if getattr(diagnosis, "passos", None):       # 🛠 o "faça agora": determinístico, com comando pronto
        body.append({"type": "Container", "spacing": "Small", "items": [
            {"type": "TextBlock", "text": "🛠 Faça agora", "weight": "Bolder"},
            *[{"type": "TextBlock", "text": f"{n}. {p}", "wrap": True, "spacing": "Small"}
              for n, p in enumerate(diagnosis.passos, 1)],
        ]})
    # 🧾 📣 👥 -- uma linha cada, visíveis: o que mudou, quem depende, quem mexeu. Do graph-mcp, em JSON.
    for icone, rotulo, texto in (("🧾", "O que mudou", getattr(diagnosis, "mudou", "")),
                                 ("📣", "Impacto", getattr(diagnosis, "impacto", "")),
                                 ("👥", "Quem mexeu por último", getattr(diagnosis, "quem", ""))):
        if texto:
            body.append({"type": "TextBlock", "text": f"{icone} **{rotulo}** — {texto}", "wrap": True,
                         "spacing": "Small"})

    # Seções COMPACTAS: cada uma com seu "ver mais" (Action.ToggleVisibility) + separador.
    if diagnosis.metrics:  # 📊 métricas em FactSet (título/valor alinhados)
        body += _section_facts("📊 Métricas", list(diagnosis.metrics.items())[:_MAX_METRICAS], "sec_metrics")
    if diagnosis.deploys:  # 🚀 deploys recentes correlacionados (⚠️ realçado em 'warning' se perto do alerta)
        body += _section_bullets("🚀 Deploys recentes",
                                 [(dp, "warning") if "⚠️" in dp else dp for dp in diagnosis.deploys[:8]],
                                 "sec_deploys")
    if diagnosis.failure_signatures:  # 🎯 correlação serviço·endpoint·código·exceção
        _ms = len({s.get("service") for s in diagnosis.failure_signatures}) > 1
        body += _section_bullets("🎯 Falhas por endpoint", [
            ((f"{s.get('service')} · " if (_ms and s.get("service")) else "")
             + f"{s.get('endpoint') or '—'} · HTTP {s.get('status')} · {s.get('count')}× · {s.get('exception') or '—'}")
            for s in diagnosis.failure_signatures[:8]], "sec_failures")
    if diagnosis.exceptions:  # ⚠️ exceções reais (span.events) — a 1ª (origem) realçada
        body += _section_bullets("⚠️ Exceções",
                                 [(e, "attention") if i == 0 else e for i, e in enumerate(diagnosis.exceptions[:8])],
                                 "sec_exceptions")
    if diagnosis.failure_payloads:  # 🧾 motivo da falha extraído do payload dos bizevents (mensagem de erro real)
        body += _section_bullets("🧾 Motivo (payload)",
                                 [(m, "attention") for m in diagnosis.failure_payloads[:6]], "sec_payloads")
    if diagnosis.downstream:  # 🔗 destinos downstream das falhas + exceção real do callee (causa a jusante)
        body += _section_bullets("🔗 Downstream", diagnosis.downstream[:8], "sec_downstream")
    if diagnosis.k8s_events:  # ☸️ eventos k8s de falha (crashloop/OOM/probe/scheduling)
        body += _section_bullets("☸️ Eventos Kubernetes",
                                 [(e, "attention") for e in diagnosis.k8s_events[:8]], "sec_k8s")
    if diagnosis.spans:  # 🧵 spans/traces que falharam
        body += _section_bullets("🧵 Spans analisados", diagnosis.spans[:8], "sec_spans")
    if diagnosis.drilldown:  # 🔬 drilldown da causa raiz — passos (camada + detalhe); id 'drilldown_details'
        body += _section_steps("🔬 Drilldown da causa raiz",
                               [(s.camada or "", s.detalhe) for s in diagnosis.drilldown[:8]], "drilldown_details")

    actions: list[dict[str, Any]] = []  # botões
    if problem.url:  # link para o problem no Dynatrace
        actions.append({"type": "Action.OpenUrl", "title": "🔗 Abrir no Dynatrace", "url": problem.url})
    _url_codigo = next((c.get("url") for c in getattr(diagnosis, "codigo", None) or [] if c.get("url")), None)
    if _url_codigo:  # a linha do código que falhou, no ADO (master)
        actions.append({"type": "Action.OpenUrl", "title": "📄 Abrir o código", "url": _url_codigo})
    actions += _botoes_de_voto(problem.problem_id)

    # `speak`: resumo p/ leitores de tela (acessibilidade) — descreve o card em 1 frase.
    speak = (f"Alerta {sev}: {problem.title}. {problem.problem_id}, status {problem.status or '—'}. "
             f"Confiança na causa {conf:.0%}. {diagnosis.hypothesis or problem.root_cause or ''}").strip()

    return {  # Adaptive Card
        "type": "AdaptiveCard",
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "version": "1.5",  # Teams/Power Automate renderiza até 1.5; 1.6 -> "card couldn't be displayed"
        "msteams": {"width": "Full"},
        "speak": speak,
        "body": body,
        "actions": actions,
    }


def _envelope(card: dict[str, Any]) -> dict[str, Any]:  # envelope esperado pelo Workflows
    return {
        "type": "message",
        "attachments": [
            {"contentType": "application/vnd.microsoft.card.adaptive", "content": card}
        ],
    }


def render_markdown(problem: DynatraceProblem, diagnosis: Diagnosis) -> str:
    """Versão legível (Markdown) do diagnóstico — usada pelo backend=file."""
    servers = ", ".join(_entity_label(e) for e in problem.affected_entities) or "-"
    lines = [
        f"# [{problem.severity or 'ALERTA'}] {problem.title}", "",
        f"- **Problem:** {problem.problem_id}",
        f"- **Status:** {problem.status or '-'}",
        f"- **Servidores/serviços afetados:** {servers}",
        f"- **Confiança na causa:** {_confidence_text(diagnosis)}",
    ]
    if diagnosis.evidence_depth:
        lines.append(f"- **Profundidade da evidência:** {diagnosis.evidence_depth}")
    if problem.management_zones:
        lines.insert(4, f"- **Management zones:** {', '.join(problem.management_zones)}")
    if diagnosis.metrics:  # métricas ACIMA da investigação inicial
        lines += ["", "## Métricas"] + [f"- **{k}:** {v}" for k, v in diagnosis.metrics.items()]
    lines += ["", "## Investigação inicial", diagnosis.hypothesis or problem.root_cause or "-"]
    if diagnosis.failure_signatures:
        lines += ["", "## Falhas por endpoint"] + [
            (f"- **{s.get('endpoint') or '—'}** — HTTP {s.get('status')} · "
             f"{s.get('count')}× · {s.get('exception') or '—'}")
            for s in diagnosis.failure_signatures[:8]]
    if diagnosis.exceptions:
        lines += ["", "## Exceções"] + [f"- {e}" for e in diagnosis.exceptions[:8]]
    if diagnosis.spans:
        lines += ["", "## Spans analisados"] + [f"- {s}" for s in diagnosis.spans[:8]]
    if diagnosis.deploys:
        lines += ["", "## Deploys recentes"] + [f"- {dp}" for dp in diagnosis.deploys[:8]]
    if diagnosis.drilldown:
        lines += ["", "## Drilldown da causa raiz"] + [
            (f"- **{s.camada}** — {s.detalhe}" if s.camada else f"- {s.detalhe}")
            for s in diagnosis.drilldown]
    return "\n".join(lines) + "\n"


def _write_outbox(outbox_dir: str, problem: DynatraceProblem, diagnosis: Diagnosis,
                  card: dict[str, Any]) -> str:
    """Grava o diagnóstico (Markdown legível + JSON do card pronto p/ Teams) na pasta de saída."""
    os.makedirs(outbox_dir, exist_ok=True)
    base = os.path.join(outbox_dir, problem.problem_id or "problem")
    with open(base + ".md", "w", encoding="utf-8") as f:
        f.write(render_markdown(problem, diagnosis))
    with open(base + ".json", "w", encoding="utf-8") as f:
        json.dump(_envelope(card), f, ensure_ascii=False, indent=2)
    return base + ".md"


def _render_html(problem: DynatraceProblem, diagnosis: Diagnosis) -> str:
    """Corpo HTML do e-mail (backend=email)."""
    servers = escape(", ".join(_entity_label(e) for e in problem.affected_entities) or "-")
    mz = escape(", ".join(problem.management_zones) or "-")
    drill = "".join(
        (f"<li><b>{escape(s.camada)}:</b> {escape(s.detalhe)}</li>" if s.camada
         else f"<li>{escape(s.detalhe)}</li>")
        for s in diagnosis.drilldown)
    drill_html = f"<h3>Drilldown da causa raiz</h3><ul>{drill}</ul>" if diagnosis.drilldown else ""
    mtr = "".join(f"<li><b>{escape(k)}:</b> {escape(v)}</li>" for k, v in diagnosis.metrics.items())
    metrics_html = f"<h3>Métricas</h3><ul>{mtr}</ul>" if diagnosis.metrics else ""
    fsig = "".join(
        f"<li><b>{escape(str(s.get('endpoint') or '—'))}</b> — HTTP {escape(str(s.get('status')))} · "
        f"{escape(str(s.get('count')))}× · {escape(str(s.get('exception') or '—'))}</li>"
        for s in diagnosis.failure_signatures[:8])
    failures_html = f"<h3>Falhas por endpoint</h3><ul>{fsig}</ul>" if diagnosis.failure_signatures else ""
    exc = "".join(f"<li>{escape(e)}</li>" for e in diagnosis.exceptions[:8])
    exceptions_html = f"<h3>Exceções</h3><ul>{exc}</ul>" if diagnosis.exceptions else ""
    spns = "".join(f"<li>{escape(s)}</li>" for s in diagnosis.spans[:8])
    spans_html = f"<h3>Spans analisados</h3><ul>{spns}</ul>" if diagnosis.spans else ""
    dpl = "".join(f"<li>{escape(dp)}</li>" for dp in diagnosis.deploys[:8])
    deploys_html = f"<h3>Deploys recentes</h3><ul>{dpl}</ul>" if diagnosis.deploys else ""
    return (
        f"<h2>[{escape(problem.severity or 'ALERTA')}] {escape(problem.title)}</h2>"
        f"<ul>"
        f"<li><b>Problem:</b> {escape(problem.problem_id)}</li>"
        f"<li><b>Status:</b> {escape(problem.status or '-')}</li>"
        f"<li><b>Management zones:</b> {mz}</li>"
        f"<li><b>Servidores/serviços afetados:</b> {servers}</li>"
        f"<li><b>Confiança na causa:</b> {escape(_confidence_text(diagnosis))}</li>"
        + (f"<li><b>Profundidade da evidência:</b> {escape(diagnosis.evidence_depth)}</li>"
           if diagnosis.evidence_depth else "")
        + f"</ul>"
        f"{metrics_html}"
        f"<h3>Investigação inicial</h3><p>{escape(diagnosis.hypothesis or problem.root_cause or '-')}</p>"
        f"{failures_html}"
        f"{exceptions_html}"
        f"{spans_html}"
        f"{deploys_html}"
        f"{drill_html}"
    )


def _send_email(cfg_email: EmailConfig, problem: DynatraceProblem, diagnosis: Diagnosis,
                card: dict[str, Any] | None = None) -> None:
    """Envia o diagnóstico por SMTP. Segredos (user/senha) vêm do .env.

    Anexa o Adaptive Card como `card.json` (o Power Automate lê o anexo e posta como cartão)."""
    import smtplib  # stdlib
    import ssl
    from email.message import EmailMessage

    if not cfg_email.host or not cfg_email.from_addr or not cfg_email.to:
        raise ToolError("E-mail: preencha host, from_addr e to em config/alerts.yaml (seção email).")

    msg = EmailMessage()
    msg["Subject"] = (f"{cfg_email.subject_prefix}{_subject_tag()} [{problem.severity or 'ALERTA'}] "
                      f"{problem.title} ({problem.problem_id})").strip()
    msg["From"] = cfg_email.from_addr
    msg["To"] = ", ".join(cfg_email.to)
    msg.set_content(render_markdown(problem, diagnosis))            # fallback texto
    msg.add_alternative(_render_html(problem, diagnosis), subtype="html")  # versão HTML
    if card is not None:                                            # anexo p/ o fluxo postar como card
        msg.add_attachment(json.dumps(card, ensure_ascii=False).encode("utf-8"),
                           maintype="application", subtype="json", filename="card.json")

    user, pwd = cfg_email.username(), cfg_email.password()
    try:
        ctx = ssl.create_default_context()
        if cfg_email.use_ssl:                       # SSL direto (porta 465)
            server = smtplib.SMTP_SSL(cfg_email.host, cfg_email.port, timeout=30, context=ctx)
        else:
            server = smtplib.SMTP(cfg_email.host, cfg_email.port, timeout=30)
        with server:
            if cfg_email.starttls and not cfg_email.use_ssl:
                server.starttls(context=ctx)        # STARTTLS (porta 587)
            if user:                                # relay sem auth -> username vazio
                server.login(user, pwd)
            server.send_message(msg)
    except Exception as exc:
        raise ToolError(f"Falha ao enviar e-mail via {cfg_email.host}:{cfg_email.port}: {exc}") from exc


# Marcadores que delimitam o card (base64) no CORPO do e-mail enviado pelo Dynatrace.
# O Power Automate extrai o trecho entre eles -> base64ToString -> Parse JSON -> posta no Teams.
# HTML-safe (hífen/letras): o corpo do e-mail é HTML e o Outlook codificaria '<' como '&lt;';
# hífen nunca aparece em base64 padrão, então não colide com o conteúdo.
# ⚠️ CONTRATO COM O POWER AUTOMATE — não mexer sem alterar o fluxo no mesmo momento.
#
# O marcador NÃO pode levar nome de cliente: o produto é multi-cliente, e o corpo do e-mail de
# um cliente trazer o nome de outro é vazamento.
#
# ⚠️ O COMPRIMENTO É PARTE DO CONTRATO. A expressão do fluxo recorta com um número FIXO:
#     add(indexOf(body,'RCA-JSON-START'),14)
# 14 = len("RCA-JSON-START"). Um marcador de outro tamanho desloca o recorte e produz base64
# inválido — sem nenhum erro que aponte a causa. Se este nome mudar, o 14 muda junto.
_DT_JSON_START = "RCA-JSON-START"   # 14 caracteres — ver acima antes de renomear
_DT_JSON_END = "RCA-JSON-END"


def _alvos_do_teams() -> list[dict]:
    """Canais de destino, para o Power Automate rotear a partir do próprio e-mail.

    POR QUE EXISTE: sem isto o único sinal de roteamento no e-mail é o `subject_tag`, e quem
    decide o canal é o fluxo. Isso obriga alguém a editar ou duplicar o fluxo a cada cliente
    novo — trabalho manual fora do deploy, justamente o que um produto self-service elimina.
    Com os alvos no corpo, UM fluxo atende todos.

    Vem de `TEAMS_TARGETS`: JSON com `{team, channel, name}` por canal, que o pipeline de deploy
    produz a partir do link do canal (já com o percent-encoding decodificado, que o Power
    Automate recusa).

    Devolve [] quando não há nada configurado. O fluxo trata isso com
    `coalesce(..., '<canal padrão>')`, porque `targets` vazio faz a ação falhar e entregar no
    canal de sempre é melhor que não entregar.
    """
    bruto = (get_config().settings.teams_targets_json or "").strip()
    if not bruto:
        return []
    try:
        alvos = json.loads(bruto)
    except ValueError as exc:
        # Roteamento é acessório: a entrega vale mais que acertar o canal.
        _log.warning("TEAMS_TARGETS não é JSON válido (%s) — enviando sem alvos.", exc)
        return []
    if isinstance(alvos, dict):          # tolera um alvo só, fora de lista
        alvos = [alvos]
    if not isinstance(alvos, list):
        _log.warning("TEAMS_TARGETS não é lista nem objeto — enviando sem alvos.")
        return []
    validos = [a for a in alvos
               if isinstance(a, dict) and a.get("team") and a.get("channel")]
    if len(validos) != len(alvos):
        _log.warning("TEAMS_TARGETS: %d de %d alvo(s) sem 'team'/'channel' — descartados.",
                     len(alvos) - len(validos), len(alvos))
    return validos


def _send_via_dynatrace_workflow(problem: DynatraceProblem, diagnosis: Diagnosis, card: dict) -> None:
    """Entrega SEM SMTP: dispara o workflow 'send-email' do Dynatrace com o envelope no corpo.
    O Dynatrace envia o e-mail; o Power Automate extrai o base64, lê o canal e posta no Teams.

    O corpo é UM bloco: `RCA-JSON-START<base64>RCA-JSON-END`, e o base64 decodifica para

        {"card": {...Adaptive Card...}, "targets": [{"team", "channel", "name"}, ...]}

    O card ficou ANINHADO sob a chave `card` (antes o blob decodificado *era* o card). Um fluxo
    que use o blob direto precisa passar a ler `json(...)?['card']`."""
    import base64  # import preguiçoso
    from . import dynatrace_api  # import preguiçoso (evita ciclo de import)

    wid = get_config().settings.dt_email_workflow_id
    if not wid:
        raise ToolError("DT_EMAIL_WORKFLOW_ID vazio no .env (id do workflow de e-mail do Dynatrace).")
    envelope = {"card": card, "targets": _alvos_do_teams()}
    b64 = base64.b64encode(
        json.dumps(envelope, ensure_ascii=False).encode("utf-8")).decode("ascii")
    body = f"{_DT_JSON_START}{b64}{_DT_JSON_END}"
    # subject_tag (ex. "[RCA]", "[Tenant X]") separa o gatilho do Power Automate por cliente.
    subject = f"{_subject_tag()} {problem.title} ({problem.problem_id})".strip()
    dynatrace_api.run_workflow(wid, {"subject": subject, "body": body})
    _log.info("Diagnóstico do problem %s entregue via workflow Dynatrace %s.", problem.problem_id, wid)


def silenciado_pelo_throttle(problem: DynatraceProblem, dry_run: bool | None = None) -> tuple[bool, int, int]:
    """O GATE 3 do `send`, isolado: o throttle diário calaria este problem? (calado, ja_hoje, limite).

    Existe para o webhook perguntar ANTES do diagnóstico (FinOps): o alerta que o
    throttle vai calar não precisa de coleta, LLM nem self-healing. A condição é UMA só, aqui,
    para o "antes" e o "na hora de entregar" não divergirem. Em dry-run nunca cala, como no `send`.
    """
    cfg = get_config()
    is_dry = cfg.settings.dry_run if dry_run is None else dry_run
    limit = cfg.alerts.dedupe.daily_limit
    if is_dry or not limit:
        return False, 0, limit
    already = dedupe.count_today(problem)
    return already >= limit, already, limit


def send(
    target_name: str,                 # nome lógico do canal (teams_targets[].name)
    problem: DynatraceProblem,        # o problem
    diagnosis: Diagnosis,             # o diagnóstico
    *,
    dry_run: bool | None = None,      # None = usa o DRY_RUN do .env
) -> AlertResult:
    """Entrega o diagnóstico. backend=webhook posta no Teams; backend=file grava local.
    Com dry-run, apenas MOSTRA o que faria (não envia/grava)."""
    cfg = get_config()                # config
    target = cfg.alerts.get_teams_target(target_name)  # resolve o destino
    is_dry = cfg.settings.dry_run if dry_run is None else dry_run  # decide dry-run
    backend = cfg.alerts.teams.backend                 # webhook | file | email | dynatrace_workflow

    # GATE 1 — não entregar status CLOSED/RESOLVED. Rede de segurança p/ latência: o problem pode
    # ter fechado entre o disparo e o processamento (o get_problem re-busca o status atual).
    skip = {s.upper() for s in cfg.alerts.filters.skip_statuses}
    if (problem.status or "").upper() in skip:
        _log.info("Entrega IGNORADA: problem %s com status '%s' (skip_statuses=%s).",
                  problem.problem_id, problem.status, cfg.alerts.filters.skip_statuses)
        return AlertResult(problem_id=problem.problem_id, diagnosis=diagnosis,
                           teams_target=target.name, sent=False, dry_run=is_dry)

    # GATE 2 — ACIONABILIDADE PELA RÉGUA. Só entrega o que a régua (`criticidade.py`)
    # considera ACIONÁVEL, e quem define isso é ela: `Criticidade.acionavel` == CRITICO ou ERRO.
    #
    # POR QUE NÃO "SÓ CRITICO", que é a leitura óbvia de "acionamento urgente": num tenant
    # típico, CRITICO praticamente não acontece. Filtrar em CRITICO não reduz ruído, DESLIGA o
    # Teams. E na calibração contra o ServiceNow quase todo incidente caiu em ERRO, raros em
    # CRITICO. CRITICO+ERRO dão poucos cards por dia contra dezenas de problems que o Dynatrace
    # abre no mesmo tenant.
    #
    # FALHA ABERTA quando a régua NÃO AVALIOU (`criticidade=None`, faltou métrica de
    # requisição): ENTREGA. Na calibração houve incidente exatamente ali — tinha correlação e o
    # serviço não tinha métrica. Calar por falta de dado NOSSO é o oposto do que este gate existe
    # para fazer.
    #
    # ANTES do `build_card` de propósito: card que não vai ser entregue não precisa ser montado,
    # e em dry-run o log tem de mostrar o silenciamento, não o card.
    #
    # E a ATENCAO de LATENCIA tambem passa (`Criticidade.entregavel`), sem a faixa vermelha: e a
    # amarela "investigar em ate 4h". Sem ela, incidentes de lentidao, que caem em ATENCAO pelo
    # eixo de latencia, ficavam sem card nenhum. Custa poucos cards por dia; a ATENCAO do eixo de
    # erro continua fora.
    crit = getattr(diagnosis, "criticidade", None)
    if cfg.alerts.filters.somente_acionavel and crit is not None and not crit.entregavel:
        _log.info("Entrega IGNORADA: problem %s nivel %s (regra %s) nao e entregavel pela regua.",
                  problem.problem_id, crit.nivel, crit.regra)
        # EVENTO, e nao so log: "quantos alertas silenciamos, e em que nivel" e pergunta de
        # agregacao, e texto de log nao soma. Este e o unico gate que impede um alerta de chegar
        # a um humano -- "nao chegou" tem de ser distinguivel de "o agente quebrou".
        otel.evento("alerta.silenciado_pela_regua", problem_id=problem.problem_id,
                    nivel=crit.nivel, regra=crit.regra, taxa=crit.taxa,
                    severidade=problem.severity or "", destino=target.name)
        return AlertResult(problem_id=problem.problem_id, diagnosis=diagnosis,
                           teams_target=target.name, sent=False, dry_run=is_dry)

    card = build_card(problem, diagnosis)              # monta o card

    if is_dry:                        # DRY-RUN: não envia/grava e NÃO conta no throttle
        _log.info("[DRY-RUN] backend=%s destino='%s' problem %s:\n%s",
                  backend, target.name, problem.problem_id, card)
        return AlertResult(problem_id=problem.problem_id, diagnosis=diagnosis,
                           teams_target=target.name, sent=False, dry_run=True)

    # GATE 3 — throttle diário: no máx. daily_limit alertas por (serviço + tipo de erro) por dia.
    calado, already, limit = silenciado_pelo_throttle(problem, dry_run=False)
    if calado:
        _log.info("Entrega SILENCIADA: problem %s (%s) já entregue %d× hoje (limite %d).",
                  problem.problem_id, problem.severity, already, limit)
        return AlertResult(problem_id=problem.problem_id, diagnosis=diagnosis,
                           teams_target=target.name, sent=False, dry_run=False)

    if backend == "file":             # grava local (sem depender do Teams)
        path = _write_outbox(cfg.alerts.teams.outbox_dir, problem, diagnosis, card)
        _log.info("Diagnóstico do problem %s gravado em %s", problem.problem_id, path)
    elif backend == "email":          # envia por e-mail (SMTP) com o card.json anexado
        _send_email(cfg.alerts.email, problem, diagnosis, card)
        _log.info("Diagnóstico do problem %s enviado por e-mail para %s",
                  problem.problem_id, ", ".join(cfg.alerts.email.to))
    elif backend == "dynatrace_workflow":  # o DYNATRACE envia o e-mail (sem SMTP): dispara o WF send-email
        _send_via_dynatrace_workflow(problem, diagnosis, card)
    else:                             # backend == webhook (posta no Teams)
        payload = _envelope(card)
        url = target.webhook()        # resolve a URL do webhook (segredo do .env)
        if not url:
            raise ToolError(f"Teams target '{target.name}': variável '{target.webhook_env}' vazia no .env.")
        try:
            import httpx               # import preguiçoso
            resp = httpx.post(url, json=payload, timeout=30.0)
            if resp.status_code >= 300:
                raise ToolError(f"Teams respondeu {resp.status_code}: {resp.text[:200]}")
        except ToolError:
            raise
        except Exception as exc:
            raise ToolError(f"Falha ao enviar ao Teams '{target.name}': {exc}") from exc
        _log.info("Diagnóstico do problem %s enviado ao Teams '%s'.", problem.problem_id, target.name)

    dedupe.record(problem)            # conta só entregas REAIS (dry-run/CLOSED/silenciado não contam)
    return AlertResult(problem_id=problem.problem_id, diagnosis=diagnosis,
                       teams_target=target.name, sent=True, dry_run=False)
