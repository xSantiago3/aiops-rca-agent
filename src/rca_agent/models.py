"""Schemas Pydantic (contratos) — derivados das specs. spec: MODELS-core.

São os "formatos de dados" que trafegam entre as etapas. Cada classe descreve os campos
e seus tipos; o Pydantic valida automaticamente.

ONDE MEXER: adicione/renomeie campos aqui quando a informação que o agente manipula mudar.
"""

from __future__ import annotations  # anotações de tipo adiantadas

from datetime import datetime  # tipo de data/hora
from typing import Optional  # marca campos que podem ser nulos

from pydantic import BaseModel, Field  # base dos schemas e utilitário de campo


class IncidentContext(BaseModel):   # dados do incidente (INC) vindos do ServiceNow
    number: str                     # número do INC (ex.: INC0012345)
    short_description: str = ""      # título curto do incidente
    description: str = ""            # descrição completa
    category: str = ""              # categoria do INC
    ci: str = ""                    # configuration item / serviço afetado
    opened_at: Optional[datetime] = None  # data/hora de abertura (pode faltar)


class Entities(BaseModel):          # entidades extraídas do texto do INC
    proposta_numero: Optional[str] = None  # número da proposta citada
    contrato_numero: Optional[str] = None  # número do contrato citado
    produto: Optional[str] = None          # produto/sistema afetado
    janela_inicio: Optional[datetime] = None  # início da janela do problema
    janela_fim: Optional[datetime] = None     # fim da janela do problema
    error_signature: Optional[str] = None     # mensagem/código de erro


class RetrievedTable(BaseModel):    # tabela relevante retornada pelo RAG
    model_config = {"populate_by_name": True}  # aceita a chave "schema"

    datasource: str                 # datasource da tabela
    schema_: str = Field(alias="schema")  # schema (alias porque "schema" é reservado)
    name: str                       # nome da tabela
    score: float = 0.0              # relevância da busca (0..1)


class SqlPlan(BaseModel):           # o SQL gerado e seu status
    sql: str                        # texto do SQL
    tables: list[str] = Field(default_factory=list)  # tabelas usadas
    valid: bool = False             # passou nos guardrails?
    reason: str = ""                # motivo, se inválido


class QueryResult(BaseModel):       # resultado da execução do SQL
    columns: list[str] = Field(default_factory=list)  # nomes das colunas
    rows: list[dict] = Field(default_factory=list)     # linhas (lista de dicionários)
    truncated: bool = False         # foi cortado pelo row_limit?


class DynatraceFinding(BaseModel):  # um achado no Dynatrace
    kind: str                       # tipo: problem | log | event
    title: str                      # título/descrição curta
    detail: str = ""                # detalhe
    ts: Optional[datetime] = None   # quando ocorreu
    source_id: str = ""             # id da origem (rastreabilidade)


class SimilarIncident(BaseModel):   # um INC histórico parecido
    number: str                     # número do INC
    short_description: str = ""      # título
    resolution_notes: str = ""       # como foi resolvido
    score: float = 0.0              # similaridade (0..1)


class Evidence(BaseModel):          # uma evidência citada no diagnóstico
    source: str                     # de onde veio: db | dynatrace | historical
    ref: str                        # referência (id/linha/consulta)
    summary: str                    # resumo da evidência


class CausalStep(BaseModel):        # uma camada do drilldown de causa raiz (do sintoma ao fundo)
    camada: str                     # rótulo da camada: Sintoma | Serviço | Endpoint | Dependência | Mecanismo | Causa raiz | ...
    detalhe: str                    # explicação CONCRETA e fundamentada em dados desta camada


class Investigation(BaseModel):     # trilha DETERMINÍSTICA do drilldown — "como foi investigado"
    services: list[str] = Field(default_factory=list)    # serviços/entidades analisados (nome + id)
    trace_ids: list[str] = Field(default_factory=list)   # trace.ids das requisições falhas inspecionadas
    steps: list[str] = Field(default_factory=list)       # passo a passo do que foi coletado + o achado


