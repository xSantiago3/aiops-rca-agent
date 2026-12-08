"""Fixtures de todos os testes unitarios."""
import pytest


@pytest.fixture(autouse=True)
def _disjuntor_do_grafo_fechado():
    """O disjuntor do grafo (`kbgraph.disponivel`) e estado de PROCESSO: uma falha de rede simulada
    num teste pausaria o grafo para os seguintes, e eles passariam ou falhariam pela ordem de
    execucao. Cada teste comeca com o grafo fora da pausa."""
    from rca_agent.tools import kbgraph
    kbgraph._pausa["ate"] = 0.0
    yield
    kbgraph._pausa["ate"] = 0.0
