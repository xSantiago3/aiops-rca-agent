"""Execução de SQL read-only (spec: TOOL-sql-executor).

Aplica os guardrails de safety.py ANTES de executar, conecta via datasource do config
(read-only) e devolve QueryResult. Driver via SQLAlchemy (import preguiçoso).

ONDE MEXER: limites/schemas/timeout vêm de config/datasources.yaml; a conexão é montada aqui.
"""

from __future__ import annotations  # anotações de tipo adiantadas

from functools import lru_cache  # cacheia o engine por datasource
from typing import Any  # tipo genérico

from ..config import Datasource, get_config  # datasource + acesso à config
from ..models import QueryResult  # formato de saída
from ..safety import validate_read_only_sql  # guardrail de SQL (obrigatório)
from .base import ToolError  # erro padrão de tool


@lru_cache(maxsize=8)  # reaproveita o engine (pool de conexões) por datasource
def _engine(datasource_name: str):
    from sqlalchemy import create_engine  # import preguiçoso do SQLAlchemy

    ds: Datasource = get_config().get_datasource(datasource_name)  # config do datasource
    if not ds.read_only:                     # segurança: recusa datasource não read-only
        raise ToolError(f"Datasource '{ds.name}' não está marcado como read_only.")
    # Cria o engine a partir da DSN (segredo em .env). pool_pre_ping evita conexões mortas.
    return create_engine(ds.resolve_dsn(), pool_pre_ping=True)


def run_query(sql: str, *, datasource_name: str = "app_core") -> QueryResult:  # executa um SELECT
    """Valida (read-only), executa na réplica e retorna as linhas (truncadas por row_limit)."""
    from sqlalchemy import text  # import preguiçoso (constrói o statement)

    ds: Datasource = get_config().get_datasource(datasource_name)  # config do datasource
    safe_sql = validate_read_only_sql(       # passa pelo guardrail (SELECT-only, whitelist, LIMIT)
        sql, allowed_schemas=ds.allowed_schemas, row_limit=ds.row_limit
    )

    try:                                     # tenta conectar e executar
        engine = _engine(datasource_name)    # obtém o engine (cacheado)
        with engine.connect() as conn:       # abre conexão (fecha ao sair do bloco)
            result = conn.execute(text(safe_sql))  # executa o SQL validado
            columns = list(result.keys())    # nomes das colunas
            rows = [dict(row._mapping) for row in result]  # linhas como dicionários
    except ToolError:                        # erros nossos passam adiante
        raise
    except Exception as exc:                 # qualquer erro do banco/driver...
        raise ToolError(f"Falha ao executar SQL no datasource '{datasource_name}': {exc}") from exc

    truncated = len(rows) >= ds.row_limit     # se bateu o limite, pode ter cortado resultados
    return QueryResult(columns=columns, rows=_jsonable(rows), truncated=truncated)  # devolve o resultado


def _jsonable(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:  # torna valores serializáveis
    out: list[dict[str, Any]] = []           # acumula linhas convertidas
    for row in rows:                          # para cada linha...
        out.append({k: (v if _is_simple(v) else str(v)) for k, v in row.items()})  # converte tipos complexos
    return out                                # devolve linhas "jsonáveis"


def _is_simple(v: Any) -> bool:  # diz se o valor já é serializável direto em JSON
    return v is None or isinstance(v, (str, int, float, bool))  # tipos simples
