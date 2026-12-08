"""Testes da config declarativa (spec: CONFIG-loader). Valida que os YAMLs de exemplo carregam.

ONDE MEXER: ao mudar o formato dos YAMLs, ajuste/adicione asserts aqui.
"""

from __future__ import annotations  # anotações de tipo adiantadas

from rca_agent import config             # o módulo, p/ testar _modelo_por_env
from rca_agent.config import get_config  # função que carrega/valida a config


def test_config_carrega_e_valida():  # a config de exemplo deve carregar sem erro
    cfg = get_config()                        # carrega tudo (.env + YAMLs)
    ds = cfg.get_datasource("app_core")   # acha o datasource de exemplo
    assert ds.read_only is True               # deve ser read-only (segurança)
    assert "propostas" in ds.allowed_schemas  # o schema esperado está na whitelist


def test_catalogo_tem_tabelas_searchable():  # o catálogo deve ter tabelas para o RAG
    cfg = get_config()                        # carrega a config
    searchable = cfg.searchable_tables()      # filtra as tabelas searchable
    assert searchable, "esperado ao menos uma tabela searchable no catalog.yaml"  # não pode ser vazio
    assert all(t.searchable for t in searchable)  # todas realmente searchable


def test_mcp_config_carrega():  # a config dos servidores MCP deve carregar
    cfg = get_config()                        # carrega a config
    assert "servicenow" in cfg.mcp.servers    # servidor ServiceNow declarado
    assert "dynatrace" in cfg.mcp.servers      # servidor Dynatrace declarado
    sn = cfg.get_mcp("servicenow")            # config do ServiceNow
    assert sn.transport in ("http", "sse", "stdio")  # transporte válido
    assert sn.tool("get_incident")            # nome lógico mapeado para um nome real


def test_llm_config_carrega():  # a config de LLM (chat + embeddings) deve carregar
    cfg = get_config()                        # carrega a config
    assert cfg.llm.chat.provider             # há um provider de chat definido
    assert cfg.llm.chat.model                # e um modelo
    assert cfg.llm.embedding.provider        # há um provider de embeddings
    assert cfg.llm.embedding.model           # e um modelo


def test_rag_indices_validos():  # os índices de RAG devem estar coerentes
    cfg = get_config()                        # carrega a config
    names = {i.name for i in cfg.rag.indexes}  # nomes dos índices declarados
    assert {"tables_catalog", "historical_incidents"} <= names  # os dois índices base existem
    for idx in cfg.rag.indexes:               # para cada índice...
        if idx.embedded_mode == "compute_at_ingest":  # se embeda na ingestão...
            assert idx.text_fields            # ...precisa ter campos de texto
        else:                                 # se usa vetor pronto...
            assert idx.precomputed_vector_column  # ...precisa apontar a coluna do vetor


class TestModeloPorEnv:
    """O deployment de chat vem do AMBIENTE, nunca cravado no llm.yaml.

    Um llm.yaml com deployment que nao existe no gateway do ambiente -> 404 DeploymentNotFound
    no primario E no reserva, e o card sai "degradado (LLM indisponivel)" -- enquanto o
    pipeline manda LLM_MODEL e ninguem le."""

    def _bruto(self):
        # nomes NEUTROS: o teste checa a precedencia, nao reproduz deployment de ninguem
        return {"chat": {"provider": "azure_openai", "model": "modelo-do-yaml"},
                "chat_fallback": {"provider": "azure_openai", "model": "reserva-do-yaml"},
                "embedding": {"provider": "azure_openai", "model": "text-embedding-3-large"}}

    def test_env_vence_o_yaml(self, monkeypatch):
        monkeypatch.setenv("LLM_MODEL", "gpt-5.6")
        monkeypatch.setenv("LLM_MODEL_FALLBACK", "gpt-5.6")
        b = self._bruto()
        config._modelo_por_env(b)
        assert b["chat"]["model"] == "gpt-5.6"
        assert b["chat_fallback"]["model"] == "gpt-5.6"

    def test_sem_env_o_yaml_manda(self, monkeypatch):
        monkeypatch.delenv("LLM_MODEL", raising=False)
        monkeypatch.delenv("LLM_MODEL_FALLBACK", raising=False)
        b = self._bruto()
        config._modelo_por_env(b)
        assert b["chat"]["model"] == "modelo-do-yaml"
        assert b["chat_fallback"]["model"] == "reserva-do-yaml"

    def test_so_o_primario_definido_nao_mexe_no_reserva(self, monkeypatch):
        monkeypatch.setenv("LLM_MODEL", "gpt-5.6")
        monkeypatch.delenv("LLM_MODEL_FALLBACK", raising=False)
        b = self._bruto()
        config._modelo_por_env(b)
        assert b["chat"]["model"] == "gpt-5.6"
        assert b["chat_fallback"]["model"] == "reserva-do-yaml"

    def test_env_vazia_nao_apaga_o_yaml(self, monkeypatch):
        # variavel presente e VAZIA (o pipeline pode entregar "" em vez de omitir a variavel)
        monkeypatch.setenv("LLM_MODEL", "")
        b = self._bruto()
        config._modelo_por_env(b)
        assert b["chat"]["model"] == "modelo-do-yaml"

    def test_nao_explode_sem_reserva_no_yaml(self, monkeypatch):
        monkeypatch.setenv("LLM_MODEL_FALLBACK", "x")
        b = {"chat": {"provider": "azure_openai", "model": "a"},
             "embedding": {"provider": "azure_openai", "model": "e"}}
        config._modelo_por_env(b)          # chat_fallback ausente: nao pode levantar
        assert "chat_fallback" not in b
