# test_sql_executor.py
import types

import pytest

from rca_agent.tools import sql_executor


class _Result:
    def keys(self):
        return ["a"]

    def __iter__(self):
        return iter([types.SimpleNamespace(_mapping={"a": 1})])


class _Conn:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, stmt):
        return _Result()


class _Engine:
    def connect(self):
        return _Conn()


def _ds():
    return types.SimpleNamespace(name="db", read_only=True, allowed_schemas=[], row_limit=1000,
                                 resolve_dsn=lambda: "sqlite://")


class TestIsSimple:
    def test_tipos_simples(self):
        # _is_simple True p/ tipos serializáveis diretos
        assert sql_executor._is_simple(1) is True

    def test_tipo_complexo(self):
        # _is_simple False p/ objetos complexos
        assert sql_executor._is_simple(object()) is False


class TestRunQuery:
    def test_devolve_linhas(self, monkeypatch):
        # run_query valida, executa e devolve as linhas
        monkeypatch.setattr(sql_executor, "get_config",
                            lambda: types.SimpleNamespace(get_datasource=lambda n: _ds()))
        monkeypatch.setattr(sql_executor, "validate_read_only_sql",
                            lambda sql, allowed_schemas, row_limit: sql)
        monkeypatch.setattr(sql_executor, "_engine", lambda name: _Engine())
        assert sql_executor.run_query("SELECT a FROM t").rows == [{"a": 1}]

    def test_erro_do_banco_vira_toolerror(self, monkeypatch):
        # falha no banco é encapsulada em ToolError
        monkeypatch.setattr(sql_executor, "get_config",
                            lambda: types.SimpleNamespace(get_datasource=lambda n: _ds()))
        monkeypatch.setattr(sql_executor, "validate_read_only_sql",
                            lambda sql, allowed_schemas, row_limit: sql)

        class _BoomEngine:
            def connect(self):
                raise RuntimeError("db down")

        monkeypatch.setattr(sql_executor, "_engine", lambda name: _BoomEngine())
        with pytest.raises(sql_executor.ToolError):
            sql_executor.run_query("SELECT 1")
