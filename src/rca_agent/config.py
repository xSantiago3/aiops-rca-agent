"""Configuração declarativa e plug-and-play (spec: CONFIG-loader).

Dois níveis, separados:
- Segredos  -> .env  (classe Settings).
- Estrutura -> config/*.yaml (datasources, catalog, rag), validados via Pydantic.

Onboard de nova base = editar config/*.yaml + .env, SEM tocar no código.
`get_config()` é o único ponto de acesso à configuração.

ONDE MEXER: para trocar banco/tabelas/RAG, edite os YAMLs em config/ — não este arquivo.
Só edite AQUI se precisar de um NOVO campo de configuração.
"""

from __future__ import annotations  # permite anotações de tipo adiantadas (Python 3.12)

import os  # para ler variáveis de ambiente (segredos como a DSN do banco)
from dataclasses import dataclass  # para o agregador AppConfig (container simples)
from functools import lru_cache  # para carregar a config uma única vez (cache)
from pathlib import Path  # para montar caminhos de arquivo de forma segura
from typing import Any, Literal, Optional  # tipos: qualquer valor / valores fixos / opcional

import yaml  # lê os arquivos .yaml de config/
from pydantic import BaseModel, Field, ValidationError, model_validator  # validação de dados
from pydantic_settings import BaseSettings, SettingsConfigDict  # lê segredos do .env


class ConfigError(Exception):  # erro específico de configuração
    """Erro de configuração — lançado cedo, com mensagem clara."""


# --------------------------------------------------------------------------- #
# Segredos (.env)
# --------------------------------------------------------------------------- #
# Multi-tenant: carrega `.env` (compartilhado entre clientes) + o arquivo do cliente apontado por
# ENV_FILE (ex.: ENV_FILE=meu-cliente.env). O último vence. Arquivos ausentes são ignorados.
# No cluster ninguém usa arquivo: as vars vêm do Secret (envFrom); isto vale só p/ rodar LOCAL.
_ENV_FILES = tuple(f for f in (".env", os.environ.get("ENV_FILE", "").strip()) if f)


