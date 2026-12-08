# test_vector_search.py
import types

import pytest

from rca_agent.tools import vector_search
from rca_agent.tools.base import ToolError


class TestFindIndex:
    def test_acha_indice(self):
        # _find_index devolve a config do índice pelo nome
        rag = types.SimpleNamespace(indexes=[types.SimpleNamespace(name="idx")])
        assert vector_search._find_index(rag, "idx").name == "idx"

    def test_indice_inexistente_levanta(self):
        # índice ausente no rag.yaml levanta ToolError
        rag = types.SimpleNamespace(indexes=[])
        with pytest.raises(ToolError):
            vector_search._find_index(rag, "x")


class TestSearchBackendGuard:
    def test_backend_nao_azure_levanta(self, monkeypatch):
        # backend diferente de azure_ai_search não é implementado
        cfg = types.SimpleNamespace(
            rag=types.SimpleNamespace(
                indexes=[types.SimpleNamespace(name="idx", vector_field="v")],
                vector_store=types.SimpleNamespace(backend="pgvector"),
            ),
            settings=types.SimpleNamespace(azure_search_endpoint="", azure_search_key=""),
        )
        monkeypatch.setattr(vector_search, "get_config", lambda: cfg)
        vs = vector_search.VectorSearch("idx")
        with pytest.raises(ToolError):
            vs.search("consulta")


class TestCatalogDocuments:
    def test_gera_lista(self):
        # _catalog_documents gera uma lista de documentos a partir do catálogo
        assert isinstance(vector_search._catalog_documents(), list)
