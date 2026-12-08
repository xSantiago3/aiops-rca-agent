# test_orchestrator.py
from rca_agent.agents.orchestrator import build_graph


class TestBuildGraph:
    def test_compila_app_com_invoke(self):
        # build_graph compila o grafo e devolve um app executável (.invoke)
        assert hasattr(build_graph(), "invoke")
