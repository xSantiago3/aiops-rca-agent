"""Autoteste da regua: roda `criticidade.py` em casos de referencia e falha se um nivel divergir.

Existe para nao repetir o erro de afirmar um nivel sem executar a regra: a tabela de referencia
diz que o servico de assinatura fica em ERRO e que o 1/1 fica em INFO. Ou a regra produz isso, ou
a tabela esta errada.

A regra vive em criticidade.py -- aqui so o teste. Os nomes de servico sao sinteticos; os numeros
reproduzem a forma dos casos de producao (24h de spans de entrada).
"""
from criticidade import NIVEIS, classificar, etapa_critica, nivel_base  # noqa: F401
# basal tipico de um tenant = 0,16%; usado como basal onde o do proprio servico nao foi medido.
B = 0.16
CASOS = [
    # nome, reqs, erros, basal, nivel esperado pela tabela de referencia
    ("idp-documentos-app",                        1,       1,     B, "INFO"),
    ("core-doc-app",                              156,     156,   B, "ERRO"),
    # ERA "CRITICO", promovido pela etapa "Conclusao". Caiu para ERRO quando a validacao contra
    # os incidentes do ServiceNow REJEITOU aquela etapa: ela discriminava ao contrario.
    #
    # A TROCA: este caso -- servico de assinatura falhando em 100% das tentativas -- perde
    # um nivel. ERRO ainda notifica, entao nada foi silenciado. Antes de readicionar
    # "Conclusao", valide de novo contra incidentes rotulados.
    ("assinatura-digital-app",                    186,     186,   B, "ERRO"),
    ("api-de-topo:444",                           8589114, 9666,  0.11, "INFO"),
    ("auth-challenge-app",                        354,     104,   B, None),
    ("Service Adapter Web /loja",                 4852330, 31054, 0.64, "INFO"),
    # regressao dos dois defeitos que o teste achou:
    ("svc-pequeno-20-de-20",                      20,      20,    B, "ATENCAO"),
    ("svc-pequeno-19-de-19",                      19,      19,    B, "INFO"),
    ("auth-login-pagamento-com-3-reqs",           3,       3,     B, "INFO"),
    ("svc-topo-0.33-sobre-basal-0.11",            8589114, 28344, 0.11, "ERRO"),
    ("svc-topo-estavel-basal-0.64",               4852330, 31054, 0.64, "INFO"),
]

print("%-44s %9s %7s %8s  %-8s %-8s %s" % ("servico", "reqs", "taxa%", "regra", "nivel", "esperado", "ajustes"))
falhas = 0
for nome, reqs, erros, basal, esperado in CASOS:
    nivel, regra, taxa, aj = classificar(nome, reqs, erros, basal)
    ok = esperado is None or nivel == esperado
    if not ok:
        falhas += 1
    print("%-44s %9d %6.2f %8d  %-8s %-8s %s%s" % (
        nome[:44], reqs, taxa, regra, nivel, esperado or "-", ", ".join(aj) or "-",
        "" if ok else "   <<< DIVERGE"))

print()
print("=== R1 NA JANELA REAL: confere a REGRA, nao so o nivel ===")
# Nenhum caso acima exercitava a r1 (taxa >= 50% com >= 4000 req/h): mudar o limiar dela nao
# fazia este autoteste divergir. O incidente de referencia em r1 so cai nela com a janela REAL
# (~1h): no default de 24h ele ainda sai CRITICO, mas pela r2. Na borda, abaixo da r1 o caso
# continua CRITICO pela r2, entao o NIVEL nao distingue -- o numero da regra, sim.
R1 = [
    # rotulo,                            reqs,  erros,  basal, horas, nivel,     regra
    ("notificacoes falhando (1h)",       72000, 55493,  6.4,   1.0,   "CRITICO", 1),
    ("borda: 50,0% a 4000 req/h",        4000,  2000,   0.5,   1.0,   "CRITICO", 1),
    ("borda: 49,9% a 4000 req/h",        4000,  1996,   0.5,   1.0,   "CRITICO", 2),
    ("borda: 50,0% a 3999 req/h",        3999,  2000,   0.5,   1.0,   "CRITICO", 2),
]
for rot, reqs, erros, basal, horas, esperado, regra_esp in R1:
    nivel, regra, taxa, aj = classificar(rot, reqs, erros, basal, horas=horas)
    ok = nivel == esperado and regra == regra_esp
    if not ok:
        falhas += 1
    print("  %-34s -> %-8s r%-2d (esperado %-8s r%d)%s" % (
        rot, nivel, regra, esperado, regra_esp, "" if ok else "   <<< DIVERGE"))

