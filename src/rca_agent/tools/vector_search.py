"""Vector search / RAG (spec: TOOL-vector-search).

Backend configurável (Azure AI Search | pgvector) e modo de embedding por índice
(precomputed | compute_at_ingest), tudo lido de config/rag.yaml. Nenhum nome hardcoded.

ONDE MEXER: índices/campos/modo vêm de config/rag.yaml; a integração com o store fica aqui.
"""

from __future__ import annotations  # anotações de tipo adiantadas

from typing import Any  # tipo genérico

from ..config import IndexConfig, RagConfig, get_config  # config de RAG
from ..observability import get_logger  # logger
from .base import ToolError  # erro padrão de tool

_log = get_logger(__name__)  # logger deste módulo


def _find_index(rag: RagConfig, name: str) -> IndexConfig:  # acha um índice pelo nome no rag.yaml
    idx = next((i for i in rag.indexes if i.name == name), None)  # primeiro que bater
    if idx is None:                       # se não existir...
        raise ToolError(f"Índice '{name}' não existe em rag.yaml.")  # ...erro claro
    return idx                            # devolve a config do índice


class VectorSearch:  # faz busca semântica em um índice declarado no rag.yaml
    def __init__(self, index_name: str) -> None:  # recebe o nome do índice
        cfg = get_config()                # carrega a config
        self.rag = cfg.rag                # seção de RAG
        self.index = _find_index(self.rag, index_name)  # config do índice alvo
        self.backend = self.rag.vector_store.backend    # backend (azure_ai_search | pgvector)
        self._endpoint = cfg.settings.azure_search_endpoint  # URL do Azure AI Search
        self._key = cfg.settings.azure_search_key            # chave do Azure AI Search

    def _search_client(self):  # cria o SearchClient do Azure AI Search
        from azure.core.credentials import AzureKeyCredential  # credencial por chave
        from azure.search.documents import SearchClient        # cliente de busca

        return SearchClient(self._endpoint, self.index.name, AzureKeyCredential(self._key))  # cliente

    def search(self, query: str, top: int = 5) -> list[dict[str, Any]]:  # busca semântica
        """Embeda a query e faz busca vetorial no campo configurado. Retorna docs (dicts)."""
        if self.backend != "azure_ai_search":  # só implementamos Azure AI Search por ora
            raise ToolError(f"Backend '{self.backend}' ainda não implementado (use azure_ai_search).")

        from azure.search.documents.models import VectorizedQuery  # consulta vetorial
        from ..llm import get_embeddings  # cliente de embeddings (import preguiçoso)

        vector = get_embeddings().embed_query(query)  # transforma a query em vetor
        vq = VectorizedQuery(              # monta a consulta vetorial
            vector=vector,                 # o vetor da query
            k_nearest_neighbors=top,       # quantos vizinhos buscar
            fields=self.index.vector_field,  # em qual campo vetorial procurar
        )
        client = self._search_client()     # cria o cliente
        results = client.search(search_text=None, vector_queries=[vq], top=top)  # executa a busca
        return [dict(r) for r in results]  # devolve os documentos como dicionários


# --------------------------------------------------------------------------- #
# Ingestão (indexação)
# --------------------------------------------------------------------------- #
def _catalog_documents() -> list[dict[str, Any]]:  # gera 1 doc por tabela searchable do catálogo
    cfg = get_config()                    # carrega a config
    docs: list[dict[str, Any]] = []       # acumula documentos
    for tbl in cfg.searchable_tables():   # só tabelas marcadas como searchable
        col_desc = "; ".join(             # junta as descrições das colunas em um texto
            f"{c.name} ({c.type}): {c.description}" for c in tbl.columns
        )
        docs.append(                      # monta o documento a indexar
            {
                "id": f"{tbl.datasource}.{tbl.schema_}.{tbl.name}",  # identificador único
                "datasource": tbl.datasource,          # datasource
                "schema": tbl.schema_,                 # schema
                "table": tbl.name,                     # nome da tabela
                "table_description": tbl.description,  # descrição da tabela
                "column_descriptions": col_desc,       # descrições das colunas
            }
        )
    return docs                           # devolve os documentos


def _ingest_index(idx: IndexConfig, docs: list[dict[str, Any]]) -> int:  # indexa docs em um índice
    from azure.core.credentials import AzureKeyCredential  # credencial
    from azure.search.documents import SearchClient        # cliente de busca

    cfg = get_config()                    # config (endpoint/chave)
    client = SearchClient(cfg.settings.azure_search_endpoint, idx.name, AzureKeyCredential(cfg.settings.azure_search_key))

    if idx.embedded_mode == "compute_at_ingest":  # se precisamos embedar no ingest...
        from ..llm import get_embeddings  # cliente de embeddings
        emb = get_embeddings()            # instancia o cliente
        texts = [                          # monta o texto a embedar juntando os text_fields
            " \n".join(str(d.get(f, "")) for f in idx.text_fields) for d in docs
        ]
        vectors = emb.embed_documents(texts)  # gera os vetores em lote
        for d, v in zip(docs, vectors):    # associa cada doc ao seu vetor
            d[idx.vector_field] = v        # grava o vetor no campo configurado
    # se embedded_mode == precomputed, assume-se que os docs já trazem o vetor no campo certo

    result = client.upload_documents(documents=docs)  # envia os documentos para o índice
    return len(result)                    # devolve quantos foram enviados


def ingest_all() -> None:  # ingere (indexa) todos os índices declarados no rag.yaml
    """Ingestão de todos os índices declarados em rag.yaml (Makefile: make ingest)."""
    cfg = get_config()                    # config de RAG
    for idx in cfg.rag.indexes:           # percorre cada índice
        if idx.source == "catalog":       # fonte = catálogo de dados
            docs = _catalog_documents()   # gera docs a partir do catalog.yaml
        elif idx.source == "servicenow_resolved":  # fonte = INCs resolvidos
            from . import servicenow      # import preguiçoso
            sims = servicenow.search_resolved_incidents(query="*", top=1000)  # puxa resolvidos
            docs = [                       # mapeia para documentos indexáveis
                {
                    "id": s.number,
                    "number": s.number,
                    "short_description": s.short_description,
                    "description": "",
                    "resolution_notes": s.resolution_notes,
                }
                for s in sims
            ]
        else:                             # fonte desconhecida...
            _log.warning("Índice '%s': source '%s' sem ingestão implementada — pulando.", idx.name, idx.source)
            continue                      # ...pula

        n = _ingest_index(idx, docs)      # indexa os documentos
        _log.info("[ingest] índice=%s docs=%s modo=%s", idx.name, n, idx.embedded_mode)  # log


if __name__ == "__main__":  # permite rodar via linha de comando (make ingest)
    import argparse  # parser de argumentos de CLI

    parser = argparse.ArgumentParser(description="RAG ingest")  # define o CLI
    parser.add_argument("--ingest", action="store_true", help="Ingerir todos os índices")  # flag
    args = parser.parse_args()  # lê os argumentos
    if args.ingest:  # se passou --ingest...
        ingest_all()  # ...roda a ingestão