class Settings(BaseSettings):  # todos os SEGREDOS/variáveis de ambiente ficam aqui
    model_config = SettingsConfigDict(  # configura como ler o(s) arquivo(s) de env
        env_file=_ENV_FILES,           # .env (compartilhado) + ENV_FILE (do cliente), nessa ordem
        env_file_encoding="utf-8",     # codificação do arquivo
        extra="ignore",                # ignora variáveis extras não declaradas (ex.: DB_DSN)
        case_sensitive=False,          # AZURE_OPENAI_ENDPOINT casa com azure_openai_endpoint
    )

    # Azure OpenAI (usado só quando o provider em llm.yaml for azure_openai)
    azure_openai_endpoint: str = ""            # URL do recurso Azure OpenAI
    azure_openai_api_key: str = ""             # chave de API
    openai_api_version: str = "2024-10-21"     # versão da API
    # Chaves dos demais providers são lidas pelo LangChain direto do ambiente
    # (OPENAI_API_KEY, ANTHROPIC_API_KEY, GOOGLE_API_KEY, AWS_*, etc.) — ver .env.example.
    # Azure AI Search (vector store padrão)
    azure_search_endpoint: str = ""            # URL do Azure AI Search
    azure_search_key: str = ""                 # chave do Azure AI Search
    # MCP ServiceNow
    servicenow_mcp_url: str = ""               # URL do MCP server do ServiceNow
    servicenow_instance: str = ""              # instância ServiceNow
    servicenow_auth_token: str = ""            # token de autenticação
    # MCP Dynatrace
    dynatrace_mcp_url: str = ""                # URL do MCP server do Dynatrace
    # URL do graph-api do Knowledge Graph IRMÃO (mesmo namespace). Quem preenche é o pipeline
    # de deploy do grafo, ao religar os serviços irmãos -- não quem configura o tenant.
    #
    # VAZIO É ESTADO VÁLIDO, não erro: o cliente pode não querer o grafo, ou deployá-lo
    # semanas depois. Vazio = o agente diagnostica sem contexto de código (tools/kbgraph.py).
    graph_api_url: str = ""
    # URL do grafo deste tenant que o NAVEGADOR de quem opera alcança (`https://.../grafo/<slug>`) --
    # onde ficam os botões de VOTO do card (/api/feedback). NÃO é o `graph_api_url`, que é o
    # endereço interno do cluster. Vazio = card sem botões de voto: link para rota que o usuário não
    # alcança é pior que botão nenhum. O pipeline monta de GRAPH_PUBLIC_BASE + slug.
    graph_public_url: str = ""
    # SELF-HEALING irmao (mesmo namespace). Quem preenche e o pipeline do RCA, descobrindo o
    # servico e pescando o token do Secret -- nao quem configura o tenant.
    #
    # Estes quatro campos precisam existir AQUI: variavel de ambiente que nenhum codigo le nao
    # da erro nenhum. Sem eles o pipeline injetava as variaveis, o self-healing subia, e
    # ninguem nunca o chamava.
    #
    # VAZIO E ESTADO VALIDO: o cliente pode nao ter o self-healing deployado.
    selfhealing_webhook_url: str = ""
    selfhealing_enabled: str = ""          # string porque vem do Secret como "true"/"false"
    selfhealing_auth_token: str = ""
    selfhealing_client_id: str = ""
    dynatrace_env_url: str = ""                # URL do ambiente Dynatrace
    dynatrace_api_token: str = ""              # token da API do Dynatrace -- DO CLIENTE, LEITURA
    # Credencial OAuth DO TIME (dt0s02.<id>.<segredo>), usada só na ENTREGA.
    #
    # Por que existem duas: `dynatrace_api_token` acima é do CLIENTE e serve para INVESTIGAR
    # (storage:*:read). Disparar o workflow de e-mail é ESCRITA (automation:workflows:run), e
    # pedir esse escopo a cada cliente é pedir o que não precisamos -- a credencial do time já o
    # tem. Ela também cria os workflows e o EdgeConnect, mas isso acontece no PIPELINE, em
    # tempo de deploy; aqui é só a entrega, em runtime.
    #
    # Vazio = a entrega usa o token do cliente (comportamento anterior). Não é erro: instância
    # cujo token do cliente tem `automation:workflows:run` continua funcionando sem isto.
    dt_client_secret: str = ""
    # Webhook inbound (Dynatrace Workflows -> app): segredo compartilhado enviado no header de auth.
    # Vazio = endpoint aceita sem checar (só p/ teste local). Preencha em produção.
    dt_webhook_token: str = ""
    # Nome do header de auth do webhook (multi-tenant): cada cliente usa um DISTINTO.
    # O VALOR conferido é o dt_webhook_token.
    # Default NEUTRO (descreve o REMETENTE, não o cliente): o produto é multi-cliente e um
    # default com nome de cliente vaza o primeiro cliente para todos os outros. No deploy o
    # valor vem sempre de WEBHOOK_HEADER (um por tenant, ex.: X-<Slug>-Token).
    webhook_header: str = "X-Dynatrace-Token"
    # GATE DE PERSISTÊNCIA (requisito do cliente): só acionar se o problem seguir aberto por N segundos.
    # O webhook chega quando o problem ABRE; esperamos N s e, ao acordar, o get_problem re-busca o status
    # atual — se já fechou (transitório), descartamos ANTES do LLM; se seguir ativo, diagnostica e entrega.
    # 0 = sem espera (comportamento antigo). Ex.: 600 = 10 min. Configurável por cliente.
    webhook_delay_seconds: int = 0
    # Entrega via workflow do Dynatrace (backend=dynatrace_workflow): id do workflow "Send email"
    # que o agente dispara com o card JSON. O Dynatrace envia o e-mail; o Power Automate posta no Teams.
    dt_email_workflow_id: str = ""
    # Tag de CLIENTE no assunto do e-mail (multi-tenant): permite que cada instância (uma por cliente)
    # tenha um gatilho distinto no Power Automate. Ex.: "[RCA]" -> assunto "[Dynatrace][RCA] ...".
    subject_tag: str = ""
    # CANAL do Teams de destino, em JSON: [{"team": "...", "channel": "19:...@thread.tacv2", "name": "..."}].
    # Produzido pelo pipeline de deploy a partir do link do canal e embutido no corpo do e-mail
    # por tools/teams.py, para o Power Automate ler o destino de lá.
    # Vazio = o fluxo do Power Automate decide o canal (comportamento anterior, preservado).
    #
    # O nome do campo tem sufixo `_json` de propósito: `alerts.teams_targets` (de alerts.yaml) é
    # uma lista de TeamsTarget e é OUTRA coisa. O validation_alias mantém a env como TEAMS_TARGETS,
    # que é o nome que o pipeline grava no Secret.
    teams_targets_json: str = Field(default="", validation_alias="TEAMS_TARGETS")
    # Comportamento / segurança
    confidence_threshold: float = 0.6          # confiança mínima para afirmar diagnóstico
    write_back_enabled: bool = True            # KILL-SWITCH: liga/desliga a escrita no ticket
    dry_run: bool = True                       # DRY-RUN: se True, NÃO escreve no ServiceNow — só mostra o que/onde escreveria
    canary_queue: str = ""                     # fila/subconjunto para rollout canário
    # Observabilidade
    langsmith_api_key: str = ""                # chave do LangSmith (traces)
    appinsights_connection_string: str = ""    # string de conexão do App Insights
    # Diretório das configs declarativas
    config_dir: str = "config"                 # onde estão os YAMLs (permite apontar para outro)


