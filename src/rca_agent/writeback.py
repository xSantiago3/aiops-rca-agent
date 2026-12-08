"""Camada de write-back no ServiceNow com DRY-RUN (spec: WRITEBACK-dispatch).

Decide O QUE escrever (formata o work note a partir do diagnóstico) e ONDE (resolve
INC/CHG/PRB → tabela ServiceNow). A flag DRY_RUN controla se GRAVA ou só MOSTRA:

- DRY_RUN=true  -> não grava; imprime e retorna o WritePlan (visibilidade total).
- DRY_RUN=false -> grava direto no registro correto (INC/CHG/PRB...).

Além do dry-run, respeita o KILL-SWITCH (WRITE_BACK_ENABLED).

ONDE MEXER: mapeamento de prefixo→tabela (RECORD_TABLES) e o formato do work note.
"""

from __future__ import annotations  # anotações de tipo adiantadas

from .models import Diagnosis, WritePlan  # schemas usados aqui
from .observability import get_logger  # logger para imprimir o preview

_log = get_logger(__name__)  # logger deste módulo

# Prefixo do número do registro -> (tipo lógico, tabela ServiceNow).
# ONDE MEXER: adicione outros tipos (ex.: RITM -> sc_req_item) conforme a necessidade.
RECORD_TABLES: dict[str, tuple[str, str]] = {
    "INC": ("INC", "incident"),          # incidente
    "CHG": ("CHG", "change_request"),    # mudança
    "PRB": ("PRB", "problem"),           # problema
    "RITM": ("RITM", "sc_req_item"),     # item de requisição
}

DEFAULT_FIELD = "work_notes"  # campo padrão onde o enriquecimento é escrito


def resolve_record(number: str) -> tuple[str, str]:  # descobre tipo/tabela pelo número
    """A partir do número (ex.: 'INC0012345') retorna (record_type, tabela ServiceNow)."""
    num = (number or "").strip().upper()  # normaliza
    for prefix, (rtype, table) in RECORD_TABLES.items():  # procura o prefixo
        if num.startswith(prefix):        # se o número começa com o prefixo...
            return rtype, table           # ...retorna tipo e tabela
    # Prefixo desconhecido: assume incidente (INC) por segurança, mas registra aviso.
    _log.warning("Prefixo de registro desconhecido em '%s'; assumindo incident.", number)
    return "INC", "incident"              # fallback conservador


def format_work_note(diagnosis: Diagnosis, executed_sql: str | None = None) -> str:
    """Formata o diagnóstico em um work note legível para o time técnico."""
    lines: list[str] = []                 # acumula as linhas do texto
    lines.append("=== Enriquecimento automático (Agente de IA) ===")  # cabeçalho
    lines.append(f"Diagnóstico: {diagnosis.hypothesis}")              # hipótese principal
    lines.append(f"Confiança: {diagnosis.confidence:.0%}")           # confiança em %
    if diagnosis.evidence:                # se há evidências...
        lines.append("")                  # linha em branco
        lines.append("Evidências:")       # seção de evidências
        for ev in diagnosis.evidence:     # lista cada evidência com a fonte
            lines.append(f"  - [{ev.source}] {ev.summary} (ref: {ev.ref})")
    if diagnosis.recommended_actions:     # se há ações recomendadas...
        lines.append("")                  # linha em branco
        lines.append("Ações recomendadas:")  # seção de ações
        for i, action in enumerate(diagnosis.recommended_actions, 1):  # numera as ações
            lines.append(f"  {i}. {action}")
    if executed_sql:                      # se houve consulta ao banco...
        lines.append("")                  # linha em branco
        lines.append(f"Consulta executada (read-only): {executed_sql}")  # rastreabilidade
    return "\n".join(lines)               # junta tudo em um único texto


def build_plan(
    number: str,                          # número do registro (INC/CHG/PRB...)
    content: str,                         # conteúdo a escrever
    field: str = DEFAULT_FIELD,           # campo alvo (padrão: work_notes)
) -> WritePlan:
    """Monta o WritePlan (o que/onde), ainda sem gravar."""
    record_type, table = resolve_record(number)  # descobre tipo e tabela
    return WritePlan(                     # cria o plano de escrita
        record_type=record_type,          # tipo (INC/CHG/PRB)
        number=number,                    # número do registro
        table=table,                      # tabela ServiceNow
        field=field,                      # campo alvo
        content=content,                  # conteúdo
    )


def dispatch(plan: WritePlan, *, dry_run: bool, enabled: bool) -> WritePlan:
    """Executa o WritePlan respeitando kill-switch e DRY-RUN.

    - kill-switch off  -> não grava, marca o motivo.
    - dry_run on       -> não grava, IMPRIME o preview (o que/onde) e retorna.
    - caso contrário   -> grava no ServiceNow via tools.servicenow.add_work_note.
    """
    if not enabled:                       # KILL-SWITCH desligado?
        plan.executed = False             # não gravou
        plan.skipped_reason = "write_back desabilitado (kill-switch)"  # motivo
        _log.info("Write-back pulado (kill-switch) em %s.", plan.number)  # log
        return plan                       # devolve o plano sem gravar

    if dry_run:                           # DRY-RUN ligado?
        plan.dry_run = True               # marca como simulação
        plan.executed = False             # não gravou de verdade
        # Imprime EXATAMENTE o que e onde escreveria, para visibilidade total:
        _log.info(
            "[DRY-RUN] Escreveria em %s (tabela '%s', campo '%s'):\n%s",
            plan.number, plan.table, plan.field, plan.content,
        )
        return plan                       # devolve o preview

    # Execução real: grava no ServiceNow.
    from .tools import servicenow          # import preguiçoso (evita dependência em dry-run/testes)

    servicenow.add_work_note(plan.number, plan.content, field=plan.field, table=plan.table)  # grava
    plan.executed = True                  # marca como gravado
    _log.info("Write-back gravado em %s (%s.%s).", plan.number, plan.table, plan.field)  # log
    return plan                           # devolve o plano executado
