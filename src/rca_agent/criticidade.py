"""A REGUA de criticidade de alerta -- so a regra, importavel.

Separada do autoteste de proposito: `scripts/criticidade_regua.py` tem o teste no nivel do modulo
(imprime e sai com codigo != 0), entao importar a regua de la seria impossivel -- quem quisesse
reusa-la teria de RE-IMPLEMENTAR, e validar uma copia nao valida o original.

Quem consome: `alerts.py` (o nivel do card), `scripts/criticidade_regua.py` (autoteste) e a
validacao offline contra incidentes rotulados.
"""
from __future__ import annotations

import re

NIVEIS = ["INFO", "ATENCAO", "ERRO", "CRITICO"]

# Apenas duas etapas. Havia uma terceira -- "Conclusao" (`assinatura|signature|formaliza|contrat`)
# -- e a validacao contra incidentes rotulados a REJEITOU: ela marcava proporcionalmente MAIS
# alertas que nao viraram incidente do que alertas que viraram, ou seja discriminava AO CONTRARIO.
#
# Ampliar para o funil inteiro do cliente (proposta, simulacao, garantia) tambem piora. O motivo e
# estrutural -- numa plataforma de credito TUDO e etapa do funil, e marcar tudo como critico nao
# separa nada.
_ETAPAS = [
    ("Login",     r"auth|login|idp|sso|token|challenge"),
    ("Pagamento", r"pag|payment|pix|ted|boleto|transf"),
]


def etapa_critica(nome: str) -> str | None:
    for etapa, pat in _ETAPAS:
        if re.search(pat, nome, re.I):
            return etapa
    return None


def nivel_base(reqs_h: float, erros_h: float, taxa: float, basal: float,
               reqs_janela: int, sustentado_1h: bool,
               basal_p95: float | None = None) -> tuple[str, int]:
    """Primeira regra que casa decide. Devolve (nivel, numero da regra).

    GUARDA de amostra (regra 0): taxa sobre menos de 20 requisicoes nao sustenta conclusao.
    Sem ela o servico de 1 req / 1 erro = 100% escalava para ERRO pela regra 8 -- o proprio
    caso que o documento chama de ruido. 20 e nao 100 porque 20 de 20 falhando ja e conclusivo;
    o piso de 100 fica onde importa, na regra que concede ERRO.

    DOIS multiplos do basal, nao um. Com apenas 3x, um servico de topo podia DOBRAR a taxa e
    despejar milhares de erros por hora ficando em INFO (ex.: 0,33% sobre basal 0,11% em
    centenas de milhares de req/h). Mas limiar absoluto puro tem o defeito oposto: servico grande
    produz milhares de erros/h em estado NORMAL. Entao volume alto exige desvio de 1,5x -- o
    bastante para separar do basal, pouco o bastante para nao precisar triplicar."""
    if reqs_janela < 20:
        return "INFO", 0
    d3 = basal > 0 and taxa >= 3.0 * basal
    d15 = basal > 0 and taxa >= 1.5 * basal
    # `basal_p95` OPCIONAL: p95 das taxas HORARIAS do proprio servico em 7 dias. Quando vem,
    # substitui o multiplo FRACO -- "acima do que este servico faz num dia normal" em vez de
    # "1,5x a media". Isso se calibra sozinho: tenant limpo tem p95 baixo, ruidoso tem p95 alto.
    #
    # POR QUE OPT-IN E DESLIGADO POR PADRAO: contra incidentes rotulados deu EMPATE em acuracia
    # -- recupera alguns incidentes, PERDE outro que hoje e coberto, e reduz o alarme extra. Nao
    # ha por que mudar o comportamento de tenant em producao por um empate.
    #
    # O ganho dele e PORTABILIDADE: os multiplos 1,5x/3x foram calibrados num tenant de basal
    # ~0,16% e NAO transferem para um tenant de basal uma ordem de grandeza menor -- la, 3x do
    # basal dispara com taxa que naquele tenant e ruido. Com p95 o criterio nasce calibrado.
    #
    # O multiplo FORTE (3x) fica como esta: so o corte em p95 >= 1,0 foi validado, nao um corte
    # forte baseado em p95. Nao se troca por numero que nao foi validado.
    if basal_p95 is not None and basal_p95 > 0:
        d15 = taxa >= basal_p95
    if taxa >= 50 and reqs_h >= 4000:
        return "CRITICO", 1
    if erros_h >= 1000 and d3:
        return "CRITICO", 2
    if erros_h >= 1000 and d15:
        return "ERRO", 3
    # A regra 4 era a UNICA das dez que concedia ERRO sem olhar o basal -- as vizinhas 3, 5, 6
    # e 7 todas exigem desvio. O caso que mostrou o defeito: um consumer Kafka com
    #
    #   113 erros em 113 req = 100%   e   basal 7d = 100%
    #
    # O alerta chama-se "Failure rate increase" e NAO HOUVE AUMENTO: 100% -> 100%. O consumer
    # falhava toda mensagem havia dias (MessageConversionException na conversao do payload). E um
    # defeito permanente de codigo, nao um incidente novo -- mas a regra 4 dava ERRO, e ERRO e
    # acionavel. Um servico cujo estado NORMAL e falhar mais de 50% acionava para sempre, toda vez
    # que processasse 100 mensagens.
    #
    # `acima_do_basal` e escrito assim, e nao reusando `d15`, por causa do basal ZERO: `d15`
    # comeca com `basal > 0`, entao um servico que NUNCA falha e passa a falhar 100% teria
    # d15=False e cairia para INFO -- o oposto do que se quer, e no caso mais importante que
    # existe. Sem basal, qualquer falha E desvio.
    acima_do_basal = basal <= 0 or taxa >= 1.5 * basal
    if taxa >= 50 and reqs_janela >= 100:
        if acima_do_basal:
            return "ERRO", 4
        # Regra 10 em vez de cair no INFO 9 generico: o motivo e diferente e o card deve poder
        # dize-lo. Equivalente em NIVEL -- sem d15 nao ha d3 (que e mais estrito), entao as
        # regras 5 a 8 nao teriam como casar e o destino ja seria INFO de qualquer forma.
        return "INFO", 10
    if erros_h >= 100 and d3:
        return "ERRO", 5
    if erros_h >= 100 and d15:
        return "ATENCAO", 6
    if erros_h >= 10 and d3:
        return "ATENCAO", 7
    if d3 and sustentado_1h:
        return "ATENCAO", 8
    return "INFO", 9


