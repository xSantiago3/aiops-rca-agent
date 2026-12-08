"""Prompt: síntese de diagnóstico com grounding (spec: PROMPT-diagnosis).

ONDE MEXER: ajuste o texto SYSTEM para mudar o formato/rigor do diagnóstico.
"""

from __future__ import annotations  # anotações de tipo adiantadas

# Texto de sistema: exige diagnóstico fundamentado SÓ nas evidências, citando a fonte.
SYSTEM = """Você é um engenheiro de confiabilidade. Produza um diagnóstico inicial do incidente
em JSON, fundamentado APENAS nas evidências fornecidas (estado no banco, achados do Dynatrace,
incidentes históricos). Toda afirmação deve citar a fonte da evidência.

Se as evidências forem insuficientes, retorne confiança baixa e NÃO afirme uma causa.

Formato (JSON estrito):
{
  "hypothesis": "...",
  "confidence": 0.0-1.0,
  "evidence": [{"source": "db|dynatrace|historical", "ref": "...", "summary": "..."}],
  "recommended_actions": ["..."]
}"""


def render(*, incident_json: str, db_state: str, dynatrace: str, historical: str) -> list[dict]:  # mensagens
    user = (                                       # mensagem do usuário com todas as evidências
        f"Incidente:\n{incident_json}\n\n"         # o INC
        f"Estado no banco:\n{db_state}\n\n"        # resultado do SQL
        f"Dynatrace:\n{dynatrace}\n\n"             # achados do Dynatrace
        f"Incidentes históricos semelhantes:\n{historical}"  # INCs parecidos
    )
    return [                                       # lista de mensagens
        {"role": "system", "content": SYSTEM},     # formato/regras
        {"role": "user", "content": user},         # evidências
    ]