# --------------------------------------------------------------------------- #
# config/llm.yaml  (LLM configurável: chat + embeddings, QUALQUER provider)
# --------------------------------------------------------------------------- #
class ChatModelConfig(BaseModel):        # modelo de chat (raciocínio)
    provider: str                        # openai | azure_openai | anthropic | google_vertexai | google_genai | bedrock | ...
    model: str                           # id do modelo (para azure_openai, é o nome do DEPLOYMENT)
    temperature: float = 0.0             # criatividade (0 = determinístico)
    base_url_env: str = ""               # nome da var de env com o ENDPOINT (providers OpenAI-compatíveis)
    params: dict[str, Any] = Field(default_factory=dict)  # kwargs extras p/ o construtor do provider

    def base_url(self) -> str:           # resolve o endpoint a partir do .env (se configurado)
        return os.getenv(self.base_url_env, "") if self.base_url_env else ""


class EmbeddingModelConfig(BaseModel):   # modelo de embeddings (RAG)
    provider: str                        # openai | azure_openai | google_vertexai | bedrock | cohere | ...
    model: str                           # id do modelo (para azure_openai, é o nome do DEPLOYMENT)
    dimensions: Optional[int] = None     # dimensões do vetor (se o modelo permitir reduzir)
    base_url_env: str = ""               # nome da var de env com o ENDPOINT (providers OpenAI-compatíveis)
    params: dict[str, Any] = Field(default_factory=dict)  # kwargs extras

    def base_url(self) -> str:           # resolve o endpoint a partir do .env (se configurado)
        return os.getenv(self.base_url_env, "") if self.base_url_env else ""


class LlmConfig(BaseModel):              # o arquivo llm.yaml inteiro
    chat: ChatModelConfig                # config do modelo de chat (PRIMÁRIO)
    chat_fallback: Optional[ChatModelConfig] = None  # LLM RESERVA (failover): usado se o primário falhar
    embedding: EmbeddingModelConfig      # config do modelo de embeddings


