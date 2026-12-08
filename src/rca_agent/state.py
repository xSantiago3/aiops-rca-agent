"""Contrato de estado do grafo LangGraph (spec: AGENT-orchestrator).

Usamos TypedDict (padrão LangGraph). Cada campo é preenchido por uma etapa (skill) e
lido pelas seguintes. Os valores seguem os schemas em models.py.

ONDE MEXER: adicione um campo aqui quando uma nova etapa precisar guardar/ler algo novo.
"""

from __future__ import annotations  # anotações de tipo adiantadas

from typing import Any, TypedDict  # Any = qualquer valor; TypedDict = dict com campos tipados


class GraphState(TypedDict, total=False):  # total=False => todos os campos são opcionais
    incident_context: dict[str, Any]        # INC do ServiceNow (models.IncidentContext)
    entities: dict[str, Any]                # entidades extraídas (models.Entities)
    retrieved_schema: list[dict[str, Any]]  # tabelas relevantes (models.RetrievedTable)
    generated_sql: str                      # SQL gerado e validado
    query_results: dict[str, Any]           # resultado do SQL (models.QueryResult)
    dynatrace_findings: list[dict[str, Any]]  # achados do Dynatrace
    similar_incidents: list[dict[str, Any]]   # INCs históricos parecidos
    diagnosis: dict[str, Any]               # diagnóstico final (models.Diagnosis)
    confidence: float                       # confiança do diagnóstico (0..1)
    status: str                             # ok | low_confidence | error
    audit: list[dict[str, Any]]             # trilha de auditoria (o que cada etapa fez)
