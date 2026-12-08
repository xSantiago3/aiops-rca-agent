# test_prompts.py
import pytest

from rca_agent.prompts import get_prompt


class TestGetPrompt:
    def test_retorna_modulo_conhecido(self):
        # get_prompt devolve o módulo registrado (com render)
        assert hasattr(get_prompt("diagnosis"), "render")

    def test_nome_desconhecido_levanta(self):
        # nome não registrado levanta KeyError
        with pytest.raises(KeyError):
            get_prompt("inexistente")


class TestRenders:
    def test_diagnosis_primeira_mensagem_system(self):
        # diagnosis.render começa com a mensagem de sistema
        msgs = get_prompt("diagnosis").render(
            incident_json="{}", db_state="{}", dynatrace="[]", historical="[]"
        )
        assert msgs[0]["role"] == "system"

    def test_entity_extraction_inclui_titulo(self):
        # entity_extraction.render inclui o título na mensagem do usuário
        msgs = get_prompt("entity_extraction").render(short_description="TITULO", description="D")
        assert "TITULO" in msgs[1]["content"]

    def test_text_to_sql_inclui_catalogo(self):
        # text_to_sql.render inclui o catálogo na mensagem do usuário
        msgs = get_prompt("text_to_sql").render(catalog_snippet="CATALOGO", entities_json="{}")
        assert "CATALOGO" in msgs[1]["content"]