# --------------------------------------------------------------------------- #
# config/mcp.yaml  (servidores MCP: ServiceNow, Dynatrace, ...)
# --------------------------------------------------------------------------- #
class McpServerConfig(BaseModel):        # configuração de UM servidor MCP
    transport: Literal["http", "sse", "stdio"] = "http"  # como conectar (http/sse = URL; stdio = comando)
    url_env: str = ""                    # nome da variável de env com a URL (http/sse)
    token_env: str = ""                  # nome da variável de env com o token (opcional)
    command: str = ""                    # comando a executar (transport=stdio)
    args: list[str] = Field(default_factory=list)  # argumentos do comando (stdio)
    tools: dict[str, str] = Field(default_factory=dict)  # mapa nome_lógico -> nome_real_da_tool

    def url(self) -> str:                # resolve a URL a partir do .env
        return os.getenv(self.url_env, "") if self.url_env else ""

    def token(self) -> str:              # resolve o token a partir do .env
        return os.getenv(self.token_env, "") if self.token_env else ""

    def tool(self, logical: str) -> str:  # traduz um nome lógico p/ o nome real da tool MCP
        name = self.tools.get(logical)   # busca no mapa
        if not name:                     # se não mapeado...
            raise ConfigError(f"Tool MCP '{logical}' não mapeada em mcp.yaml (seção tools).")
        return name                      # devolve o nome real


class McpConfig(BaseModel):              # o arquivo mcp.yaml inteiro
    servers: dict[str, McpServerConfig]  # ex.: {servicenow: ..., dynatrace: ...}


# --------------------------------------------------------------------------- #
# config/alerts.yaml  (FASE 1: Dynatrace -> Teams, MULTI-ALVO)
# --------------------------------------------------------------------------- #
class DynatraceSource(BaseModel):        # um ambiente Dynatrace
    name: str                            # nome lógico (usado no routing)
    env_url_env: str                     # var do .env com a URL do tenant
    token_env: str                       # var do .env com o token

    def url(self) -> str:                # resolve a URL do .env
        return os.getenv(self.env_url_env, "")

    def token(self) -> str:              # resolve o token do .env
        return os.getenv(self.token_env, "")


class TeamsTarget(BaseModel):            # um canal/grupo do Teams
    name: str                            # nome lógico (usado no routing)
    webhook_env: str                     # var do .env com a URL do webhook (Workflows)

    def webhook(self) -> str:            # resolve a URL do webhook do .env
        return os.getenv(self.webhook_env, "")


class RoutingRule(BaseModel):            # regra: para qual Teams vai cada alerta
    match: dict[str, Any] = Field(default_factory=dict)  # {} = default (casa com tudo)
    to: str                              # nome do teams_target destino


class IntakeConfig(BaseModel):           # como capturamos os alertas
    enable_push: bool = True             # webhook (Problem Notification)
    enable_polling: bool = True          # polling da API
    poll_interval_s: int = 120           # intervalo do polling


class FiltersConfig(BaseModel):          # filtros de alerta (vazio = todos)
    severities: list[str] = Field(default_factory=list)
    statuses: list[str] = Field(default_factory=lambda: ["OPEN"])
    management_zones: list[str] = Field(default_factory=list)
    # Status que NÃO devem ser entregues (rede de segurança p/ latência: o problem pode fechar
    # entre o disparo e o processamento). Comparado com event.status do Davis (ACTIVE/CLOSED).
    skip_statuses: list[str] = Field(default_factory=lambda: ["CLOSED", "RESOLVED"])
    # Só entregar no Teams o que a RÉGUA de criticidade (criticidade.py) considera ENTREGÁVEL
    # (`Criticidade.entregavel`): CRITICO, ERRO e a ATENCAO do eixo de latência. Não avaliada
    # também passa. O resto continua diagnosticado e logado — só não acorda ninguém.
    #
    # `False` volta ao comportamento anterior (entrega tudo o que passa pelos outros gates).
    somente_acionavel: bool = True
    # O LLM só roda no que vai ao Teams: a régua sai ANTES dele (alerts._motivo_para_pular_llm).
    # Só vale com `somente_acionavel` ligado; com ele desligado, tudo é entregue e tudo é diagnosticado.
    llm_so_no_entregavel: bool = True


class DedupeConfig(BaseModel):           # store de dedupe / throttle diário
    backend: str = "sqlite"              # sqlite | memory
    path: str = ".state/dedupe.db"       # caminho do store local
    reprocess_on_state_change: bool = False
    daily_limit: int = 3                 # nº máx. de alertas por (serviço + tipo de erro) por dia
    # A chave do throttle inclui a CATEGORIA, então CPU saturado + lentidão + taxa de falha no
    # MESMO serviço na MESMA janela contam como três alertas e geram três diagnósticos — quando
    # são um incidente só. O próprio Davis já agrupa uma parte deles como "Multiple ... problems".
    # Default OFF de propósito: ligar MUDA o que chega no Teams, e isso é decisão de operação,
    # não de código. Ligar por tenant, depois de olhar o que seria agrupado.
    correlaciona_categorias: bool = False
    janela_incidente_min: int = 15        # minutos p/ considerar dois alertas o mesmo incidente


