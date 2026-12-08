# test_kbgraph.py
"""O RCA consulta o grafo irmão por IDENTIDADE DE CÓDIGO, e degrada quando não há grafo.

Por que não por entidade do Dynatrace: o grafo não ingere nada do Dynatrace (requisito do
produto). A primeira versão deste módulo perguntava por `SERVICE-*` e voltava `{}` para
todo serviço -- `MATCH (n:Service) RETURN count(n)` no grafo respondia 0.
"""
import types

import pytest

from rca_agent.tools import kbgraph


def _cfg(url=""):
    return types.SimpleNamespace(settings=types.SimpleNamespace(graph_api_url=url))


class _Resp:
    def __init__(self, dados):
        self._d = dados
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False
    def read(self):
        import json
        return json.dumps(self._d).encode()


def _rotas(monkeypatch, mapa):
    """Serve respostas por rota e registra as URLs chamadas."""
    vistas = []

    def fake(url, timeout=None):
        vistas.append(url)
        for chave, dados in mapa.items():
            if chave in url:
                return _Resp(dados)
        return _Resp([])

    monkeypatch.setattr(kbgraph.urllib.request, "urlopen", fake)
    return vistas


class TestDesligado:
    def test_sem_url_nem_tenta(self, monkeypatch):
        monkeypatch.setattr(kbgraph, "get_config", lambda: _cfg(""))
        monkeypatch.setattr(kbgraph.urllib.request, "urlopen",
                            lambda *a, **k: pytest.fail("sem grafo nao se pergunta nada"))
        assert kbgraph.enabled() is False
        assert kbgraph.code_context(["com.x.Y.z"]) == {}
        assert kbgraph.pistas_do_contexto({"failure_signatures": [{"endpoint": "/a"}]}) == {}

    def test_barra_no_fim_nao_duplica(self, monkeypatch):
        monkeypatch.setattr(kbgraph, "get_config", lambda: _cfg("http://g/"))
        assert kbgraph.base_url() == "http://g"


class TestPorIdentidadeDeCodigo:
    def test_pergunta_por_funcao_e_endpoint(self, monkeypatch):
        monkeypatch.setattr(kbgraph, "get_config", lambda: _cfg("http://g"))
        vistas = _rotas(monkeypatch, {"code-for-failure": [{"id": "1", "name": "metodo", "fqcn": "com.x.Y"}]})
        out = kbgraph.code_context(["com.x.Y.metodo"], ["getList"], ["nome"])
        assert out["code_for_failure"] == [{"id": "1", "name": "metodo", "fqcn": "com.x.Y"}]
        # no grafo, Function.name e o METODO e Function.fqcn e a CLASSE: o FQCN inteiro nao
        # casa com nenhum dos dois -- por isso ele vai partido.
        assert any("code_function=metodo" in u and "classe=com.x.Y" in u for u in vistas)
        assert any("endpoint=getList" in u for u in vistas)
        assert not any("/api/search" in u for u in vistas), \
            "com achado por codigo, nao se cai na busca aproximada por nome"

    def test_dedup_por_id(self, monkeypatch):
        monkeypatch.setattr(kbgraph, "get_config", lambda: _cfg("http://g"))
        _rotas(monkeypatch, {"code-for-failure": [{"id": "1"}, {"id": "1"}, {"id": "2"}]})
        out = kbgraph.code_context(["a.B.c"], ["/x"])
        assert [n["id"] for n in out["code_for_failure"]] == ["1", "2"]

    def test_cai_para_nome_so_sem_achado_de_codigo(self, monkeypatch):
        monkeypatch.setattr(kbgraph, "get_config", lambda: _cfg("http://g"))
        vistas = _rotas(monkeypatch, {"/api/search": [{"id": "9", "name": "ShopApiController"}]})
        out = kbgraph.code_context(["a.B.c"], [], ["ShopApiController"])
        assert out == {"por_nome": [{"id": "9", "name": "ShopApiController"}]}
        assert any("q=ShopApiController" in u for u in vistas)

    def test_nada_casa_devolve_vazio(self, monkeypatch):
        monkeypatch.setattr(kbgraph, "get_config", lambda: _cfg("http://g"))
        _rotas(monkeypatch, {})
        assert kbgraph.code_context(["a.B.c"], ["/x"], ["nome"]) == {}

    def test_erro_de_rede_nao_escapa(self, monkeypatch):
        monkeypatch.setattr(kbgraph, "get_config", lambda: _cfg("http://g"))

        def explode(url, timeout=None):
            raise kbgraph.urllib.error.URLError("sem rota")

        monkeypatch.setattr(kbgraph.urllib.request, "urlopen", explode)
        assert kbgraph.code_context(["a.B.c"], ["/x"], ["n"]) == {}

    def test_json_invalido_nao_escapa(self, monkeypatch):
        monkeypatch.setattr(kbgraph, "get_config", lambda: _cfg("http://g"))

        class _Bad(_Resp):
            def read(self):
                return b"<html>"

        monkeypatch.setattr(kbgraph.urllib.request, "urlopen", lambda url, timeout=None: _Bad(None))
        assert kbgraph.code_context(["a.B.c"]) == {}

    def test_sem_pista_nao_chama(self, monkeypatch):
        monkeypatch.setattr(kbgraph, "get_config", lambda: _cfg("http://g"))
        monkeypatch.setattr(kbgraph.urllib.request, "urlopen",
                            lambda *a, **k: pytest.fail("sem pista nao ha o que perguntar"))
        assert kbgraph.code_context([], [], []) == {}


