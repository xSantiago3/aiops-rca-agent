"""A regua mora no PACOTE e o autoteste dela roda junto com os testes.

A regua ja morou em scripts/, que o .dockerignore exclui. Quando o build passou a respeitar o
.dockerignore, a imagem subiu sem regua: todo alerta "nao avaliado", e o filtro do Teams, que falha
aberto, deixou tudo passar. E o autoteste (scripts/criticidade_regua.py) nao rodava em lugar
nenhum -- uma regua quebrada so apareceria em producao.
"""
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import rca_agent
from rca_agent import alerts, criticidade

_RAIZ = Path(__file__).resolve().parents[2]


def test_alerts_carrega_a_regua_DO_PACOTE():
    """Nao de scripts/: o pacote vai para a imagem com o `pip install`, seja qual for o build."""
    assert alerts.criticidade is criticidade
    assert Path(criticidade.__file__).resolve().parent == Path(rca_agent.__file__).resolve().parent


def test_caminho_antigo_devolve_o_MESMO_modulo():
    """Validacao offline e o autoteste importam `criticidade` de scripts/. Copia divergiria calada."""
    spec = importlib.util.spec_from_file_location("criticidade_pelo_caminho_antigo",
                                                  _RAIZ / "scripts" / "criticidade.py")
    antigo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(antigo)
    assert antigo.classificar is criticidade.classificar
    assert antigo.nivel_base is criticidade.nivel_base
    assert antigo.NIVEIS is criticidade.NIVEIS


def test_autoteste_da_regua_nos_casos_medidos_nao_diverge():
    """Os casos de referencia (volumetria, lentidao, taxa que ja e o basal) e os modificadores."""
    r = subprocess.run([sys.executable, str(_RAIZ / "scripts" / "criticidade_regua.py")],
                       capture_output=True, text=True, encoding="utf-8", cwd=_RAIZ,
                       env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    assert r.returncode == 0, (r.stdout[-3000:] + r.stderr[-2000:])
    assert "DIVERGENCIAS: 0" in r.stdout
