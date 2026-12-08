# test_recipes.py — recipe adaptativo por event.name
from rca_agent import recipes


class TestSelectByName:
    def test_failure_rate_e_error_rate(self):
        # "Failure rate increase" cai no recipe error_rate
        assert recipes.select_recipe("Failure rate increase", "ERROR").key == "error_rate"

    def test_response_time_e_slowdown(self):
        # "Response time degradation" cai no recipe slowdown
        assert recipes.select_recipe("Response time degradation", "SLOWDOWN").key == "slowdown"

    def test_cpu_saturation_e_resource(self):
        # "CPU Saturation" cai no recipe resource
        assert recipes.select_recipe("CPU Saturation", "RESOURCE_CONTENTION").key == "resource"

    def test_failed_database_e_db(self):
        # "Failed database connects" casa 'db' ANTES de error_rate
        assert recipes.select_recipe("Failed database connects", "ERROR").key == "db"

    def test_timeout_custom_e_timeout(self):
        # "Timeout - Motor de Riscos" cai no recipe timeout
        assert recipes.select_recipe("Timeout - Motor de Riscos", "CUSTOM_ALERT").key == "timeout"

    def test_multiple_e_guarda_chuva(self):
        # "Multiple service problems" cai no recipe multiple
        assert recipes.select_recipe("Multiple service problems", "ERROR").key == "multiple"

    def test_backoff_e_restart(self):
        # "Backoff event" cai no recipe restart
        assert recipes.select_recipe("Backoff event", "ERROR").key == "restart"

    def test_acento_corrompido_casa_availability(self):
        # nome com acento corrompido ("N�o") ainda casa 'unknown host' -> availability
        assert recipes.select_recipe("Host N�o Encontrado - Unknown host Exception",
                                     "CUSTOM_ALERT").key == "availability"


class TestFallback:
    def test_nome_vazio_usa_categoria(self):
        # sem nome, cai no fallback por categoria
        assert recipes.select_recipe("", "SLOWDOWN").key == "cat_slowdown"

    def test_desconhecido_usa_default(self):
        # nome desconhecido + categoria desconhecida -> default
        assert recipes.select_recipe("xyz totalmente novo", "").key == "default"


class TestCollectors:
    def test_error_rate_inclui_stacktrace(self):
        # o recipe de erro coleta stacktrace
        assert recipes.select_recipe("Failure rate increase", "ERROR").wants(recipes.STACKTRACE)

    def test_resource_nao_coleta_failing_requests(self):
        # recurso não roda coletores de falha por span (economiza custo)
        assert not recipes.select_recipe("CPU Saturation", "RESOURCE_CONTENTION").wants(recipes.FAILING_REQUESTS)

    def test_focus_nao_vazio(self):
        # todo recipe traz uma ênfase (focus) p/ o prompt
        assert recipes.select_recipe("Failure rate increase", "ERROR").focus


