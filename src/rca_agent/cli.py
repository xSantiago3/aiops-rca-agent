"""CLI para rodar o agente localmente (spec: CLI-run).

Uso típico (com DRY_RUN=true no .env): mostra O QUE e ONDE escreveria, sem gravar.

    python -m rca_agent --number INC0012345 --short "erro na proposta" --ci PagamentosAPI
    python -m rca_agent --json caminho/para/incidente.json

ONDE MEXER: argumentos aceitos e o formato de saída.
"""

from __future__ import annotations  # anotações de tipo adiantadas

import argparse  # parser de argumentos de linha de comando
import json  # para ler o --json e imprimir a saída

from .observability import setup_observability  # liga logs (mostra o preview do dry-run)
from .runner import run_agent  # pipeline de ponta-a-ponta


def _build_incident(args: argparse.Namespace) -> dict:  # monta o dict do incidente a partir dos args
    if args.json:                       # se veio um arquivo JSON...
        with open(args.json, "r", encoding="utf-8") as fh:  # abre o arquivo
            return json.load(fh)        # ...usa o conteúdo como incidente
    return {                            # senão, monta a partir das flags
        "number": args.number,          # número (obrigatório)
        "short_description": args.short,  # título
        "description": args.desc,       # descrição
        "category": args.category,      # categoria
        "ci": args.ci,                  # serviço/CI
    }


def main() -> None:  # ponto de entrada da CLI
    parser = argparse.ArgumentParser(description="Roda o agente de enriquecimento para 1 registro.")  # CLI
    parser.add_argument("--number", default="", help="Número do registro (INC/CHG/PRB...)")  # número
    parser.add_argument("--short", default="", help="Short description")   # título
    parser.add_argument("--desc", default="", help="Descrição completa")   # descrição
    parser.add_argument("--category", default="", help="Categoria")        # categoria
    parser.add_argument("--ci", default="", help="Serviço/CI afetado")     # serviço
    parser.add_argument("--json", default="", help="Caminho de um JSON com o incidente")  # arquivo
    args = parser.parse_args()          # lê os argumentos

    setup_observability()               # liga o logging (o preview do dry-run sai no log)
    incident = _build_incident(args)    # monta o incidente
    result = run_agent(incident)        # roda o pipeline (com DRY-RUN, não grava)
    print(result.model_dump_json(indent=2))  # imprime o resultado (inclui write_plan)


if __name__ == "__main__":  # permite `python -m rca_agent.cli`
    main()  # executa