class TestPistasDoContexto:
    def test_endpoint_vai_e_a_excecao_de_failure_signatures_nao(self, monkeypatch):
        """`failure_signatures[].exception` e `"ClasseCurta: mensagem"` (dynatrace_api.py,
        fetch_failure_signatures): nao identifica codigo e nunca casou no grafo."""
        monkeypatch.setattr(kbgraph, "get_config", lambda: _cfg("http://g"))
        vistas = _rotas(monkeypatch, {"code-for-failure": [{"id": "1"}]})
        ctx = {"failure_signatures": [
            {"service": "s", "endpoint": "getList", "exception": "TimeoutException: Read timed out"},
            {"service": "s", "endpoint": "—", "exception": "—"},
        ]}
        out = kbgraph.pistas_do_contexto(ctx, ["ShopApiController"])
        assert out["code_for_failure"] == [{"id": "1"}]
        assert any("endpoint=getList" in u for u in vistas)
        assert not any("code_function=" in u for u in vistas), "mensagem de excecao nao e nome de funcao"
        assert not any("code_function=%E2%80%94" in u or "endpoint=%E2%80%94" in u for u in vistas), \
            "o travessao de 'sem dado' nao pode virar pergunta"

    def test_texto_livre_em_exceptions_so_entra_se_parecer_fqcn(self, monkeypatch):
        monkeypatch.setattr(kbgraph, "get_config", lambda: _cfg("http://g"))
        vistas = _rotas(monkeypatch, {"code-for-failure": [{"id": "1"}]})
        ctx = {"exceptions": ["com.x.Y.metodo", "falha ao conectar no banco de dados"]}
        kbgraph.pistas_do_contexto(ctx, [])
        assert any("code_function=metodo" in u and "classe=com.x.Y" in u for u in vistas)
        assert not any("banco" in u for u in vistas), "frase nao e nome de funcao"

    def test_contexto_sem_sinais_nao_pergunta(self, monkeypatch):
        monkeypatch.setattr(kbgraph, "get_config", lambda: _cfg("http://g"))
        monkeypatch.setattr(kbgraph.urllib.request, "urlopen",
                            lambda *a, **k: pytest.fail("sem sinais e sem nomes: nada a perguntar"))
        assert kbgraph.pistas_do_contexto({}, []) == {}


class TestIntegracaoComOsColetores:
    def test_kbgraph_conta_como_evidencia(self):
        from rca_agent import alerts
        assert "kbgraph" in alerts._EVIDENCE_SIGNALS

    def test_kbgraph_vai_para_o_payload_do_llm(self):
        from rca_agent import alerts
        assert "kbgraph" in alerts._CTX_PRIORITY, \
            "coletar e nao injetar seria repetir o defeito do GRAPH_API_URL que ninguem lia"


