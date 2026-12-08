"""A regua passa a avaliar o "metric event" SEM volumetria pela razao que o proprio alerta declara.
Texto dos casos: exemplo sintetico no formato em que o Dynatrace grava."""
import pytest

from rca_agent import alerts, criticidade
from rca_agent.models import Criticidade, Diagnosis
from rca_agent.tools import teams

_DESC_5XX = ("**Alerta:** taxa de erro 5xx na integração externa.\n\nThe (HTTP 5xx  errors) value of 3.33 % was "
             "above the baseline of 1.37 %.\nJanela: 3 de {samples} amostras em violação.\n\nAPI: "
             "https://api.example/gateway/v1/api/busca-cep")
_DESC_SEM_NUMERO = "The log.custom.gcp.datastream value was above normal behavior. ERROR ID: datastream-global"
_AMBIENTE = [{"id": "ENVIRONMENT-0000000000000001", "type": "dt.entity.environment"}]


def _rec(desc, nome="Erro 5xx integração externa - https://api.example/busca-cep"):
    return {"event.name": nome, "event.status": "ACTIVE", "event.category": "CUSTOM_ALERT", "event.description": desc}


def _ctx(**extra):
    c = {"affected_entities": _AMBIENTE, "recurrence": {"count": 3},
         "coleta": {"service_health": "desligado", "baseline": "desligado", "custom_alert": "vazio"}}
    c.update(extra)
    return c


class TestFrase:
    def test_le_valor_e_referencia_do_texto_real(self):
        assert alerts._razao_do_metric_event(_rec(_DESC_5XX)) == (3.33, 1.37)

    @pytest.mark.parametrize("desc", [
        _DESC_SEM_NUMERO,
        "The value of 3.33 % was below the baseline of 9.0 %.",           # queda nao e o desvio que a regua le
        "The value of 340 ms was above the baseline of 120 ms.",          # unidade diferente de %
        "The value of 3.33 % was above the baseline of 0 %.",             # referencia zero nao da razao
        "",
    ])
    def test_sem_a_frase_certa_nao_ha_razao(self, desc):
        assert alerts._razao_do_metric_event(_rec(desc)) is None

    def test_limiar_estatico_tambem_vale(self):
        r = _rec("The (CPU) value of 96 % was above the threshold of 80 %.")
        assert alerts._razao_do_metric_event(r) == (96.0, 80.0)


class TestNivelPelaRazao:
    @pytest.mark.parametrize("razao, esperado", [(25, ("ERRO", 11)), (20, ("ERRO", 11)), (19.99, ("ATENCAO", 12)),
                                                (5, ("ATENCAO", 12)), (4.99, ("INFO", 13)), (2.43, ("INFO", 13))])
    def test_limiares_de_5x_e_20x(self, razao, esperado):
        assert criticidade.nivel_razao(razao) == esperado

    def test_escopo_de_ambiente_tira_um_como_na_regua_de_volume(self):
        """O -1 vale aqui tambem. 25x de ambiente = ATENCAO, e nao ERRO."""
        assert criticidade.classificar_por_razao("x", 25, 1)[0] == "ERRO"
        n, regra, _, aj = criticidade.classificar_por_razao("x", 25, 1, escopo_ambiente=True)
        assert (n, regra) == ("ATENCAO", 11) and "-1 escopo de ambiente" in aj

    def test_modificadores_sao_os_mesmos_da_regua_de_volume(self):
        """Mesmo nivel base (ERRO), mesmos modificadores -> mesmo nivel final e mesmos ajustes.
        Volume: regra 5 (>= 100 erros/h e 3x o basal). Razao: 25x."""
        kw = dict(recorrencia=40, so_infraestrutura=True, escopo_ambiente=True, fechado=True)
        vol = criticidade.classificar("Pagamento PIX", 10000, 400, 1.0, horas=1, **kw)
        raz = criticidade.classificar_por_razao("Pagamento PIX", 25, 1, **kw)
        assert vol[1] == 5 and raz[1] == 11
        assert (vol[0], vol[3]) == (raz[0], raz[3])


class TestNaRegua:
    def test_o_caso_do_card_sai_INFO_e_nao_vai_ao_teams(self):
        """O caso do card: 3,33% sobre 1,37% = 2,4x -> INFO (regra 13). Antes: nao avaliada, entregue sem faixa."""
        c, motivo = alerts._avaliar_criticidade_com_motivo(_rec(_DESC_5XX), _ctx())
        assert motivo == "" and (c.nivel, c.regra) == ("INFO", 13)
        assert (c.taxa, c.basal, c.reqs) == (3.33, 1.37, 0)
        assert not c.entregavel

    def test_vinte_vezes_de_ambiente_leva_os_dois_menos_um_e_nao_e_entregue(self):
        """Entidade de ambiente = nenhum SERVICE (-1 so infraestrutura) E escopo de ambiente (-1):
        ERRO - 2 = INFO. E o mesmo que a regua de volume ja faz com alerta de ambiente."""
        c, _ = alerts._avaliar_criticidade_com_motivo(_rec(_DESC_5XX.replace("3.33 %", "30 %")), _ctx())
        assert (c.nivel, c.regra, c.entregavel) == ("INFO", 11, False)
        assert {"-1 so infraestrutura (nenhum servico afetado)", "-1 escopo de ambiente"} <= set(c.ajustes)

    def test_com_servico_afetado_os_vinte_vezes_chegam_com_faixa(self):
        """Sem os dois -1 (o alerta toca um SERVICE e nao e de ambiente), 20x e ERRO -- e entregue."""
        ctx = _ctx(affected_entities=[{"id": "SERVICE-1", "type": "dt.entity.service"}])
        c, _ = alerts._avaliar_criticidade_com_motivo(_rec(_DESC_5XX.replace("3.33 %", "30 %")), ctx)
        assert (c.nivel, c.entregavel) == ("ERRO", True)

    def test_A2_alerta_sem_numero_segue_nao_avaliado_e_entregue(self):
        """Custom alert sem numero no texto (ex.: "Error GCP Datastream") e deste tipo."""
        assert alerts._avaliar_criticidade_com_motivo(_rec(_DESC_SEM_NUMERO), _ctx()) == (None, "sem_volumetria")

    def test_volume_do_custom_alert_vence_o_texto(self):
        ctx = _ctx(custom_alert={"volume": 2000, "erros": 130, "limiar_pct": 5.0})
        c, _ = alerts._avaliar_criticidade_com_motivo(_rec(_DESC_5XX), ctx)
        assert c.reqs == 2000 and c.regra not in (11, 12, 13)

    def test_coletor_que_falhou_nao_esconde_a_razao_do_texto(self):
        """O texto vem do registro do problem, nao de coletor: e dado completo."""
        c, motivo = alerts._avaliar_criticidade_com_motivo(
            _rec(_DESC_5XX), _ctx(coleta={"service_health": "desligado", "custom_alert": "timeout"}))
        assert c is not None and motivo == ""


class TestNoCard:
    def test_toda_regra_nova_tem_frase(self):
        for r in (11, 12, 13):
            assert r in teams._REGRA_TEXTO

    def test_faixa_mostra_a_razao_e_nao_zero_requisicoes(self):
        d = Diagnosis(hypothesis="x", criticidade=Criticidade(nivel="ERRO", regra=11, taxa=30.0, basal=1.37))
        texto = str(teams._faixa_criticidade(d))
        assert "referência do alerta 1.37%" in texto and "21.9×" in texto
        assert "0 erros em 0 req" not in texto
