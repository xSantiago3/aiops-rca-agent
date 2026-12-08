"""Re-export da regua, que agora mora em `src/rca_agent/criticidade.py`.

POR QUE MUDOU: `scripts/` e excluido pelo .dockerignore. A regua so entrava na imagem porque um
build antigo ignorava o .dockerignore; quando o build passou a respeita-lo, a imagem subiu sem
regua: todo alerta saiu "nao avaliado", e o filtro do Teams, que falha aberto, deixou tudo passar.
Dentro do pacote a regua vai com o `pip install`, seja qual for o build.

Este arquivo existe so para quem ainda importa pelo caminho antigo (`criticidade_regua.py` e
scripts de validacao). Codigo novo importa `rca_agent.criticidade`.
"""
from __future__ import annotations

import sys
from pathlib import Path

try:
    from rca_agent.criticidade import *  # noqa: F401,F403
except ImportError:                          # checkout sem o pacote instalado
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from rca_agent.criticidade import *  # noqa: F401,F403
