# test_token_concorrente.py
"""Uma troca no SSO por credencial, mesmo com todos os coletores partindo juntos.

Pod recem-criado, cache de token vazio, uma dezena de coletores em paralelo, cada thread
trocando no SSO -- varias ficavam penduradas ate o socket de 60s morrer. Com o cache quente,
o mesmo alerta nao perdia nenhum coletor.
"""
import threading
import time

import pytest

from rca_agent.tools import dynatrace_api


@pytest.fixture(autouse=True)
def _limpa():
    dynatrace_api._bearer_cache_clear()
    yield
    dynatrace_api._bearer_cache_clear()


class TestUmaTrocaSo:
    CRED = "dt0s02.TIME.segredo"

    def test_dez_threads_uma_troca(self, monkeypatch):
        trocas = []

        def sso_lento(url, method="GET", headers=None, data=None):
            trocas.append(1)
            time.sleep(0.25)          # a janela em que as outras threads entrariam
            return 200, '{"access_token": "jwt", "expires_in": 3600}'

        monkeypatch.setattr(dynatrace_api, "_http", sso_lento)
        obtidos, erros = [], []

        def alvo():
            try:
                obtidos.append(dynatrace_api._bearer(self.CRED))
            except Exception as e:      # noqa: BLE001
                erros.append(e)

        ts = [threading.Thread(target=alvo) for _ in range(10)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(10)

        assert not erros, f"nenhuma thread pode falhar: {erros}"
        assert obtidos == ["jwt"] * 10, "todas recebem o mesmo token"
        assert len(trocas) == 1, \
            f"{len(trocas)} trocas no SSO -- a dupla checagem dentro da trava nao esta valendo"

    def test_credenciais_diferentes_trocam_separado(self, monkeypatch):
        trocas = []

        def sso(url, method="GET", headers=None, data=None):
            import urllib.parse as up
            trocas.append(up.parse_qs(data.decode())["client_id"][0])
            return 200, '{"access_token": "jwt", "expires_in": 3600}'

        monkeypatch.setattr(dynatrace_api, "_http", sso)
        dynatrace_api._bearer("dt0s02.UM.seg")
        dynatrace_api._bearer("dt0s02.DOIS.seg")
        assert sorted(trocas) == ["dt0s02.DOIS", "dt0s02.UM"], \
            "a trava e global, mas o cache e por credencial: duas credenciais = duas trocas"

    def test_platform_token_nao_toma_a_trava(self, monkeypatch):
        monkeypatch.setattr(dynatrace_api, "_http",
                            lambda *a, **k: pytest.fail("platform token nao passa pelo SSO"))
        assert dynatrace_api._bearer("dt0s16.ABC") == "dt0s16.ABC"


class TestTimeoutDizOnde:
    def test_mensagem_traz_metodo_e_rota(self, monkeypatch):
        def estoura(req, timeout=None):
            raise TimeoutError("The read operation timed out")

        monkeypatch.setattr(dynatrace_api.urllib.request, "urlopen", estoura)
        with pytest.raises(TimeoutError) as ei:
            dynatrace_api._http("https://x.dynatrace.com/platform/storage/query/v1/query:execute", "POST")
        msg = str(ei.value)
        assert "query:execute" in msg and "POST" in msg and "60s" in msg, \
            f"o log precisa dizer QUAL chamada morreu, veio: {msg}"