class DepthConfig(BaseModel):            # profundidade da coleta
    fetch_logs: bool = True              # logs de ERRO das entidades afetadas
    fetch_traces: bool = True            # spans/traces das entidades afetadas
    fetch_infra: bool = True             # saúde (golden signals de serviço / CPU-mem de host)
    fetch_changes: bool = True           # eventos de deploy/mudança na janela (best-effort)
    fetch_traces_detail: bool = True     # requisições que FALHARAM (trace.id/endpoint/status/downstream) — Passo 5
    fetch_exceptions: bool = True        # assinatura de exception agregada + stacktrace (Passos 3-4)
    fetch_baseline: bool = True          # comparativo dos últimos N dias por serviço (Passo 7)
    baseline_days: int = 7               # janela do baseline (dias)
    recurrence_days: int = 30            # janela p/ o VOLUME DE RECORRÊNCIA (quantas vezes o alerta já abriu)
    max_traces: int = 8                  # limite de requisições falhas coletadas (failing_requests)
    max_spans: int = 50                  # limite por coleta (logs/eventos/spans)
    window_padding_min: int = 15         # minutos antes/depois da janela do problem
    window_max_hours: int = 3            # teto da janela p/ problems FECHADOS (evita varredura enorme)
    lookback_days: int = 7               # janela do get_problem (era 30d fixo — encurta = mais rápido)
    context_char_budget: int = 32000     # tamanho máx. do contexto (JSON) enviado ao LLM
    escalate_on_low_confidence: bool = True   # kill-switch da investigação escalonada (tool-use dirigido)
    escalate_confidence_threshold: float = 0.5  # abaixo disso (ou sinais-chave vazios) dispara a rodada extra
    escalate_max_tool_calls: int = 5     # teto GLOBAL de tool-calls no escalonamento (somado entre as rodadas)
    escalate_max_rounds: int = 2         # máx. de rodadas de escalonamento (bounded: early-stop se não melhora)
    deploy_window_hours: int = 168       # deploy: quão atrás buscar o ÚLTIMO deploy DO SERVIÇO afetado (7d; era 48h e zerava)
    deploy_proximity_hours: float = 2.0  # deploy: se subiu ATÉ N h antes do problem, marca ⚠️ (sinal causal)


class TeamsMsgConfig(BaseModel):         # entrega + estilo da mensagem
    backend: str = "webhook"             # webhook | file | email  (troca a entrega por config)
    outbox_dir: str = ".state/teams_outbox"  # pasta de saída quando backend=file
    language: str = "pt-BR"
    card_style: str = "full"             # full | compact
    tz_offset_hours: int = -3            # fuso p/ exibir horários (Dynatrace é UTC; São Paulo/BRT = -3)


class EmailConfig(BaseModel):            # entrega por e-mail (SMTP) — backend=email
    host: str = ""                       # servidor SMTP (ex.: smtp.office365.com ou relay interno)
    port: int = 587                      # 587=STARTTLS, 465=SSL, 25=relay interno
    starttls: bool = True                # usa STARTTLS (porta 587)
    use_ssl: bool = False                # True para SSL direto (porta 465)
    from_addr: str = ""                  # remetente
    to: list[str] = Field(default_factory=list)  # destinatários (pode incluir o e-mail do canal do Teams)
    subject_prefix: str = "[Dynatrace]"  # prefixo do assunto
    username_env: str = "SMTP_USERNAME"  # var do .env com o usuário (vazio = relay sem auth)
    password_env: str = "SMTP_PASSWORD"  # var do .env com a senha

    def username(self) -> str:
        return os.getenv(self.username_env, "") if self.username_env else ""

    def password(self) -> str:
        return os.getenv(self.password_env, "") if self.password_env else ""