print()
print("=== NEGOCIO: o mesmo erro, com e sem queda de funil ===")
for rot, kw in [("erro tecnico, negocio nao medido", {}),
                ("... negocio estavel (-6%)",        {"negocio_pct": -6.4}),
                ("... queda parcial (-35%)",         {"negocio_pct": -35.0}),
                ("... funil parou (-80%)",           {"negocio_pct": -80.0})]:
    n, r, t, aj = classificar("svc-generico", 100000, 600, 0.02, **kw)
    print("  %-34s -> %-8s (%s)" % (rot, n, ", ".join(aj) or "-"))

print()
print("=== RECORRENCIA: o teto, e a excecao que o vence ===")
for rot, kw in [("grave e pontual (1x/30d)",              {"recorrencia": 1}),
                ("grave e cronico (51x/30d)",             {"recorrencia": 51}),
                ("cronico MAS o funil parou (-80%)",      {"recorrencia": 51, "negocio_pct": -80.0}),
                ("cronico e negocio estavel",             {"recorrencia": 51, "negocio_pct": -5.0})]:
    n, r, t, aj = classificar("svc-generico", 8589114, 5153468, 0.11, **kw)
    print("  %-34s -> %-8s (%s)" % (rot, n, ", ".join(aj) or "-"))

print()
print("=== cenarios sinteticos: a regua reage a DESVIO, nao a valor absoluto ===")
CEN = [
    ("top-service estavel  (358k/h, 0.11%, basal 0.11%)", "svc-generico", 8589114, 9666, 0.11),
    ("top-service 3x basal (358k/h, 0.33%, basal 0.11%)", "svc-generico", 8589114, 28344, 0.11),
    ("top-service a 5%     (358k/h, 5.00%, basal 0.11%)", "svc-generico", 8589114, 429455, 0.11),
    ("top-service a 60%    (indisponibilidade)",          "svc-generico", 8589114, 5153468, 0.11),
    ("servico calmo 0.02% -> 0.6% (100k reqs)",           "svc-generico", 100000, 600, 0.02),
    ("servico ruidoso 0.64% fica em 0.64%",               "svc-generico", 4852330, 31054, 0.64),
]
for rotulo, nome, reqs, erros, basal in CEN:
    nivel, regra, taxa, _ = classificar(nome, reqs, erros, basal)
    print("  %-52s taxa=%6.2f%% regra=%d -> %s" % (rotulo, taxa, regra, nivel))

print()
print("=== o mesmo servico, com os modificadores ===")
for rot, kw in [("assinatura 186/186, producao", {}),
                ("... em homologacao",           {"producao": False}),
                ("... cronico (51x/30d)",        {"recorrencia": 51}),
                ("... 29x -- abaixo do teto",    {"recorrencia": 29}),
                ("... ja fechado",               {"fechado": True}),
                ("... 3 servicos da etapa",      {"servicos_mesma_etapa": 3})]:
    nivel, regra, taxa, aj = classificar("assinatura-digital-app", 186, 186, B, **kw)
    print("  %-30s -> %-8s (%s)" % (rot, nivel, ", ".join(aj)))