CRONICO = 30                      # ocorrencias do par ALERTA+ENTIDADE em 30d
QUEDA_CONF, QUEDA_PARC = -60.0, -30.0   # os MESMOS limiares que fetch_business_impact ja aplica

# Eixo de LATENCIA: desvio do tempo de resposta contra a MEDIANA do proprio servico em 7 dias.
# Limiares validados, nao escolhidos: comparando alertas que viraram incidente no ServiceNow com
# os que nao viraram, 5x foi o corte de melhor separacao e 20x o de negativo mais limpo. Quem
# virou incidente tinha desvio tipico perto de 10x; quem nao virou, perto de 1,5x.
# Latencia discrimina uma ordem de grandeza melhor que o eixo de ERRO, e e por isso que este eixo
# existe -- nao por simetria de desenho.
LAT_ERRO, LAT_ATENCAO = 20.0, 5.0
LAT_REQ_MIN_H = 100              # latencia de servico ocioso nao diz nada

# O ajuste que marca "o nivel base veio do eixo de LATENCIA, nao do de erro". Constante, e nao
# texto repetido, porque a ENTREGA depende dele: ATENCAO de latencia vai ao Teams, ATENCAO de erro
# nao (ver alerts._avaliar_criticidade).
AJUSTE_LATENCIA = "eixo de latencia manda"


def nivel_latencia(desvio: float | None, reqs_h: float) -> tuple[str, str]:
    """Nivel pelo eixo de LATENCIA. Devolve (nivel, motivo).

    `desvio` = latencia da janela / mediana de 7 dias do MESMO servico. None = nao medido.

    POR QUE ESTE EIXO EXISTE: quase todos os incidentes que a regua de erro perdia eram lentidao
    pura -- taxa de erro igual ou ABAIXO do basal (as vezes com ZERO erro). Nao havia limiar de
    erro a ajustar: o servico estava lento e nao estava errando.
    """
    if desvio is None or reqs_h < LAT_REQ_MIN_H:
        return "INFO", ""
    if desvio >= LAT_ERRO:
        return "ERRO", "latencia %.0fx a mediana" % desvio
    if desvio >= LAT_ATENCAO:
        return "ATENCAO", "latencia %.1fx a mediana" % desvio
    return "INFO", ""