class AlertsConfig(BaseModel):           # o arquivo alerts.yaml inteiro
    dynatrace_sources: list[DynatraceSource]
    teams_targets: list[TeamsTarget]
    routing: list[RoutingRule] = Field(default_factory=list)
    intake: IntakeConfig = Field(default_factory=IntakeConfig)
    filters: FiltersConfig = Field(default_factory=FiltersConfig)
    dedupe: DedupeConfig = Field(default_factory=DedupeConfig)
    depth: DepthConfig = Field(default_factory=DepthConfig)
    teams: TeamsMsgConfig = Field(default_factory=TeamsMsgConfig)
    email: EmailConfig = Field(default_factory=EmailConfig)

    def get_teams_target(self, name: str) -> TeamsTarget:  # acha um destino Teams pelo nome
        for t in self.teams_targets:
            if t.name == name:
                return t
        raise ConfigError(f"Teams target '{name}' não encontrado em alerts.yaml.")

    def route(self, attrs: dict[str, Any]) -> TeamsTarget:  # decide o Teams destino do alerta
        for rule in self.routing:                            # primeira regra que casar vence
            if all(attrs.get(k) == v for k, v in rule.match.items()):  # {} casa sempre
                return self.get_teams_target(rule.to)
        if self.teams_targets:                               # sem regra: usa o primeiro destino
            return self.teams_targets[0]
        raise ConfigError("Nenhum teams_target configurado em alerts.yaml.")


# --------------------------------------------------------------------------- #
# config/datasources.yaml
# --------------------------------------------------------------------------- #
class Datasource(BaseModel):          # representa UMA fonte de dados (um banco)
    name: str                         # nome lógico (usado no catalog e nas skills)
    type: Literal["postgres", "sqlserver", "oracle", "mysql"]  # tipo do banco (só estes)
    dsn_env: str                      # nome da variável de ambiente que guarda a DSN (segredo)
    read_only: bool = True            # trava de segurança: só leitura
    allowed_schemas: list[str] = Field(default_factory=list)  # schemas permitidos no SQL
    row_limit: int = 1000             # limite máximo de linhas por consulta
    timeout_s: int = 15               # timeout de execução em segundos

    def resolve_dsn(self) -> str:     # devolve a DSN real, lendo do ambiente
        """Resolve a DSN a partir da variável de ambiente (segredo)."""
        dsn = os.getenv(self.dsn_env)  # busca o valor da variável (ex.: DB_DSN)
        if not dsn:                    # se não estiver definida...
            raise ConfigError(         # ...falha com mensagem clara
                f"Datasource '{self.name}': variável de ambiente '{self.dsn_env}' não definida."
            )
        return dsn                     # retorna a DSN encontrada


class DatasourcesConfig(BaseModel):    # o arquivo datasources.yaml inteiro
    datasources: list[Datasource]      # lista de fontes de dados


# --------------------------------------------------------------------------- #
# config/catalog.yaml
# --------------------------------------------------------------------------- #
class Column(BaseModel):        # uma coluna de uma tabela
    name: str                   # nome da coluna
    type: str                   # tipo (ex.: int, varchar, datetime)
    key: bool = False           # é chave (identificador)?
    pii: bool = False           # é dado pessoal/sensível? (será mascarado)
    description: str = ""        # descrição usada pelo RAG e pelo text-to-SQL


class Table(BaseModel):                          # uma tabela do catálogo
    model_config = {"populate_by_name": True}    # aceita a chave "schema" do YAML (via alias)

    datasource: str                              # a qual datasource pertence
    schema_: str = Field(alias="schema")         # schema; alias porque "schema" é reservado no Python
    name: str                                    # nome da tabela
    description: str = ""                          # descrição da tabela (ajuda o RAG)
    searchable: bool = False                     # entra no índice RAG de seleção de tabelas?
    columns: list[Column] = Field(default_factory=list)  # colunas da tabela


class CatalogConfig(BaseModel):   # o arquivo catalog.yaml inteiro
    tables: list[Table]           # lista de tabelas