print()
print("=== EIXO DE LATENCIA: os casos que a regua de erro perdia ===")
# Casos no formato dos incidentes de lentidao: nos primeiros a taxa de erro esta IGUAL OU ABAIXO
# do basal -- so a latencia acusa.
LAT = [
    # incidente, reqs, erros, basal, desvio de latencia, nivel esperado
    ("lentidao geral, servico grande",      11902826, 214, 0.005, 45.8, "ERRO"),
    ("lentidao num backoffice",                18339, 129, 1.163, 24.4, "ERRO"),
    ("lentidao moderada, servico grande",   26420295, 840, 0.004,  9.2, "ATENCAO"),
    ("lentidao percebida, sem desvio",         25473,   0, 0.000,  1.1, "INFO"),
    ("erro pontual de API (P3)",               21843, 107, 0.352,  1.7, "INFO"),
]
for rot, reqs, erros, basal, desvio, esperado in LAT:
    nivel, regra, taxa, aj = classificar("svc-generico", reqs, erros, basal,
                                         latencia_desvio=desvio)
    ok = nivel == esperado
    if not ok:
        falhas += 1
    print("  %-36s desvio=%5.1fx -> %-8s (esperado %-8s)%s"
          % (rot[:36], desvio, nivel, esperado, "" if ok else "   <<< DIVERGE"))

print()
print("=== a guarda de volume do eixo de latencia ===")
for rot, reqs, desvio, esperado in [
        ("servico com trafego (5000 req/h)", 120000, 45.0, "ERRO"),
        ("servico OCIOSO (50 req/h)",          1200, 45.0, "INFO"),
]:
    nivel, regra, taxa, aj = classificar("svc-generico", reqs, 0, 0.001,
                                         latencia_desvio=desvio)
    ok = nivel == esperado
    if not ok:
        falhas += 1
    print("  %-36s -> %-8s (esperado %-8s)%s"
          % (rot, nivel, esperado, "" if ok else "   <<< DIVERGE"))

print()
print("=== o nivel base e o MAIOR dos dois eixos, nao a soma ===")
for rot, kw, esperado in [
        ("erro grave, latencia normal",  {"latencia_desvio": 1.2}, "ERRO"),
        ("erro grave + latencia grave",  {"latencia_desvio": 45.0}, "ERRO"),
        ("erro trivial, latencia grave", {"latencia_desvio": 45.0}, None),
]:
    if esperado is None:
        nivel, regra, taxa, aj = classificar("svc-generico", 120000, 1, 0.001, **kw)
        print("  %-36s -> %-8s (%s)" % (rot, nivel, ", ".join(aj)[:44]))
        continue
    nivel, regra, taxa, aj = classificar("svc-generico", 120000, 6000, 0.05, **kw)
    ok = nivel == esperado
    if not ok:
        falhas += 1
    print("  %-36s -> %-8s (esperado %-8s)%s" % (rot, nivel, esperado,
                                                 "" if ok else "   <<< DIVERGE"))

print()
print("=== basal_p95 (opt-in): ganha um lado e PERDE o outro, de proposito ===")
# Teste de MECANISMO, nao replay de incidente: o p95 substitui o multiplo FRACO, entao ele
# muda o veredito nos dois sentidos. Contra incidentes rotulados deu empate em acuracia; o
# ganho e portabilidade entre tenants.
#
# taxa 0,60% | basal 0,50% -> 1,2x o basal (abaixo de 1,5x, NAO aciona pelo multiplo)
#                          -> p95 0,45%    (acima, ACIONA pelo p95)   = GANHO
# taxa 0,90% | basal 0,50% -> 1,8x o basal (acima de 1,5x, ACIONA)
#                          -> p95 1,20%    (abaixo, NAO aciona)       = PERDA
CASOS_P95 = [
    ("ganha: acima do p95, abaixo de 1,5x basal", 1000000, 6000, 0.50, 0.45, "INFO", "ATENCAO"),
    ("perde: abaixo do p95, acima de 1,5x basal", 1000000, 9000, 0.50, 1.20, "ATENCAO", "INFO"),
]
for rot, reqs, erros, basal, p95, esp_sem, esp_com in CASOS_P95:
    n_sem = classificar("svc-generico", reqs, erros, basal)[0]
    n_com = classificar("svc-generico", reqs, erros, basal, basal_p95=p95)[0]
    ok = (n_sem == esp_sem) and (n_com == esp_com)
    if not ok:
        falhas += 1
    print("  %-44s sem p95: %-8s com p95: %-8s%s"
          % (rot[:44], n_sem, n_com,
             "" if ok else "   <<< DIVERGE (esperado %s / %s)" % (esp_sem, esp_com)))

