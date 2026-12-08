"""App FastAPI (spec: API-main).

Ponto de entrada do servidor web. Expõe /health e inclui as rotas do webhook.

ONDE MEXER: registre novas rotas/routers aqui.
"""

from __future__ import annotations  # anotações de tipo adiantadas

from fastapi import FastAPI  # framework web

from ..observability import setup_observability  # configura logs/traces no startup
from .dynatrace_webhook import router as dynatrace_router  # rotas do webhook do Dynatrace (Fase 1)
from .webhook import router as webhook_router  # rotas do webhook do ServiceNow

app = FastAPI(title="RCA Incident Agent", version="0.1.0")  # cria a aplicação
app.include_router(webhook_router)  # anexa as rotas do webhook do ServiceNow
app.include_router(dynatrace_router)  # anexa as rotas do webhook do Dynatrace


@app.on_event("startup")  # executa quando o servidor sobe
def _startup() -> None:
    setup_observability()  # liga logging e (se configurado) traces


@app.get("/health")  # rota de verificação de saúde (usada por monitoramento)
def health() -> dict:
    return {"status": "ok"}  # resposta simples indicando que está no ar