def classificar(nome: str, reqs_24h: int, erros_24h: int, basal: float, *,
                horas: float = 24.0, servicos_mesma_etapa: int = 1,
                producao: bool = True, fechado: bool = False,
                negocio_pct: float | None = None, recorrencia: int = 0,
                latencia_desvio: float | None = None,
                basal_p95: float | None = None,
                so_infraestrutura: bool = False, escopo_ambiente: bool = False):
    """negocio_pct: variacao do funil vs mediana sazonal. None = NAO MEDIDO (nao ajusta).
    recorrencia: vezes que o par alerta+entidade abriu em 30d.
    latencia_desvio: latencia da janela / mediana de 7d do servico. None = nao medido.
    basal_p95: p95 das taxas horarias do servico (7d). None = usa os multiplos fixos.

    NAO HA MAIS o +1 "servico sustenta jornada" (o veredito em prosa do grafo). Saiu porque quase
    metade das faixas ERRO/CRITICO so existia por ele, e boa parte desses +1 citava jornada de
    TESTE. O unico incidente que ele salvava (uma lentidao de ~10x) volta pela entrega da ATENCAO
    de latencia, nao pelo +1. O parametro foi REMOVIDO, e nao deixado sem efeito: quem ainda
    passar `servico_critico` quebra alto, em vez de achar que o eixo existe."""
    taxa = erros_24h * 100.0 / reqs_24h if reqs_24h else 0.0
    nivel, regra = nivel_base(reqs_24h / horas, erros_24h / horas, taxa, basal,
                              reqs_24h, sustentado_1h=horas >= 1, basal_p95=basal_p95)
    # A guarda de amostra e TERMINAL: nenhum modificador se aplica. "Amostra insuficiente" nao
    # e severidade baixa, e AUSENCIA DE CONCLUSAO -- e nao se promove uma nao-conclusao.
    if regra == 0:
        return nivel, regra, taxa, ["amostra insuficiente (terminal)"]
    ajustes = []
    # O nivel base e o MAIOR entre os dois eixos. Nao e soma: um servico lento E errando nao e
    # duas vezes mais grave -- e grave pelo pior dos dois. E somar deixaria a latencia empurrar
    # um caso de erro trivial para CRITICO sem que nenhum dos dois sozinho justificasse.
    nlat, motivo = nivel_latencia(latencia_desvio, reqs_24h / horas)
    if NIVEIS.index(nlat) > NIVEIS.index(nivel):
        ajustes.append("%s (%s)" % (AJUSTE_LATENCIA, motivo))
        nivel = nlat
    elif motivo:
        ajustes.append("latencia tambem alta (%s)" % motivo)
    nivel, ajustes = _ajustar(nivel, ajustes, nome, negocio_pct=negocio_pct,
                              servicos_mesma_etapa=servicos_mesma_etapa,
                              so_infraestrutura=so_infraestrutura, escopo_ambiente=escopo_ambiente,
                              producao=producao, fechado=fechado, recorrencia=recorrencia)
    return nivel, regra, taxa, ajustes