class Criticidade(BaseModel):    # veredito da régua (rca_agent/criticidade.py)
    """Resultado da régua de criticidade para ESTE alerta. None no Diagnosis = NÃO AVALIADA
    (faltou métrica de requisição) — e o card, nesse caso, não mostra nada: inventar nível sem
    dado seria pior que o silêncio."""
    nivel: str                      # INFO | ATENCAO | ERRO | CRITICO
    regra: int                      # qual das 10 regras da régua decidiu (0..9)
    taxa: float = 0.0               # taxa de erro medida na janela, em %
    ajustes: list[str] = Field(default_factory=list)   # modificadores aplicados, p/ auditoria
    reqs: int = 0                   # o que a régua viu — para ninguém ter de adivinhar depois
    erros: int = 0
    basal: float = 0.0              # taxa de erro do serviço nos 7d anteriores, em %
    latencia_desvio: Optional[float] = None   # latência da janela / mediana 7d. None = não medida
    eixo_latencia: bool = False     # o nível base veio do eixo de LATÊNCIA (não do de erro)

    @property
    def acionavel(self) -> bool:
        """CRITICO e ERRO -- a FAIXA vermelha. Quase todo incidente aberto no ServiceNow que a régua
        cobre cai em ERRO, não em CRITICO -- marcar só CRITICO deixaria a maioria de fora."""
        return self.nivel in ("CRITICO", "ERRO")

    @property
    def entregavel(self) -> bool:
        """Vai ao Teams: o acionável e a ATENÇÃO que veio do eixo de LATÊNCIA (5x a 20x a mediana).

        A ATENÇÃO de latência é o que recupera os incidentes de lentidão que a régua deixava sem
        card, a um custo de poucos cards por dia. A ATENÇÃO do eixo de ERRO (regras 6 a 8) continua
        fora: entregar toda ATENÇÃO multiplicaria o volume pelo mesmo ganho."""
        return self.acionavel or (self.nivel == "ATENCAO" and self.eixo_latencia)


class Diagnosis(BaseModel):         # o diagnóstico final
    hypothesis: str                 # causa raiz em 1 linha (topline)
    confidence: float = 0.0         # CONFIANÇA NA CAUSA (0..1) — auto-declarada pelo LLM (quão certo do que afirmou)
    evidence_depth: str = ""        # PROFUNDIDADE DA EVIDÊNCIA — determinística (nº de sinais reais coletados)
    drilldown: list[CausalStep] = Field(default_factory=list)  # cadeia causal detalhada (sintoma -> causa raiz)
    investigation: Optional[Investigation] = None  # trilha de execução (services/trace.ids/passos) — determinística
    evidence: list[Evidence] = Field(default_factory=list)  # (legado/Fase 2) evidências que sustentam
    recommended_actions: list[str] = Field(default_factory=list)  # (legado/Fase 2) ações sugeridas
    metrics: dict[str, str] = Field(default_factory=dict)  # números p/ exibir (volume, falhas, latência, CPU...)
    exceptions: list[str] = Field(default_factory=list)  # exceções REAIS (span.events): "N× Tipo — mensagem"
    failure_signatures: list[dict] = Field(default_factory=list)  # correlação serviço·endpoint·código·exceção
    spans: list[str] = Field(default_factory=list)  # spans/traces que falharam (trace.id · endpoint · dur · downstream)
    deploys: list[str] = Field(default_factory=list)  # deploys recentes (workload → versão, ⚠️ se perto do alerta)
    recurrence_series: list[dict] = Field(default_factory=list)  # recorrência por dia [{day,count}] — p/ o gráfico
    deploy_impact: str = ""         # causalidade do deploy: regressão confirmada (erro/latência) depois vs D-1/D-7
    deploy_verdict: str = ""        # veredito p/ o card: deploy É/NÃO a causa (troca recente vs restart/estável há Nd)
    criticidade: Optional[Criticidade] = None  # veredito da régua; None = não avaliada
    # POR QUE a régua não avaliou, quando criticidade é None: sem_volumetria | coletor_falhou:<x> |
    # regua_falhou | regua_indisponivel. Sem isto, "não avaliada" juntava "não dá para medir" com
    # "a coleta caiu" -- e os dois pedem ações diferentes.
    criticidade_motivo: str = ""
    # COMO o diagnóstico foi obtido: llm | heuristica (LLM fora do ar) | pre_filtrado (a régua
    # decidiu antes que não vai ao Teams, e o LLM nem foi chamado). Vazio = montado fora do
    # diagnose_with_context (teste, fluxo do ServiceNow). Ver alerts._motivo_para_pular_llm.
    origem: str = ""
    business_impact: str = ""       # impacto no negócio (bizevents): queda de throughput vs mediana sazonal
    failure_payloads: list[str] = Field(default_factory=list)  # motivo da falha extraído do payload dos bizevents
    downstream: list[str] = Field(default_factory=list)  # destinos downstream das falhas (+ exceção real do callee)
    k8s_events: list[str] = Field(default_factory=list)  # eventos k8s de falha (crashloop/OOM/probe/scheduling)
    codigo: list[dict] = Field(default_factory=list)  # ONDE no código: {repo, classe, metodo, arquivo, linha, linha_fim, url, como}
    mudou: str = ""                 # 🧾 versão na namespace do alerta x commits recentes do repo
    impacto: str = ""               # 📣 quantos repos dependem deste no código (e os mais acoplados)
    quem: str = ""                  # 👥 autores humanos dos commits/PRs recentes
    passos: list[str] = Field(default_factory=list)  # 🛠 primeiros passos DETERMINÍSTICOS (comando pronto)
    lacunas: str = ""               # o que NÃO deu para ver (coletores em timeout / sem permissão / erro)


