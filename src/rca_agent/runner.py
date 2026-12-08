"""Runner de ponta-a-ponta (spec: RUNNER-run-agent).

Junta as peças: roda o grafo (pipeline de enriquecimento), formata o work note e faz o
write-back respeitando o DRY-RUN e o kill-switch. É o que a API/CLI chamam.

ONDE MEXER: a decisão de escrita fica em writeback.dispatch (dry-run/kill-switch).
"""

from __future__ import annotations  # anotações de tipo adiantadas

from typing import Any  # tipo genérico

from . import writeback  # camada de escrita (dry-run/kill-switch)
from .config import get_config  # segredos (flags de dry-run/kill-switch)
from .models import Diagnosis, EnrichmentResult  # schemas de saída
from .observability import get_logger  # logger

_log = get_logger(__name__)  # logger deste módulo


def run_agent(incident_context: dict[str, Any]) -> EnrichmentResult:  # executa tudo para 1 INC
    """Roda o grafo para um incidente e faz o write-back (ou preview, se DRY-RUN)."""
    from .agents.orchestrator import build_graph  # import preguiçoso (evita exigir langgraph em testes)

    number = str(incident_context.get("number", ""))  # número do registro (INC/CHG/PRB...)
    _log.info("Iniciando enriquecimento de %s", number)  # log

    app = build_graph()                                # compila o grafo
    final = app.invoke({"incident_context": incident_context})  # roda o pipeline completo

    # Extrai o diagnóstico do estado final (com fallback seguro se algo falhou).
    diag_dict = final.get("diagnosis") or {"hypothesis": "(sem diagnóstico)", "confidence": 0.0}  # fallback
    diagnosis = Diagnosis(**diag_dict)                 # valida no schema
    executed_sql = final.get("generated_sql")          # SQL executado (se houve)

    # Monta o conteúdo do work note e o plano de escrita (onde/o quê).
    content = writeback.format_work_note(diagnosis, executed_sql)  # texto do work note
    plan = writeback.build_plan(number, content)                  # resolve tabela/campo (INC/CHG/PRB)

    # Executa o write-back respeitando DRY-RUN e kill-switch (config vem do .env).
    s = get_config().settings                          # flags
    plan = writeback.dispatch(plan, dry_run=s.dry_run, enabled=s.write_back_enabled)  # grava OU só mostra

    return EnrichmentResult(                            # devolve o resultado completo
        incident_number=number,                        # número do registro
        diagnosis=diagnosis,                           # diagnóstico
        executed_sql=executed_sql,                     # SQL executado
        write_plan=plan,                               # o que/onde foi (ou seria) escrito
        wrote_back=plan.executed,                      # gravou de fato?
    )