print("=== desligado por padrao: sem basal_p95 o comportamento e o antigo ===")
a = classificar("svc-generico", 100000, 600, 0.02)
b = classificar("svc-generico", 100000, 600, 0.02, basal_p95=None)
ok = a[0] == b[0]
if not ok:
    falhas += 1
print("  sem argumento=%s  com None=%s%s" % (a[0], b[0], "" if ok else "   <<< DIVERGE"))

print()
print("=== taxa alta que E o basal do servico: aumento que nao aumentou ===")
# Um consumer Kafka com 113 erros em 113 requisicoes = 100%, e basal 7d = 100%. O alerta
# chama-se "Failure rate increase" e nao houve aumento nenhum. A regra 4 era a unica que concedia
# ERRO sem olhar o basal, entao esse consumer -- quebrado de forma permanente -- acionava toda vez
# que processasse 100 mensagens.
#
# A linha de basal 0,0 e a que importa mais: ela prova que a correcao nao apagou o caso
# oposto, o servico que NUNCA falha e passa a falhar tudo. Escrever a condicao reusando `d15`
# (que comeca com `basal > 0`) teria mandado justamente esse para INFO.
for rot, basal, esperado in [
        ("basal 0%: nunca falhava, agora 100%",   0.0,    "ERRO"),
        ("basal 0,0148%: tenant limpo",           0.0148, "ERRO"),
        ("basal 5%: servico ruidoso",             5.0,    "ERRO"),
        ("basal 66%: ainda e desvio (1,5x)",      66.0,   "ERRO"),
        ("basal 80%: quebrado, sem aumento",      80.0,   "INFO"),
        ("basal 100%: o consumer quebrado",      100.0,   "INFO"),
]:
    nivel, regra, taxa, aj = classificar("Apache Kafka Consumer (simulacao)", 113, 113,
                                         basal, horas=33 / 60, latencia_desvio=1.0,
                                         recorrencia=4)
    ok = nivel == esperado
    if not ok:
        falhas += 1
    print("  %-38s -> %-8s regra %-2d (esperado %-8s)%s" % (
        rot, nivel, regra, esperado, "" if ok else "   <<< DIVERGE"))
print()
print("=== o +1 do GRAFO (servico sustenta jornada) NAO existe mais ===")
# Saiu porque quase metade das faixas de producao so existia por ele, e boa parte dos +1 citava
# jornada de TESTE. O parametro foi removido de `classificar` -- passa-lo tem de QUEBRAR, para
# ninguem achar que o eixo ainda pesa.
try:
    classificar("svc-generico", 120000, 12000, 0.5, servico_critico=True)
    falhas += 1
    print("  classificar ainda aceita servico_critico   <<< DIVERGE")
except TypeError:
    print("  %-34s -> TypeError (removido)" % "classificar(servico_critico=True)")
print()
print("=== natureza da entidade: o sinal mais forte que a validacao de ETAPA achou ===")
# Alerta que nao toca servico algum, ou de escopo de ambiente, quase nunca virou incidente.
for rot, kw, esperado in [
        ("alerta em servico (normal)",        {}, "ERRO"),
        ("alerta SO de infraestrutura",       {"so_infraestrutura": True}, "ATENCAO"),
        ("alerta de escopo de ambiente",      {"escopo_ambiente": True}, "ATENCAO"),
        ("infra E escopo de ambiente",        {"so_infraestrutura": True, "escopo_ambiente": True}, "INFO"),
]:
    nivel, regra, taxa, aj = classificar("svc-generico", 120000, 6000, 0.05, **kw)
    ok = nivel == esperado
    if not ok:
        falhas += 1
    print("  %-34s -> %-8s (esperado %-8s)%s" % (rot, nivel, esperado,
                                                 "" if ok else "   <<< DIVERGE"))

print()
print("DIVERGENCIAS: %d" % falhas)
raise SystemExit(1 if falhas else 0)