class TestPistasNoFormatoDeProducao:
    """As fixtures antigas usavam `exceptions` como lista de TEXTO FQCN -- formato que a producao
    nunca gera. O Grail devolve DICTS `{code.namespace, code.function, ...}`
    (`dynatrace_api.fetch_exceptions`), e o codigo antigo descartava todos, calado."""

    _EXC_GRAIL = [
        {"code.namespace": "com.example.app.query.services.ProposalService",
         "code.function": "listOrdersInCore", "http.response.status_code": 500, "count": 16},
        {"code.namespace": "com.example.app.query.services.ProposalService",
         "code.function": "listOrdersInCore", "http.response.status_code": 503, "count": 2},
        {"code.namespace": None, "code.function": "semClasse", "count": 1},
    ]

    def test_dict_do_grail_vira_classe_e_metodo(self, monkeypatch):
        monkeypatch.setattr(kbgraph, "get_config", lambda: _cfg("http://g"))
        vistas = _rotas(monkeypatch, {})
        kbgraph.pistas_do_contexto({"exceptions": self._EXC_GRAIL}, [])
        cff = [u for u in vistas if "code-for-failure" in u]
        assert len(cff) == 1, "o mesmo par em dois status nao vira duas perguntas; sem classe nao pergunta"
        assert "code_function=listOrdersInCore" in cff[0]
        assert "classe=com.example.app.query.services.ProposalService" in cff[0]

    def test_stacktrace_do_span_tambem_e_pista(self, monkeypatch):
        monkeypatch.setattr(kbgraph, "get_config", lambda: _cfg("http://g"))
        vistas = _rotas(monkeypatch, {})
        kbgraph.pistas_do_contexto({"stacktrace": {"code.namespace": "a.b.C", "code.function": "m",
                                                   "code.call_stack": "..."}}, [])
        assert any("code_function=m" in u and "classe=a.b.C" in u for u in vistas)

    def test_metodo_homonimo_de_OUTRA_classe_e_descartado(self, monkeypatch):
        """O graph-api antigo ignora `classe` e casa so pelo nome do metodo, em qualquer repo.
        Sem o filtro, o `execute` de outro servico viraria 'o codigo que falhou'."""
        monkeypatch.setattr(kbgraph, "get_config", lambda: _cfg("http://g"))
        _rotas(monkeypatch, {"code-for-failure": [
            {"id": "outro", "name": "execute", "fqcn": "br.outro.Repo"},
            {"id": "certo", "name": "execute", "fqcn": "com.x.Cmd", "file": "Cmd.java"},
        ]})
        out = kbgraph.code_context(["com.x.Cmd.execute"])
        assert [n["id"] for n in out["code_for_failure"]] == ["certo"]

    def test_candidatos_de_repos_diferentes_sao_marcados(self, monkeypatch):
        """O mesmo FQCN + metodo pode existir em varios forks. Sem a marca, o LLM cita o
        arquivo do fork errado como 'o codigo que falhou'. Os candidatos vem em ordem alfabetica."""
        monkeypatch.setattr(kbgraph, "get_config", lambda: _cfg("http://g"))
        _rotas(monkeypatch, {"code-for-failure": [
            {"id": "b", "name": "m", "fqcn": "com.x.S", "repo": "portal.catalog.bff.graphql.app"},
            {"id": "a", "name": "m", "fqcn": "com.x.S", "repo": "acme.cross.bff.graphql.app"},
        ]})
        out = kbgraph.code_context(["com.x.S.m"])
        assert out["code_for_failure_repos"] == ["acme.cross.bff.graphql.app",
                                                 "portal.catalog.bff.graphql.app"]

    def test_um_repo_so_nao_marca(self, monkeypatch):
        monkeypatch.setattr(kbgraph, "get_config", lambda: _cfg("http://g"))
        _rotas(monkeypatch, {"code-for-failure": [{"id": "a", "name": "m", "fqcn": "com.x.S", "repo": "r1"}]})
        assert "code_for_failure_repos" not in kbgraph.code_context(["com.x.S.m"])

    def test_para_na_primeira_falha_de_rede(self, monkeypatch):
        """Com o grafo fora, cada rota esperava os 6s inteiros, ate 8 em serie (~48s)."""
        monkeypatch.setattr(kbgraph, "get_config", lambda: _cfg("http://g"))
        chamadas = []

        def fora(url, timeout=None):
            chamadas.append(url)
            raise kbgraph.urllib.error.URLError("recusou")

        monkeypatch.setattr(kbgraph.urllib.request, "urlopen", fora)
        assert kbgraph.code_context(["a.B.c", "a.B.d"], ["/x", "/y"], ["n1", "n2"]) == {}
        assert len(chamadas) == 1


