"""Webhook do ServiceNow (spec: API-webhook).

Recebe o INC, dispara o pipeline (runner) e devolve o resultado. O write-back respeita o
DRY-RUN: se ligado, a resposta traz o preview (o que/onde escreveria) sem gravar.

ONDE MEXER: formato do payload recebido e o que a API devolve.
"""

from __future__ import annotations  # anotações de tipo adiantadas

from fastapi import APIRouter  # agrupador de rotas
from pydantic import BaseModel  # valida o corpo (payload) recebido

from ..runner import run_agent  # pipeline de ponta-a-ponta

router = APIRouter(prefix="/webhook", tags=["servicenow"])  # rotas sob /webhook


class IncidentEvent(BaseModel):  # formato do payload que o ServiceNow envia
    number: str                  # número do registro (INC/CHG/PRB...) — obrigatório
    short_description: str = ""   # título
    description: str = ""         # descrição
    category: str = ""           # categoria
    ci: str = ""                 # serviço/CI afetado


@router.post("/servicenow")  # POST /webhook/servicenow — chamado pelo ServiceNow
def on_incident(event: IncidentEvent) -> dict:  # trata o evento de novo registro
    """Dispara o enriquecimento. Com DRY-RUN ligado, retorna o preview do write-back."""
    result = run_agent(event.model_dump())  # roda o pipeline completo
    return result.model_dump()              # devolve diagnóstico + write_plan (preview ou executado)