def _ajustar(nivel: str, ajustes: list[str], nome: str, *, negocio_pct: float | None,
             servicos_mesma_etapa: int, so_infraestrutura: bool, escopo_ambiente: bool,
             producao: bool, fechado: bool, recorrencia: int) -> tuple[str, list[str]]:
    """Os MODIFICADORES da regua sobre um nivel base, e o teto cronico. Um so lugar para os dois
    caminhos -- o de volumetria (`classificar`) e o da razao do proprio alerta
    (`classificar_por_razao`) --, para que um ajuste novo nao valha num e esqueca o outro."""
    i = NIVEIS.index(nivel)
    # NEGOCIO pesa +2 porque nao e proxy de impacto: E o impacto. Ausencia de medicao (None)
    # nao ajusta -- vazio significa "nao sei", nao "sem impacto".
    if negocio_pct is not None:
        if negocio_pct <= QUEDA_CONF:
            i += 2
            ajustes.append("+2 negocio parou (%.0f%%)" % negocio_pct)
        elif negocio_pct <= QUEDA_PARC:
            i += 1
            ajustes.append("+1 negocio caiu (%.0f%%)" % negocio_pct)
        else:
            i -= 1
            ajustes.append("-1 negocio estavel (%.0f%%)" % negocio_pct)
    et = etapa_critica(nome)
    if et:
        i += 1
        ajustes.append("+1 etapa " + et)
    if servicos_mesma_etapa >= 3:
        i += 1
        ajustes.append("+1 multi-servico")
    # NATUREZA DA ENTIDADE -- o sinal mais forte que a validacao do eixo de etapa encontrou, e
    # ele nao e de etapa: quase todo alerta que virou incidente afetava alguma entidade SERVICE;
    # entre os que NAO viraram, uma fracao bem maior era so infraestrutura ou escopo ENVIRONMENT.
    #
    # Alerta que nao toca servico algum -- CPU de no, disco, teste sintetico, escopo de
    # ambiente -- quase nunca virou incidente. E universal: vem do tipo da entidade que o
    # proprio Dynatrace informa, sem depender de nome de servico nem de grafo ingerido.
    if so_infraestrutura:
        i -= 1
        ajustes.append("-1 so infraestrutura (nenhum servico afetado)")
    if escopo_ambiente:
        i -= 1
        ajustes.append("-1 escopo de ambiente")
    if not producao:
        i -= 1
        ajustes.append("-1 nao-prod")
    if fechado:
        i -= 1
        ajustes.append("-1 fechado")
    i = max(0, min(len(NIVEIS) - 1, i))
    nivel = NIVEIS[i]
    # TETO DE RECORRENCIA: cronico nao vira acionamento imediato. Escopado ao par
    # alerta+entidade -- por NOME, o teto zerava o CRITICO na pratica.
    # Queda de negocio confirmada VENCE o teto: prova direta > historico de repeticao.
    if nivel == "CRITICO" and recorrencia >= CRONICO and not (
            negocio_pct is not None and negocio_pct <= QUEDA_CONF):
        nivel = "ERRO"
        ajustes.append("teto cronico (%dx/30d)" % recorrencia)
    return nivel, ajustes


# EIXO DA RAZAO DO PROPRIO ALERTA -- para o "metric event" SEM volumetria.
#
# Custom alert do tipo `anomaly-detection.metric-events` nao traz DQL nem contagem de requisicoes,
# so a frase do Dynatrace "value of 3.33 % was above the baseline of 1.37 %". Sem volume, a regua
# devolvia None ("nao avaliada"), e o filtro do Teams deixava passar o card SEM faixa.
#
# Conferido antes de ligar, contra rotulos do ServiceNow: os metric events com essa frase quase
# nunca viraram incidente. Custom alert SEM numero no texto segue sem nivel, e segue chegando.
#
# Os limiares sao os do eixo de latencia (5x e 20x), NAO ajustados a estes dados: razao entre o que
# o alerta viu e a referencia que ele mesmo declara e o mesmo tipo de desvio que a latencia mede.
RAZAO_ERRO, RAZAO_ATENCAO = 20.0, 5.0


def nivel_razao(razao: float) -> tuple[str, int]:
    """Nivel base pela razao valor / referencia do proprio alerta. Regras 11 a 13."""
    if razao >= RAZAO_ERRO:
        return "ERRO", 11
    if razao >= RAZAO_ATENCAO:
        return "ATENCAO", 12
    return "INFO", 13


def classificar_por_razao(nome: str, valor: float, referencia: float, *, recorrencia: int = 0,
                          so_infraestrutura: bool = False, escopo_ambiente: bool = False,
                          producao: bool = True, fechado: bool = False):
    """Classifica um alerta SEM volumetria pela razao entre o valor e a referencia que ele declara
    (baseline ou limiar). Os modificadores sao os MESMOS da regua de volume (`_ajustar`) --
    inclusive o -1 de escopo de ambiente. O alerta de ambiente
    leva DOIS -1 (nenhum SERVICE e escopo de ambiente), como na regua de volume: mesmo 20x vira
    INFO, e nao vai ao Teams. Com SERVICE afetado, 20x e ERRO e chega com faixa.
    Devolve (nivel, regra, valor, ajustes) -- o mesmo formato de `classificar`."""
    if referencia <= 0:
        raise ValueError("referencia do alerta precisa ser > 0")
    razao = valor / referencia
    nivel, regra = nivel_razao(razao)
    nivel, ajustes = _ajustar(nivel, [], nome, negocio_pct=None, servicos_mesma_etapa=1,
                              so_infraestrutura=so_infraestrutura, escopo_ambiente=escopo_ambiente,
                              producao=producao, fechado=fechado, recorrencia=recorrencia)
    return nivel, regra, valor, ajustes