# Marcador de diagnóstico DEGRADADO (heurístico, sem LLM). Fica na hipótese e é o proxy que o gate de
# regressão usa p/ sinalizar "LLM indisponível em produção". Compartilhado por alerts.py e eval_rules.py.
HEURISTIC_MARKER = "diagnóstico automático degradado"


# --------------------------------------------------------------------------- #
# FASE 1 — Dynatrace -> Teams
# --------------------------------------------------------------------------- #
class AffectedEntity(BaseModel):    # entidade afetada pelo problem (servidor/serviço/processo)
    entity_id: str = ""             # id no Dynatrace
    name: str                       # nome exibido
    type: str = ""                  # HOST | SERVICE | PROCESS_GROUP | ...
    tags: list[str] = Field(default_factory=list)  # tags


class DynatraceProblem(BaseModel):  # um problem do Dynatrace (dados brutos coletados)
    problem_id: str                 # id do problem
    title: str                      # título
    severity: str = ""              # AVAILABILITY | ERROR | PERFORMANCE | RESOURCE | CUSTOM
    status: str = ""                # OPEN | RESOLVED
    impact: str = ""                # nível de impacto
    start_time: Optional[datetime] = None  # início
    end_time: Optional[datetime] = None    # fim (se resolvido)
    management_zones: list[str] = Field(default_factory=list)  # zonas de gestão
    root_cause: str = ""            # causa raiz (Davis)
    affected_entities: list[AffectedEntity] = Field(default_factory=list)  # servidores/serviços
    url: str = ""                   # link direto para o problem no Dynatrace


class AlertResult(BaseModel):       # resultado do processamento de um alerta
    problem_id: str                 # id do problem
    diagnosis: Diagnosis            # diagnóstico gerado
    teams_target: str = ""          # canal Teams destino (nome lógico)
    sent: bool = False              # foi enviado ao Teams?
    dry_run: bool = False           # foi apenas preview (não enviado)?


class WritePlan(BaseModel):         # descreve O QUE e ONDE seria/foi escrito no ServiceNow
    record_type: str                # tipo do registro: INC | CHG | PRB | RITM | ...
    number: str                     # número do registro (ex.: INC0012345)
    table: str                      # tabela ServiceNow alvo (ex.: incident, change_request)
    field: str                      # campo alvo (ex.: work_notes, comments)
    content: str                    # conteúdo que seria/foi escrito
    dry_run: bool = False           # foi apenas simulado (preview)?
    executed: bool = False          # foi realmente gravado no ServiceNow?
    skipped_reason: str = ""        # motivo, se não foi gravado (kill-switch, etc.)


class EnrichmentResult(BaseModel):  # o pacote final devolvido ao ticket
    incident_number: str            # número do INC
    diagnosis: Diagnosis            # o diagnóstico
    executed_sql: Optional[str] = None  # SQL efetivamente executado (rastreabilidade)
    write_plan: Optional[WritePlan] = None  # o que/onde foi (ou seria) escrito
    wrote_back: bool = False        # escreveu no ticket?
