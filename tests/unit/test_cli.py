# test_cli.py
import types

from rca_agent import cli


class TestBuildIncident:
    def test_monta_do_arquivo_json(self, tmp_path):
        # _build_incident lê o incidente de um arquivo quando --json é informado
        arq = tmp_path / "inc.json"
        arq.write_text('{"number": "INC1"}', encoding="utf-8")
        args = types.SimpleNamespace(json=str(arq), number="", short="", desc="", category="", ci="")
        assert cli._build_incident(args)["number"] == "INC1"

    def test_monta_das_flags(self):
        # sem --json, monta o incidente a partir das flags
        args = types.SimpleNamespace(json="", number="INC2", short="t", desc="d", category="c", ci="svc")
        assert cli._build_incident(args)["number"] == "INC2"

    def test_flags_incluem_ci(self):
        # o campo ci é preenchido a partir da flag --ci
        args = types.SimpleNamespace(json="", number="INC2", short="t", desc="d", category="c", ci="svc")
        assert cli._build_incident(args)["ci"] == "svc"


class TestMain:
    def test_main_imprime_resultado(self, monkeypatch, capsys):
        # main monta o incidente, chama run_agent e imprime o resultado em JSON
        resultado = types.SimpleNamespace(model_dump_json=lambda indent=2: '{"ok": 1}')
        monkeypatch.setattr(cli, "run_agent", lambda incident: resultado)
        monkeypatch.setattr(cli, "setup_observability", lambda: None)
        monkeypatch.setattr("sys.argv", ["prog", "--number", "INC9"])
        cli.main()
        assert '{"ok": 1}' in capsys.readouterr().out
