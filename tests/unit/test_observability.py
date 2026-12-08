# test_observability.py
import logging

from rca_agent import observability


class TestSetupObservability:
    def test_logger_do_pacote_em_info(self):
        # após setup, o logger 'rca_agent' fica em nível INFO
        observability.setup_observability()
        assert logging.getLogger("rca_agent").level == logging.INFO

    def test_adiciona_handler_proprio_no_stdout(self):
        # mesmo sob uvicorn (root já com handler), o pacote ganha handler próprio
        logging.getLogger().addHandler(logging.NullHandler())  # simula uvicorn
        observability.setup_observability()
        tags = [getattr(h, "_tag", None) for h in logging.getLogger("rca_agent").handlers]
        assert observability._HANDLER_TAG in tags

    def test_nao_duplica_handler_em_chamadas_repetidas(self):
        # chamar duas vezes não duplica o nosso handler (idempotente)
        observability.setup_observability()
        observability.setup_observability()
        tags = [getattr(h, "_tag", None) for h in logging.getLogger("rca_agent").handlers]
        assert tags.count(observability._HANDLER_TAG) == 1