class TestNomesNoFormatoDeProducao:
    """Nomes no formato que o Davis emite (o formato de `dt.davis.problems`), nao
    inventados por quem escreveu as regras.

    Os testes acima usam nomes escolhidos por quem escreveu as regras, o que valida a intencao e
    nao a realidade: um `event.name` que o Davis emite de verdade pode nao casar nenhuma regra e
    ninguem descobre. Estes casos cobrem os dois lados -- os tipos que ganharam regra nova e os
    que ja roteavam certo e nao podem ser roubados por elas.
    """

    # (event.name, event.category do Davis, recipe esperado)
    NOVOS = [
        ("[GraphQL] IP externo com alto volume: 203.0.113.34", "CUSTOM_ALERT", "volume_ip"),
        ("Lag replication - Acima de 900", "CUSTOM_ALERT", "replicacao"),
        ("Data Replication - COREDB CDC Slot - Failure", "CUSTOM_ALERT", "replicacao"),
        ("Erro 5xx Integracao externa - https://api-parceiro-mtls.example.com", "CUSTOM_ALERT",
         "externo_5xx"),
        ("Acumulo de mensagens no ServiceBus", "CUSTOM_ALERT", "fila"),
        ("Postgres com alto numero de locks core_pedido", "CUSTOM_ALERT", "locks"),
        ("GMUD REPROVADO | core-doc-app (loja)", "CUSTOM_ALERT", "gmud"),
    ]
    JA_ROTEAVAM = [
        ("Failure rate increase", "ERROR", "error_rate"),
        ("Response time degradation", "SLOWDOWN", "slowdown"),
        ("Container restarts", "ERROR", "restart"),
        ("Backoff event", "ERROR", "restart"),
        ("CPU Saturation", "RESOURCE_CONTENTION", "resource"),
        ("coreDNS - High CPU Utilization", "CUSTOM_ALERT", "resource"),
        ("Slow disk", "RESOURCE_CONTENTION", "resource"),
        ("Timeout - Motor de Riscos", "CUSTOM_ALERT", "timeout"),
        ("Multiple service problems", "ERROR", "multiple"),
        ("Browser monitor global outage", "AVAILABILITY", "availability"),
        ("Monitoring unavailable", "MONITORING_UNAVAILABLE", "availability"),
        ("Host Nao Encontrado - Unknown host Exception", "CUSTOM_ALERT", "availability"),
        ("erro de conexao com banco de dados", "CUSTOM_ALERT", "db"),
        ("Failed database connects", "ERROR", "db"),
        ("User action duration degradation", "ERROR", "slowdown"),
    ]

    def test_tipos_novos_saem_do_focus_generico(self):
        for nome, cat, esperado in self.NOVOS:
            assert recipes.select_recipe(nome, cat).key == esperado, nome

    def test_regras_novas_nao_roubam_o_que_ja_roteava(self):
        for nome, cat, esperado in self.JA_ROTEAVAM:
            assert recipes.select_recipe(nome, cat).key == esperado, nome

    def test_oom_kill_vai_para_restart_e_nao_para_resource(self):
        # casava "memory" e caia em `resource`, que nao coleta NADA extra. OOM derruba e
        # reinicia o container: restart coleta requisicoes falhas e foca em restart/deploy.
        r = recipes.select_recipe("Out-of-memory kills", "ERROR")
        assert r.key == "restart"
        assert r.wants(recipes.FAILING_REQUESTS)


class TestPrefixoCustomEhAditivo:
    def test_custom_com_regra_de_nome_mantem_a_instrucao_de_ler_a_descricao(self):
        # antes: a regra de nome vencia e a instrucao de ler o event.description era PERDIDA.
        r = recipes.select_recipe("Host Nao Encontrado - Unknown host Exception", "CUSTOM_ALERT")
        assert r.key == "availability"                      # o tipo de investigacao nao muda
        assert r.focus.startswith(recipes._PREFIXO_CUSTOM)  # mas a instrucao sobrevive
        assert "event.description" in r.focus

    def test_nao_custom_nao_ganha_prefixo(self):
        r = recipes.select_recipe("Failure rate increase", "ERROR")
        assert not r.focus.startswith(recipes._PREFIXO_CUSTOM)

    def test_chave_estavel_para_log_e_rastreio(self):
        # a chave alimenta log/rastreio; compor o focus nao pode renomear o tipo
        for nome in ("Timeout - Motor de Riscos", "erro de conexao com banco de dados"):
            assert "+" not in recipes.select_recipe(nome, "CUSTOM_ALERT").key


