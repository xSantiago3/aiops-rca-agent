"""Testes dos guardrails (spec: SAFETY-guardrails). Puros — não exigem acesso externo.

ONDE MEXER: ao mudar as regras em safety.py, atualize/adicione casos aqui.
"""

from __future__ import annotations  # anotações de tipo adiantadas

import pytest  # framework de testes

from rca_agent.safety import (  # funções sob teste
    SqlGuardrailError,       # exceção esperada quando o SQL é inválido
    mask_pii,                # mascaramento de PII
    validate_read_only_sql,  # validação de SQL read-only
    write_back_allowed,      # porta de escrita
)


def test_select_ok_e_recebe_limit():  # SELECT válido deve passar e ganhar LIMIT
    out = validate_read_only_sql("SELECT id FROM propostas.PROPOSTA", allowed_schemas=["propostas"])
    assert out.upper().startswith("SELECT")  # continua sendo um SELECT
    assert "LIMIT" in out.upper()            # recebeu um LIMIT


def test_limit_existente_nao_duplica():  # se já tem LIMIT, não adiciona outro
    out = validate_read_only_sql("SELECT id FROM propostas.PROPOSTA LIMIT 10",
                                 allowed_schemas=["propostas"])
    assert out.upper().count("LIMIT") == 1   # só um LIMIT


def test_top_do_sqlserver_e_respeitado():  # TOP (SQL Server) conta como limite
    out = validate_read_only_sql("SELECT TOP 5 id FROM propostas.PROPOSTA",
                                 allowed_schemas=["propostas"])
    assert "LIMIT" not in out.upper()        # não força LIMIT quando já há TOP


def test_with_cte_ok():  # consultas com WITH (CTE) são permitidas
    sql = "WITH x AS (SELECT id FROM propostas.PROPOSTA) SELECT * FROM x"
    out = validate_read_only_sql(sql, allowed_schemas=["propostas"])
    assert out.upper().startswith("WITH")    # começa com WITH


@pytest.mark.parametrize(  # roda o mesmo teste para vários SQLs proibidos
    "sql",
    [
        "DELETE FROM propostas.PROPOSTA",             # DELETE
        "UPDATE propostas.PROPOSTA SET status='X'",   # UPDATE
        "DROP TABLE propostas.PROPOSTA",              # DROP
        "INSERT INTO propostas.PROPOSTA VALUES (1)",  # INSERT
    ],
)
def test_rejeita_dml_ddl(sql):  # qualquer comando destrutivo deve ser rejeitado
    with pytest.raises(SqlGuardrailError):  # espera-se a exceção
        validate_read_only_sql(sql)


def test_rejeita_multiplos_statements():  # não pode ter mais de um comando
    with pytest.raises(SqlGuardrailError):
        validate_read_only_sql("SELECT 1; SELECT 2")


def test_rejeita_schema_fora_da_whitelist():  # schema não listado é barrado
    with pytest.raises(SqlGuardrailError):
        validate_read_only_sql("SELECT * FROM secreto.USUARIOS", allowed_schemas=["propostas"])


def test_mask_pii():  # CPF e e-mail devem ser mascarados
    masked = mask_pii("cliente 123.456.789-00 email joao@x.com")
    assert "[CPF]" in masked and "[EMAIL]" in masked  # marcadores presentes


def test_write_back_gate():  # a porta de escrita respeita kill-switch e threshold
    assert write_back_allowed(enabled=True, confidence=0.9, threshold=0.6) is True   # ligado + confiança alta
    assert write_back_allowed(enabled=True, confidence=0.4, threshold=0.6) is False  # confiança baixa
    assert write_back_allowed(enabled=False, confidence=0.9, threshold=0.6) is False  # kill-switch off
