"""Guardrails de segurança/qualidade (spec: SAFETY-guardrails).

São proteções automáticas (NÃO gates humanos — HITL é automático):
- validação de SQL read-only (SELECT/WITH, sem comandos destrutivos, schema whitelist, LIMIT);
- mascaramento de PII antes de enviar texto ao LLM;
- porta de escrita (kill-switch + threshold de confiança).

Implementação pura-Python (sem dependências) para ser testável de imediato.
NOTA: o LIMIT é aplicado por heurística; endurecer com parser por dialeto (sqlglot) é follow-up.

ONDE MEXER: mude AQUI as regras de SQL proibido, o LIMIT e quais PII são mascaradas.
"""

from __future__ import annotations  # anotações de tipo adiantadas

import re  # expressões regulares (usadas para inspecionar o SQL e achar PII)

_FORBIDDEN = {  # palavras que NÃO podem aparecer numa consulta read-only
    "INSERT", "UPDATE", "DELETE", "DROP", "ALTER", "TRUNCATE", "MERGE",  # DML/DDL destrutivos
    "CREATE", "GRANT", "REVOKE", "EXEC", "EXECUTE", "CALL", "INTO", "REPLACE",  # e afins
}  # para adicionar/remover proibições, edite este conjunto


class SqlGuardrailError(Exception):  # erro lançado quando o SQL viola as regras
    """SQL rejeitado por violar as regras read-only."""


def _strip_comments(sql: str) -> str:  # remove comentários do SQL para não enganar a validação
    sql = re.sub(r"--[^\n]*", " ", sql)          # remove comentários de linha (-- ...)
    sql = re.sub(r"/\*.*?\*/", " ", sql, flags=re.S)  # remove comentários de bloco (/* ... */)
    return sql                                    # devolve o SQL sem comentários


def validate_read_only_sql(       # valida e normaliza um SQL somente-leitura
    sql: str,                     # o SQL gerado pelo LLM
    *,                            # os próximos são keyword-only (passados por nome)
    allowed_schemas: list[str] | None = None,  # schemas permitidos (whitelist)
    row_limit: int = 1000,        # limite de linhas a garantir
) -> str:
    """Valida e normaliza um SQL read-only. Lança SqlGuardrailError se violar as regras.

    Retorna o SQL (com LIMIT garantido) pronto para execução.
    """
    if not sql or not sql.strip():            # se veio vazio/só espaços...
        raise SqlGuardrailError("SQL vazio.")  # ...rejeita

    stmt = sql.strip().rstrip(";").strip()    # tira espaços e o ';' final
    if ";" in stmt:                            # se ainda houver ';' no meio => vários comandos
        raise SqlGuardrailError("Múltiplos statements não são permitidos.")  # rejeita

    clean = _strip_comments(stmt)              # versão sem comentários para inspecionar
    upper = clean.upper()                      # em maiúsculas para comparar palavras-chave

    if not re.match(r"^\s*(SELECT|WITH)\b", upper):  # tem que começar com SELECT ou WITH
        raise SqlGuardrailError("Somente consultas SELECT/WITH são permitidas.")  # senão, rejeita

    tokens = set(re.findall(r"[A-Z_]+", upper))  # extrai as palavras (tokens) do SQL
    bad = tokens & _FORBIDDEN                    # interseção com as proibidas
    if bad:                                      # se houver alguma proibida...
        raise SqlGuardrailError(f"Comando proibido detectado: {', '.join(sorted(bad))}.")  # rejeita

    if allowed_schemas:                          # se há whitelist de schemas...
        used = {                                 # acha os schemas usados em FROM/JOIN (schema.tabela)
            m.group(1)
            for m in re.finditer(r"\b(?:FROM|JOIN)\s+([A-Za-z_]\w*)\.", clean, flags=re.I)
        }
        allowed = {a.lower() for a in allowed_schemas}  # whitelist em minúsculas
        illegal = {u for u in used if u.lower() not in allowed}  # schemas fora da whitelist
        if illegal:                              # se usou algum não permitido...
            raise SqlGuardrailError(f"Schema não permitido: {', '.join(sorted(illegal))}.")  # rejeita

    return _ensure_limit(stmt, row_limit)        # garante um limite de linhas e devolve o SQL


def _ensure_limit(sql: str, row_limit: int) -> str:  # adiciona LIMIT se não houver limite algum
    if re.search(r"\bLIMIT\s+\d+", sql, flags=re.I):     # já tem LIMIT (Postgres/MySQL)?
        return sql                                        # então não mexe
    if re.search(r"\bTOP\s+\d+", sql, flags=re.I):        # já tem TOP (SQL Server)?
        return sql                                        # não mexe
    if re.search(r"\bFETCH\s+FIRST\b", sql, flags=re.I):  # já tem FETCH FIRST (Oracle)?
        return sql                                        # não mexe
    return f"{sql}\nLIMIT {row_limit}"                    # senão, acrescenta LIMIT padrão


# --------------------------------------------------------------------------- #
# PII (dados pessoais) — mascarados antes de ir ao LLM
# --------------------------------------------------------------------------- #
_CPF = re.compile(r"\b\d{3}\.?\d{3}\.?\d{3}-?\d{2}\b")   # padrão de CPF (com ou sem pontuação)
_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")     # padrão de e-mail


def mask_pii(text: str) -> str:   # substitui PII por marcadores genéricos
    """Mascara PII conhecida (CPF, e-mail) antes de enviar ao LLM."""
    if not text:                  # se vazio/None...
        return text               # ...devolve como veio
    text = _CPF.sub("[CPF]", text)      # troca CPFs por [CPF]
    text = _EMAIL.sub("[EMAIL]", text)  # troca e-mails por [EMAIL]
    return text                   # devolve o texto mascarado (para outros PII, adicione regex aqui)


# --------------------------------------------------------------------------- #
# Porta de escrita (kill-switch + threshold)
# --------------------------------------------------------------------------- #
def write_back_allowed(*, enabled: bool, confidence: float, threshold: float) -> bool:  # pode escrever?
    """Só escreve no ticket se o kill-switch estiver ligado e a confiança >= threshold."""
    return bool(enabled) and confidence >= threshold  # True só se ligado E confiança suficiente