# --------------------------------------------------------------------------- #
# config/rag.yaml
# --------------------------------------------------------------------------- #
class VectorStoreConfig(BaseModel):      # onde os vetores ficam guardados
    backend: Literal["azure_ai_search", "pgvector"] = "azure_ai_search"  # troque para mudar o store


class IndexConfig(BaseModel):            # um índice de busca vetorial (RAG)
    name: str                            # nome do índice
    source: str                          # de onde vêm os documentos (catalog, servicenow_resolved, ...)
    embedded_mode: Literal["precomputed", "compute_at_ingest"]  # já vem embedado ou embeda na ingestão?
    vector_field: str                    # nome do campo que guarda o vetor
    text_fields: list[str] = Field(default_factory=list)  # campos de texto a embedar (se compute_at_ingest)
    precomputed_vector_column: Optional[str] = None  # coluna com vetor pronto (se precomputed)

    @model_validator(mode="after")       # validação extra após montar o objeto
    def _check_mode(self) -> "IndexConfig":  # garante coerência do modo de embedding
        if self.embedded_mode == "precomputed" and not self.precomputed_vector_column:  # precomputed exige a coluna
            raise ValueError(
                f"index '{self.name}': embedded_mode=precomputed exige 'precomputed_vector_column'."
            )
        if self.embedded_mode == "compute_at_ingest" and not self.text_fields:  # ingest exige textos
            raise ValueError(
                f"index '{self.name}': embedded_mode=compute_at_ingest exige 'text_fields'."
            )
        return self                       # retorna o objeto validado


class RagConfig(BaseModel):              # o arquivo rag.yaml inteiro
    vector_store: VectorStoreConfig      # config do store de vetores
    indexes: list[IndexConfig]           # lista de índices


# --------------------------------------------------------------------------- #
# Agregador
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)          # container imutável com toda a config junta
class AppConfig:
    settings: Settings           # segredos do .env
    llm: LlmConfig               # llm.yaml (chat + embeddings)
    mcp: McpConfig               # mcp.yaml (servidores ServiceNow/Dynatrace/...)
    alerts: AlertsConfig         # alerts.yaml (Fase 1: Dynatrace -> Teams)
    datasources: DatasourcesConfig  # datasources.yaml
    catalog: CatalogConfig       # catalog.yaml
    rag: RagConfig               # rag.yaml

    def get_dynatrace_source(self, name: str) -> DynatraceSource:  # acha uma fonte Dynatrace
        for s in self.alerts.dynatrace_sources:
            if s.name == name:
                return s
        raise ConfigError(f"Dynatrace source '{name}' não encontrado em alerts.yaml.")

    def get_datasource(self, name: str) -> Datasource:  # acha um datasource pelo nome
        for ds in self.datasources.datasources:         # percorre a lista
            if ds.name == name:                          # se bater o nome...
                return ds                                # ...retorna
        raise ConfigError(f"Datasource '{name}' não encontrado em datasources.yaml.")  # senão, erro

    def get_mcp(self, name: str) -> McpServerConfig:    # acha a config de um servidor MCP
        srv = self.mcp.servers.get(name)                # busca pelo nome (servicenow/dynatrace/...)
        if srv is None:                                 # se não existir...
            raise ConfigError(f"Servidor MCP '{name}' não encontrado em mcp.yaml.")  # ...erro
        return srv                                      # devolve a config

    def searchable_tables(self) -> list[Table]:         # retorna só as tabelas marcadas para RAG
        return [t for t in self.catalog.tables if t.searchable]  # filtra searchable=true


def _load_dotenv_once() -> None:         # carrega o .env em os.environ (p/ os.getenv das referências)
    # Necessário porque os campos *_env (webhook_env, token_env, dsn_env, ...) são resolvidos
    # via os.getenv em runtime — e o pydantic-settings só popula a classe Settings, não o os.environ.
    try:
        from dotenv import load_dotenv   # python-dotenv
        load_dotenv()                    # lê o .env do cwd; NÃO sobrescreve variáveis já definidas
    except ImportError:                  # se a lib não estiver instalada, segue (usa só o ambiente real)
        pass


