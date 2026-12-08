# test_llm.py
import types

from rca_agent import llm


class TestProviderHint:
    def test_azure(self):
        # provider azure_openai vem de langchain-openai
        assert llm._provider_hint("azure_openai") == "langchain-openai"

    def test_anthropic(self):
        # provider anthropic vem de langchain-anthropic
        assert llm._provider_hint("anthropic") == "langchain-anthropic"

    def test_desconhecido_usa_prefixo(self):
        # provider desconhecido cai no padrão langchain-<provider>
        assert llm._provider_hint("xyz") == "langchain-xyz"


class TestGetChatModel:
    def test_primario_usa_build_chat(self, monkeypatch):
        # get_chat_model constrói o cliente do provider primário
        llm.get_chat_model.cache_clear()
        monkeypatch.setattr(llm, "_build_chat", lambda chat: "CLIENT")
        try:
            assert llm.get_chat_model() == "CLIENT"
        finally:
            llm.get_chat_model.cache_clear()

    def test_fallback_none_sem_reserva(self, monkeypatch):
        # sem chat_fallback configurado, get_chat_model_fallback devolve None
        llm.get_chat_model_fallback.cache_clear()
        monkeypatch.setattr(
            llm, "get_config",
            lambda: types.SimpleNamespace(llm=types.SimpleNamespace(chat_fallback=None)),
        )
        try:
            assert llm.get_chat_model_fallback() is None
        finally:
            llm.get_chat_model_fallback.cache_clear()
