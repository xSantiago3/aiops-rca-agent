# test_alerts_main.py
import types

from rca_agent import alerts
from rca_agent.models import AlertResult, Diagnosis


class TestMainList:
    def test_lista_problems(self, monkeypatch, capsys):
        # --list imprime os problems recentes
        monkeypatch.setattr(alerts, "setup_observability", lambda: None)
        monkeypatch.setattr(
            alerts.dynatrace_api, "list_problems",
            lambda hours, limit: [{"display_id": "P-1", "event.category": "ERROR",
                                   "event.status": "OPEN", "event.start": "t", "event.name": "n"}],
        )
        monkeypatch.setattr("sys.argv", ["prog", "--list"])
        alerts.main()
        assert "P-1" in capsys.readouterr().out


class TestMainProblem:
    def test_nao_encontrado(self, monkeypatch, capsys):
        # --problem inexistente informa que não achou
        monkeypatch.setattr(alerts, "setup_observability", lambda: None)
        monkeypatch.setattr(alerts.dynatrace_api, "get_problem", lambda pid: None)
        monkeypatch.setattr("sys.argv", ["prog", "--problem", "P-x"])
        alerts.main()
        assert "não encontrado" in capsys.readouterr().out

    def test_encontrado_diagnostica_e_entrega(self, monkeypatch, capsys):
        # --problem encontrado: diagnostica e entrega (dry-run)
        monkeypatch.setattr(alerts, "setup_observability", lambda: None)
        monkeypatch.setattr(alerts.dynatrace_api, "get_problem", lambda pid: {"display_id": "P-1"})
        monkeypatch.setattr(alerts, "diagnose", lambda rec, **kw: Diagnosis(hypothesis="h", confidence=0.9))
        monkeypatch.setattr(
            alerts.teams, "send",
            lambda target, problem, diagnosis, dry_run: AlertResult(
                problem_id="P-1", diagnosis=diagnosis, teams_target=target, sent=False, dry_run=True),
        )
        monkeypatch.setattr(
            alerts, "get_config",
            lambda: types.SimpleNamespace(
                alerts=types.SimpleNamespace(route=lambda attrs: types.SimpleNamespace(name="sre")),
                settings=types.SimpleNamespace(dynatrace_env_url=""),
            ),
        )
        monkeypatch.setattr("sys.argv", ["prog", "--problem", "P-1"])
        alerts.main()
        assert "P-1" in capsys.readouterr().out


class TestMainHelp:
    def test_sem_args_mostra_help(self, monkeypatch, capsys):
        # sem flags, main imprime a ajuda
        monkeypatch.setattr(alerts, "setup_observability", lambda: None)
        monkeypatch.setattr("sys.argv", ["prog"])
        alerts.main()
        assert "usage" in capsys.readouterr().out.lower()
