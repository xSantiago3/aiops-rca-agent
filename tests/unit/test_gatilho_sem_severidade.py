# test_gatilho_sem_severidade.py -- o gatilho do workflow de entrada nao pode depender de campo opcional.
#
# O Dynatrace passou a mandar problemas SEM `event.severity`. O gatilho tinha `event.severity <= 3`, e nulo
# nunca passa na comparacao: o RCA parou de receber alertas, sem erro em lugar nenhum. E a clausula nunca
# filtrou nada de util -- problemas com severidade > 3 praticamente nao aparecem.
import json
from pathlib import Path

_TEMPLATE = Path(__file__).resolve().parents[2] / "scripts" / "dynatrace_templates" / "workflow_inbound.json"


def _gatilho():
    return json.loads(_TEMPLATE.read_text(encoding="utf-8"))["trigger"]["eventTrigger"]


def test_filtro_nao_depende_de_severidade():
    assert "event.severity" not in _gatilho()["filterQuery"]


def test_limiar_de_severidade_desligado_na_configuracao():
    """A UI do Dynatrace REGENERA o filterQuery a partir da triggerConfiguration ao salvar. Tirar so do
    filterQuery deixaria o defeito voltar na primeira edicao feita pela UI."""
    assert _gatilho()["triggerConfiguration"]["value"]["severityThreshold"] is None


def test_o_resto_do_gatilho_continua():
    fq = _gatilho()["filterQuery"]
    for parte in ('event.kind == "DAVIS_PROBLEM"', 'event.status == "ACTIVE"', "dt.analysis.ready == true",
                  '"CUSTOM_ALERT"', '"SLOWDOWN"', '"ERROR"'):
        assert parte in fq, parte