class TestGrafoComoEvidencia:
    def test_busca_aproximada_por_nome_NAO_conta_como_sinal(self):
        from rca_agent import alerts
        assert not alerts._tem_sinal({"kbgraph": {"por_nome": [{"id": "x"}]}}, "kbgraph")
        assert not alerts._tem_sinal({"kbgraph": {"grafo_tools": ["search"]}}, "kbgraph")

    def test_so_o_casamento_exato_conta(self):
        """A pergunta em prosa saiu; uma chave `pergunta_aberta` perdida nao pode voltar a valer sinal."""
        from rca_agent import alerts
        assert alerts._tem_sinal({"kbgraph": {"code_for_failure": [{"id": "1"}]}}, "kbgraph")
        assert not alerts._tem_sinal({"kbgraph": {"pergunta_aberta": "repo X"}}, "kbgraph")

    def test_profundidade_e_confianca_contam_igual(self):
        """As duas contavam sinal em lugares diferentes; uma regra so para as duas."""
        from rca_agent import alerts
        ctx = {"kbgraph": {"por_nome": [{"id": "x"}]}, "recurrence": {"n": 1}}
        assert alerts._evidence_depth(ctx).startswith("rasa (1 sinal)")
        assert alerts._calibrated_confidence(0.99, ctx) == 0.5

    def test_grafo_vem_antes_dos_sinais_crus_no_payload(self):
        from rca_agent import alerts
        p = alerts._CTX_PRIORITY
        assert p.index("kbgraph") < p.index("failing_requests") < p.index("spans")

    def test_chave_cortada_pelo_budget_e_logada(self, monkeypatch):
        from rca_agent import alerts
        linhas = []
        monkeypatch.setattr(alerts._log, "info", lambda msg, *a: linhas.append(msg % a))
        out = alerts._prioritized_payload({"problem": {"t": "x"}, "spans": ["s" * 500]}, 200)
        assert "spans" not in out
        assert any("rca.payload_cortado" in linha and "spans" in linha for linha in linhas)


class TestSemPerguntaEmProsa:
    """A pergunta aberta ao /api/chat saiu: centenas de milhares de tokens por alerta no grafo,
    resposta que nao chegava ao card, e o unico uso que virava decisao era o +1 da regua -- que
    tambem saiu. O grafo segue entrando pelo casamento exato (fase 2)."""

    def _depth(self, monkeypatch):
        depth = types.SimpleNamespace(
            fetch_logs=False, fetch_traces=False, fetch_infra=False, fetch_changes=False,
            fetch_traces_detail=False, fetch_exceptions=False, fetch_baseline=False,
            baseline_days=7, max_traces=8, max_spans=10,
            window_padding_min=15, window_max_hours=3,
        )
        from rca_agent import alerts
        monkeypatch.setattr(alerts, "get_config",
                            lambda: types.SimpleNamespace(alerts=types.SimpleNamespace(depth=depth)))
        monkeypatch.setattr(kbgraph, "get_config", lambda: _cfg("http://g"))
        return alerts

    _REC = {"display_id": "P-1", "event.name": "Failure rate increase",
            "affected_entity_ids": ["SERVICE-1"], "affected_entity_names": ["sales-graphql-app"]}

    def test_enrich_nunca_chama_o_chat(self, monkeypatch):
        """Com o grafo LIGADO, nenhuma requisicao vai a /api/chat -- so as rotas exatas."""
        alerts = self._depth(monkeypatch)
        urls = []

        def falso(req, timeout=None):
            urls.append(getattr(req, "full_url", req))
            return _Resp([])

        monkeypatch.setattr(kbgraph.urllib.request, "urlopen", falso)
        alerts._enrich(self._REC)
        assert not [u for u in urls if "/api/chat" in u]

    def test_coleta_nao_tem_mais_kbgraph_chat(self, monkeypatch):
        alerts = self._depth(monkeypatch)
        monkeypatch.setattr(kbgraph, "pistas_do_contexto", lambda ctx, nomes: {})
        ctx = alerts._enrich(self._REC)
        assert "kbgraph_chat" not in ctx["coleta"]
        assert "kbgraph_chat" not in alerts._COLETORES_POSSIVEIS

    def test_fase_2_roda_com_o_grafo_ligado(self, monkeypatch):
        """O disjuntor da fase 2 vinha do status da pergunta aberta. Sem ela, a fase 2 roda sempre
        que ha grafo -- e ela mesma para na primeira falha de rede."""
        alerts = self._depth(monkeypatch)
        chamou = []
        monkeypatch.setattr(kbgraph, "pistas_do_contexto", lambda ctx, nomes: chamou.append(nomes) or {})
        alerts._enrich(self._REC)
        assert chamou == [["sales-graphql-app"]]

    def test_api_publica_do_chat_saiu(self):
        for nome in ("chat_context", "GrafoIndisponivel", "_PERGUNTA", "_ler_criticidade"):
            assert not hasattr(kbgraph, nome), nome

    def test_prompt_nao_fala_mais_da_resposta_em_prosa(self):
        import inspect
        from rca_agent import alerts
        assert "pergunta_aberta" not in inspect.getsource(alerts)