class TestOrdemDaTabelaNaoSombreia:
    """A tabela `_RULES` e primeira-que-casa-vence, com substring. Uma regra nova pode roubar o
    trafego de outra em silencio -- foi exatamente o que aconteceu com `Out-of-memory kills`, que
    casava "memory" e ia para `resource` (sem coletor nenhum) em vez de `restart`. Isto torna o
    sombreamento um TESTE VERMELHO em vez de um erro de rota invisivel.
    """

    # Um nome canonico por regra. Acrescentar regra SEM exemplo aqui quebra o primeiro teste
    # de proposito: exemplo e o que prova que a regra alcanca algo.
    CANONICOS = {
        "multiple": "Multiple service problems",
        "gmud": "GMUD REPROVADO | core-doc-app (loja)",
        "replicacao": "Lag replication - Acima de 900",
        "fila": "Acumulo de mensagens no ServiceBus",
        "locks": "Postgres com alto numero de locks core_pedido",
        "externo_5xx": "Erro 5xx Integracao externa - https://api.exemplo",
        "volume_ip": "[GraphQL] IP externo com alto volume: 10.0.0.1",
        "db": "Failed database connects",
        "timeout": "Timeout - Motor de Riscos",
        "restart": "Container restarts",
        "error_rate": "Failure rate increase",
        "slowdown": "Response time degradation",
        "resource": "CPU Saturation",
        "availability": "Browser monitor global outage",
    }

    def test_toda_regra_tem_exemplo_canonico(self):
        chaves = {rec.key for _, rec in recipes._RULES}
        assert chaves == set(self.CANONICOS), (
            "regra sem exemplo (ou exemplo orfao): %s" % (chaves ^ set(self.CANONICOS)))

    def test_nenhuma_regra_anterior_rouba_a_seguinte(self):
        for _, rec in recipes._RULES:
            nome = self.CANONICOS[rec.key]
            escolhido = recipes.select_recipe(nome, "")
            assert escolhido.key == rec.key, (
                "%r deveria cair em %r e caiu em %r -- sombreado por uma regra ANTERIOR"
                % (nome, rec.key, escolhido.key))


class TestBaselineNosTiposDeRecurso:
    """#1: `resource`/`availability`/`cat_monitoring` rodavam com `_NONE` -- reportavam o pico e
    nao tinham com o que comparar. baseline e query de METRICA, nao de span: custo baixo."""

    def test_resource_coleta_baseline(self):
        assert recipes.select_recipe("CPU Saturation", "RESOURCE_CONTENTION").wants(recipes.BASELINE)

    def test_availability_coleta_baseline(self):
        assert recipes.select_recipe("Browser monitor global outage", "AVAILABILITY").wants(recipes.BASELINE)

    def test_monitoring_coleta_baseline(self):
        assert recipes.select_recipe("", "MONITORING_UNAVAILABLE").wants(recipes.BASELINE)

    def test_resource_continua_sem_coletor_de_span(self):
        # o ganho nao pode virar coleta caras: span-based segue desligado p/ recurso
        r = recipes.select_recipe("CPU Saturation", "RESOURCE_CONTENTION")
        assert not r.wants(recipes.FAILING_REQUESTS)
        assert not r.wants(recipes.STACKTRACE)


class TestTetoDeColetaBasePorTipo:
    """#8: antes so os coletores EXTRAS eram escolhidos por tipo; os BASE seguiam o `depth`
    global. Um alerta de governanca pagava coleta de span completa sem ter o que ver."""

    def test_gmud_dispensa_span_e_breakdown(self):
        r = recipes.select_recipe("GMUD REPROVADO | core-doc-app", "CUSTOM_ALERT")
        assert r.key == "gmud"
        assert r.pula_base("spans")
        assert r.pula_base("span_breakdown")

    def test_tipo_de_runtime_nao_dispensa_nada(self):
        for nome, cat in (("Failure rate increase", "ERROR"),
                          ("Response time degradation", "SLOWDOWN"),
                          ("CPU Saturation", "RESOURCE_CONTENTION")):
            r = recipes.select_recipe(nome, cat)
            assert not r.pula_base("spans"), nome
            assert not r.pula_base("span_breakdown"), nome
