"""Sub-agente text-to-SQL (spec: AGENT-sql-subagent).

Laço automático: gerar SQL -> validar (safety) + executar -> se falhar, REPARAR com o erro
como feedback -> repetir até MAX_REPAIR_ATTEMPTS. Sem gate humano (HITL automático); a
validação read-only é a proteção. `generate_fn` é injetável para permitir testes sem LLM.

ONDE MEXER: número de tentativas (MAX_REPAIR_ATTEMPTS) e a montagem do prompt/consulta.
"""

from __future__ import annotations  # anotações de tipo adiantadas

import json  # para serializar as entidades e o catálogo no prompt
from typing import Any, Callable, Optional  # tipos (Callable = função injetável)

from ..config import get_config  # acesso ao catálogo (colunas das tabelas)
from ..models import QueryResult  # formato do resultado
from ..prompts import get_prompt  # prompt de text-to-SQL
from ..safety import SqlGuardrailError  # erro de guardrail (dispara reparo)
from ..tools import sql_executor  # execução read-only
from ..tools.base import ToolError  # erro de execução (também dispara reparo)

MAX_REPAIR_ATTEMPTS = 3  # tentativas de reparo antes de desistir


def _extract_sql(content: str) -> str:  # limpa a resposta do LLM (remove cercas ```sql)
    content = content.strip()             # tira espaços
    if content.startswith("```"):         # se veio em bloco de código...
        content = content.strip("`")      # remove as crases
        if content.lower().startswith("sql"):  # se sobrou o rótulo "sql"...
            content = content[3:]         # ...remove
    return content.strip()                # devolve o SQL limpo


def _catalog_snippet(retrieved_schema: list[dict[str, Any]]) -> str:  # monta o catálogo p/ o prompt
    cfg = get_config()                    # config (catálogo completo)
    wanted = {(t.get("schema"), t.get("name")) for t in retrieved_schema}  # tabelas selecionadas
    lines: list[str] = []                 # acumula linhas do snippet
    for tbl in cfg.catalog.tables:        # percorre o catálogo
        if (tbl.schema_, tbl.name) not in wanted:  # só as tabelas selecionadas pelo RAG
            continue                      # pula as demais
        cols = ", ".join(f"{c.name} {c.type}" for c in tbl.columns)  # lista de colunas
        lines.append(f"- {tbl.schema_}.{tbl.name} ({cols}) -- {tbl.description}")  # 1 linha por tabela
    return "\n".join(lines) if lines else "(nenhuma tabela selecionada)"  # texto final


def _default_generate(  # gerador padrão de SQL: usa o LLM + prompt text_to_sql
    catalog_snippet: str, entities_json: str, feedback: Optional[str]
) -> str:
    from ..llm import invoke_chat         # ponto único de chamada (mede o custo)

    messages = get_prompt("text_to_sql").render(  # monta as mensagens do prompt
        catalog_snippet=catalog_snippet, entities_json=entities_json
    )
    lc = [(m["role"], m["content"]) for m in messages]  # formato do LangChain
    if feedback:                          # se é uma tentativa de reparo...
        lc.append(("user", f"O SQL anterior falhou: {feedback}. Corrija e responda só o SQL."))  # feedback
    resp = invoke_chat(lc, purpose="text_to_sql", so_primario=True)  # chama o LLM
    return _extract_sql(resp.content)     # devolve o SQL limpo


def run_sql_agent(  # executa o laço completo e devolve (sql, resultado)
    retrieved_schema: list[dict[str, Any]],  # tabelas selecionadas (da skill table_selection)
    entities: dict[str, Any],                # entidades extraídas do INC
    *,
    generate_fn: Callable[[str, str, Optional[str]], str] | None = None,  # gerador (injetável p/ teste)
    datasource_name: str = "app_core",   # datasource alvo
) -> tuple[str, QueryResult]:
    """Gera SQL, valida+executa e repara em caso de erro. Lança ToolError se esgotar tentativas."""
    gen = generate_fn or _default_generate   # usa o gerador injetado ou o padrão (LLM)
    snippet = _catalog_snippet(retrieved_schema)  # catálogo restrito às tabelas selecionadas
    entities_json = json.dumps(entities, ensure_ascii=False, default=str)  # entidades em JSON
    feedback: Optional[str] = None           # feedback de erro (None na 1ª tentativa)
    last_error = ""                          # guarda o último erro para a mensagem final

    for _ in range(MAX_REPAIR_ATTEMPTS):     # tenta até MAX_REPAIR_ATTEMPTS vezes
        sql = gen(snippet, entities_json, feedback)  # gera (ou repara) o SQL
        try:                                 # tenta validar + executar
            result = sql_executor.run_query(sql, datasource_name=datasource_name)  # valida e roda
            return sql, result               # sucesso: devolve o SQL e o resultado
        except (SqlGuardrailError, ToolError) as exc:  # SQL barrado ou erro de execução...
            last_error = str(exc)            # guarda o erro
            feedback = last_error            # ...vira feedback para a próxima tentativa

    raise ToolError(f"text-to-SQL falhou após {MAX_REPAIR_ATTEMPTS} tentativas: {last_error}")  # desiste