class TestDisjuntorDoGrafo:
    """Sem a pergunta em prosa, nada na fase 1 diz "o grafo esta fora". O disjuntor faz esse papel: uma
    falha de REDE com o grafo pausa todos os passos dele, neste alerta e nos seguintes, por 60 s."""

    def test_falha_de_rede_pausa_e_a_pausa_expira(self, monkeypatch):
        monkeypatch.setattr(kbgraph, "get_config", lambda: _cfg("http://g"))

        def cai(url, timeout=None):
            raise kbgraph.urllib.error.URLError("connection refused")

        monkeypatch.setattr(kbgraph.urllib.request, "urlopen", cai)
        agora = [1000.0]
        monkeypatch.setattr(kbgraph.time, "time", lambda: agora[0])
        assert kbgraph.disponivel()
        assert kbgraph._get("repos", {"_": "1"}) is kbgraph._FALHOU
        assert not kbgraph.disponivel(), "logo depois da falha: em pausa"
        agora[0] += kbgraph._PAUSA_S - 1
        assert not kbgraph.disponivel()
        agora[0] += 2
        assert kbgraph.disponivel(), "a pausa expira: a proxima chamada tenta de novo"

    def test_resposta_invalida_nao_pausa(self, monkeypatch):
        """O grafo RESPONDEU, so nao com JSON: nao esta fora."""
        monkeypatch.setattr(kbgraph, "get_config", lambda: _cfg("http://g"))

        class _Lixo:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return b"<html>nao e json"

        monkeypatch.setattr(kbgraph.urllib.request, "urlopen", lambda url, timeout=None: _Lixo())
        assert kbgraph._get("repos", {"_": "1"}) is None
        assert kbgraph.disponivel()

    def test_falha_de_rede_do_mcp_tambem_pausa_e_recusa_da_tool_nao(self, monkeypatch):
        from rca_agent.tools import kbgraph_mcp
        monkeypatch.setattr(kbgraph, "get_config", lambda: _cfg("http://graph-api.ns.svc.cluster.local"))
        monkeypatch.setattr(kbgraph_mcp, "base_url", lambda: "http://graph-api.ns.svc.cluster.local")

        def estoura(req, timeout=None):
            raise TimeoutError("read timed out")

        monkeypatch.setattr(kbgraph_mcp.urllib.request, "urlopen", estoura)
        with pytest.raises(kbgraph_mcp.GrafoIndisponivel):
            kbgraph_mcp.Sessao().chamar("repo_changes", repo="r")
        assert not kbgraph.disponivel()

    def test_sem_grafo_configurado_nao_e_fora(self, monkeypatch):
        """Sem URL o grafo nao existe -- nao e lacuna, e o card nao deve dizer "fora do ar"."""
        monkeypatch.setattr(kbgraph, "get_config", lambda: _cfg(""))
        kbgraph.marcar_fora()
        assert not kbgraph.disponivel() and not kbgraph.enabled()

    def test_uma_falha_no_alerta_poupa_os_passos_seguintes(self, monkeypatch):
        """A lista de repos cai por rede: o casamento exato e o MCP nem tentam neste mesmo alerta."""
        from rca_agent import alerts
        from rca_agent.tools import kbgraph_mcp
        t = TestSemPerguntaEmProsa()
        t._depth(monkeypatch)

        def cai(url, timeout=None):
            raise kbgraph.urllib.error.URLError("connection refused")

        monkeypatch.setattr(kbgraph.urllib.request, "urlopen", cai)
        monkeypatch.setattr(kbgraph, "_cache_repos", {"quando": 0.0, "nomes": []})
        monkeypatch.setattr(alerts, "_na_namespace_do_alerta", lambda d, ns, campo: d)
        monkeypatch.setattr(kbgraph, "pistas_do_contexto",
                            lambda *a, **k: pytest.fail("o grafo ja caiu neste alerta: nao pergunta de novo"))
        monkeypatch.setattr(kbgraph_mcp, "enabled", lambda: True)
        monkeypatch.setattr(alerts, "_grafo_estruturado", lambda repo: pytest.fail("nao abre sessao MCP"))
        assert kbgraph.repos_do_grafo() == []
        ctx = alerts._enrich(t._REC)
        assert ctx["coleta"]["grafo"] == "fora"

    def test_card_diz_que_o_grafo_esta_fora(self):
        from rca_agent import alerts
        assert alerts._build_lacunas({"coleta": {"grafo": "fora"}}) == "grafo de código (fora do ar)"
