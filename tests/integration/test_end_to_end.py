"""Teste end-to-end (spec: E2E). Requer acesso externo (Azure/MCP/DB) → skip por padrão.

ONDE MEXER: para rodar de verdade, configure os acessos e defina RUN_E2E=1.
"""

from __future__ import annotations  # anotações de tipo adiantadas

import os  # para ler a variável RUN_E2E

import pytest  # framework de testes

pytestmark = pytest.mark.skipif(  # pula este arquivo inteiro, a menos que...
    os.getenv("RUN_E2E") != "1",  # ...RUN_E2E esteja definido como "1"
    reason="E2E requer Azure/MCP/DB configurados; defina RUN_E2E=1 para rodar.",  # motivo do skip
)


def test_pipeline_gera_enriquecimento():  # verifica que o grafo compila e é executável
    # TODO: disparar INC de teste -> validar work note de enriquecimento.
    from rca_agent.agents.orchestrator import build_graph  # import só quando o teste roda

    app = build_graph()   # compila o grafo
    assert app is not None  # o grafo foi criado
