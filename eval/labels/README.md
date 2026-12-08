# Ground-truth de acurácia (opcional)

O harness `eval/sidebyside.py` pontua a **acurácia** do diagnóstico: a hipótese/drilldown **citam a causa raiz
esperada?** O rótulo (ground-truth) vem, nesta ordem:

1. **Label manual** (este diretório): `eval/labels/<display_id>.json` com
   ```json
   { "root_cause": "core-checkout-app", "nota": "opcional: contexto do incidente resolvido" }
   ```
   Use quando você souber a causa raiz REAL de um incidente já resolvido (mais confiável que o Davis).

2. **RCA do Davis** (fallback automático): `root_cause_entity_name` do próprio problem. Serve de régua
   automática (concordância com a análise do Davis) quando não há label manual.

O relatório mostra `Acurácia vs RCA (Davis/label): M/N citam a causa apontada`. Rode
`python -m eval.sidebyside --hours 720 --per-name 1` (ao vivo) ou `--offline` (sobre snapshots) e acompanhe o
número ao longo do tempo — é a métrica p/ saber se o agente está ficando mais certeiro.

Arquivos `*.json` deste diretório são versionáveis (rótulos sanitizados, sem dado sensível).
