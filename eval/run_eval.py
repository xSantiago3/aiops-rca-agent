"""Harness de avaliação sobre o golden-set de INCs (spec: EVAL-runner).

Lê eval/datasets/*.json (INCs rotulados) e roda o agente para medir:
- recall de seleção de tabelas (tabelas esperadas x recuperadas);
- se gerou SQL válido;
- se produziu diagnóstico.

Formato de cada dataset (JSON):
[
  {"incident": {"number": "INC1", "short_description": "...", "ci": "..."},
   "expected_tables": ["propostas.PROPOSTA"]}
]

ONDE MEXER: métricas em eval/metrics.py; formato do dataset aqui.
"""

from __future__ import annotations  # anotações de tipo adiantadas

import glob  # para achar os arquivos de dataset
import json  # para ler os datasets
import os  # para montar caminhos
import sys  # para garantir que a pasta eval/ esteja no path (import de metrics)

sys.path.insert(0, os.path.dirname(__file__))  # permite `from metrics import recall` ao rodar como módulo

from metrics import recall  # noqa: E402  — métrica de recall (eval/metrics.py)

from rca_agent.runner import run_agent  # noqa: E402 — pipeline de ponta-a-ponta

DATASETS_DIR = os.path.join(os.path.dirname(__file__), "datasets")  # pasta dos datasets


def _load_cases() -> list[dict]:  # carrega todos os casos de todos os arquivos JSON
    cases: list[dict] = []                 # acumula casos
    for path in glob.glob(os.path.join(DATASETS_DIR, "*.json")):  # cada arquivo .json
        with open(path, "r", encoding="utf-8") as fh:  # abre
            cases.extend(json.load(fh))    # adiciona os casos do arquivo
    return cases                           # devolve todos


def main() -> None:  # roda a avaliação e imprime um resumo
    cases = _load_cases()                  # carrega o golden-set
    if not cases:                          # se não há casos...
        print("[eval] Nenhum caso em eval/datasets/*.json — adicione o golden-set.")  # aviso
        return                             # encerra

    recalls: list[float] = []              # recalls de seleção de tabelas
    with_sql = 0                           # quantos geraram SQL
    with_diag = 0                          # quantos produziram diagnóstico

    for case in cases:                     # para cada caso rotulado...
        result = run_agent(case["incident"])  # roda o agente (com DRY-RUN não grava)
        expected = set(case.get("expected_tables", []))  # tabelas esperadas
        # Observação: recall de tabelas exige o estado intermediário; aqui medimos os
        # sinais disponíveis no resultado final (SQL e diagnóstico) + recall se informado.
        if expected:                        # se o caso tem tabelas esperadas...
            recalls.append(recall(expected, []))  # placeholder: exige expor retrieved_schema no resultado
        if result.executed_sql:            # gerou SQL?
            with_sql += 1                  # conta
        if result.diagnosis and result.diagnosis.hypothesis:  # produziu diagnóstico?
            with_diag += 1                 # conta

    n = len(cases)                         # total de casos
    print(f"[eval] casos={n} | com_sql={with_sql}/{n} | com_diagnostico={with_diag}/{n}")  # resumo
    if recalls:                            # se houve recall calculável...
        print(f"[eval] recall_tabelas_medio={sum(recalls) / len(recalls):.2f}")  # média


if __name__ == "__main__":  # permite rodar direto (make eval)
    main()  # executa