def _load_yaml(path: Path) -> dict:      # lê um arquivo YAML e devolve um dicionário
    if not path.exists():                # se o arquivo não existe...
        raise ConfigError(f"Arquivo de config não encontrado: {path}")  # ...erro claro
    with path.open("r", encoding="utf-8") as fh:  # abre o arquivo
        data = yaml.safe_load(fh)        # converte YAML -> dict (safe = seguro)
    if not isinstance(data, dict):       # o topo tem que ser um mapping
        raise ConfigError(f"Config inválida (esperado um mapping YAML): {path}")  # senão, erro
    return data                          # devolve o dicionário lido


def _modelo_por_env(bruto: dict) -> None:
    """LLM_MODEL / LLM_MODEL_FALLBACK vencem o `model` do llm.yaml (chat e reserva).

    POR QUE EXISTE: o nome do deployment é o único campo do llm.yaml que muda por
    AMBIENTE, não por decisão de arquitetura. Provider, temperatura, `reasoning_effort`,
    `max_completion_tokens` são escolhas do produto e continuam no YAML; o deployment é
    endereço, e endereço não se versiona junto com o código.

    O QUE ISTO EVITA: um llm.yaml com um deployment que não existe no gateway do ambiente.
    As duas chamadas -- a do primário e a do reserva -- voltam 404 DeploymentNotFound, o
    agente cai na heurística e entrega o card com "Confiança na causa: degradado (LLM
    indisponível)", enquanto o pipeline manda o nome certo em LLM_MODEL e nada no código lê
    essa variável: config morta de um lado, valor cravado do outro.

    Sem as variáveis, o YAML manda.
    """
    for chave, var in (("chat", "LLM_MODEL"), ("chat_fallback", "LLM_MODEL_FALLBACK")):
        valor = (os.getenv(var) or "").strip()
        bloco = bruto.get(chave)
        if valor and isinstance(bloco, dict):
            bloco["model"] = valor


@lru_cache(maxsize=1)                    # carrega/valida uma vez só e reaproveita (cache)
def get_config() -> AppConfig:
    """Carrega, valida e cacheia toda a configuração. Falha rápido em caso de erro."""
    _load_dotenv_once()                  # garante que o .env esteja em os.environ (referências *_env)
    settings = Settings()                # lê os segredos do .env
    cfg_dir = Path(settings.config_dir)  # pasta dos YAMLs (padrão: config/)
    try:                                 # tenta montar e validar cada YAML
        llm_bruto = _load_yaml(cfg_dir / "llm.yaml")                                 # lê o YAML
        _modelo_por_env(llm_bruto)                                                   # env vence o `model`
        llm = LlmConfig(**llm_bruto)                                                 # valida LLM (chat+embed)
        mcp = McpConfig(**_load_yaml(cfg_dir / "mcp.yaml"))                          # valida servidores MCP
        alerts = AlertsConfig(**_load_yaml(cfg_dir / "alerts.yaml"))                 # valida alertas (Fase 1)
        datasources = DatasourcesConfig(**_load_yaml(cfg_dir / "datasources.yaml"))  # valida datasources
        catalog = CatalogConfig(**_load_yaml(cfg_dir / "catalog.yaml"))              # valida catálogo
        rag = RagConfig(**_load_yaml(cfg_dir / "rag.yaml"))                          # valida RAG
    except ValidationError as exc:       # se algum YAML estiver fora do formato...
        raise ConfigError(f"Configuração declarativa inválida:\n{exc}") from exc     # ...erro claro

    # Validação cruzada: toda tabela do catálogo aponta para um datasource que existe.
    ds_names = {d.name for d in datasources.datasources}  # nomes de datasources válidos
    for tbl in catalog.tables:           # percorre as tabelas do catálogo
        if tbl.datasource not in ds_names:  # se apontar para datasource inexistente...
            raise ConfigError(           # ...erro claro
                f"Tabela '{tbl.name}': datasource '{tbl.datasource}' não existe em datasources.yaml."
            )

    return AppConfig(settings=settings, llm=llm, mcp=mcp, alerts=alerts,
                     datasources=datasources, catalog=catalog, rag=rag)  # ok
