"""Recipes de investigação por `event.name` (spec: RECIPE-drilldown).

Cada tipo de alerta pede um drilldown diferente. Este módulo mapeia o `event.name` (normalizado por
substring, tolerante a acento corrompido/typo) para:
  - `collectors`: quais coletores EXTRAS (span-based) o `_enrich` deve rodar p/ este tipo;
  - `focus`: uma instrução curta injetada no prompt do diagnóstico p/ orientar as 7 camadas do drilldown.

É uma função PURA (sem I/O), fácil de testar. Fallback por `event.category` quando o nome não casa.

ONDE MEXER: a tabela `_RULES` (regra por nome) e `_BY_CATEGORY` (fallback por categoria).
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass, field, replace

# Nomes canônicos dos sinais/coletores (evita typo; espelham as chaves do context em alerts._enrich).
ERROR_LOGS = "error_logs"
EVENTS = "events"
SPANS = "spans"
SPAN_BREAKDOWN = "span_breakdown"
SERVICE_HEALTH = "service_health"
SERVICE_INFRA = "service_infra"
HOST_HEALTH = "host_health"
CHANGES = "changes"
FAILING_REQUESTS = "failing_requests"   # spans que falharam (Passo 5)
EXCEPTIONS = "exceptions"               # assinatura de falha agregada (Passo 3)
STACKTRACE = "stacktrace"               # code.call_stack (Passo 4)
EXCEPTION_EVENTS = "exception_events"   # exceções REAIS (span.events: type/message × contagem)
FAILURE_SIGNATURES = "failure_signatures"  # correlação serviço·endpoint·código·exceção
BASELINE = "baseline"                   # comparativo 7 dias (Passo 7)

# Coletores EXTRAS (span-based) que este módulo liga/desliga por tipo. Os coletores BASE
# (logs/eventos/spans/breakdown/health/infra/changes) seguem governados pelos toggles de depth.
EXTRA_COLLECTORS = frozenset({FAILING_REQUESTS, EXCEPTIONS, EXCEPTION_EVENTS, FAILURE_SIGNATURES,
                              STACKTRACE, BASELINE})


@dataclass(frozen=True)
class Recipe:
    """Plano de investigação de um tipo de alerta."""
    key: str                                  # id do recipe (p/ log/teste)
    collectors: frozenset[str] = field(default_factory=frozenset)  # coletores EXTRAS a rodar
    focus: str = ""                           # ênfase injetada no prompt (o "como" do drilldown)
    # Coletores BASE que este tipo NÃO deve rodar. Antes só os EXTRAS eram escolhidos por
    # tipo; os base seguiam o `depth` global, então um alerta de governança (GMUD), que não tem
    # sintoma de runtime nenhum, pagava coleta de span completa. Teto por tipo, não por ambiente.
    sem_base: frozenset[str] = field(default_factory=frozenset)

    def wants(self, signal: str) -> bool:
        return signal in self.collectors

    def pula_base(self, signal: str) -> bool:
        """True quando este tipo dispensa um coletor BASE (span, breakdown, log...)."""
        return signal in self.sem_base


# Conjuntos de coletores extras reaproveitados pelas regras.
_FULL_ERROR = frozenset({FAILING_REQUESTS, EXCEPTIONS, EXCEPTION_EVENTS, FAILURE_SIGNATURES,
                         STACKTRACE, BASELINE})
_SLOW = frozenset({FAILING_REQUESTS, BASELINE})
# Antes era `_NONE`. Sem baseline, um "CPU Saturation" reporta o pico e não consegue dizer se
# 95% é novo ou se o serviço vive assim -- que e a primeira pergunta de quem le.
_SO_BASELINE = frozenset({BASELINE})
_NONE: frozenset[str] = frozenset()

_FOCUS_ERROR = (
    "Tipo FALHA (ERROR): quantifique o volume/percentual de falha e QUAL endpoint falha "
    "(failing_requests/span_breakdown); cite a assinatura de exception (exceptions: code.namespace/"
    "function + status HTTP) e o stacktrace (stacktrace); diga se a falha é local ao serviço ou em "
    "dependência downstream (server.address dos spans falhos); correlacione com deploy (changes); e "
    "compare com o baseline de 7 dias (baseline) — pico NOVO vs. falha CRÔNICA."
)
_FOCUS_SLOW = (
    "Tipo LENTIDÃO (SLOWDOWN): mostre ONDE o tempo é gasto — endpoint/operação por p90 "
    "(span_breakdown) e requisições lentas (failing_requests) — e se a origem é dependência downstream "
    "(server.address) ou recurso (CPU/memória/GC do processo em service_infra). Compare o p90/latência "
    "atual com o baseline de 7 dias."
)
_FOCUS_RESOURCE = (
    "Tipo CONTENÇÃO DE RECURSO: identifique QUAL recurso saturou (CPU/memória/GC do host em host_health "
    "ou do processo em service_infra), o pico atingido e o impacto observável em latência/falhas do "
    "serviço (service_health). Correlacione com deploy/mudança quando houver."
)
_FOCUS_RESTART = (
    "Tipo REINÍCIO/BACKOFF: use os eventos (events) p/ ver restarts/OOMKill/crashloop; correlacione com "
    "deploy (changes) e com pressão de recurso (service_infra/host_health). Aponte o gatilho do reinício."
)
_FOCUS_DB = (
    "Tipo FALHA DE BANCO: identifique o serviço/driver e a dependência (server.address), a assinatura de "
    "exception (exceptions/stacktrace) e se é esgotamento de pool/timeout de conexão. Falha local vs. no banco."
)
_FOCUS_TIMEOUT = (
    "Tipo TIMEOUT (alerta custom): extraia o contexto do event.description; identifique o endpoint/"
    "dependência que estoura o tempo (failing_requests/span_breakdown: server.address e duração) e "
    "compare com o baseline. Se a causa está num sistema fora da visibilidade, declare a fronteira."
)
_FOCUS_AVAIL = (
    "Tipo DISPONIBILIDADE/MONITORAMENTO: a entidade ficou indisponível ou sem dados. Correlacione com "
    "mudanças (changes) e infra (host_health). Se a causa está FORA da visibilidade do Dynatrace (monitor "
    "externo/rede/manutenção), a última camada deve declarar isso como fronteira da análise."
)
_FOCUS_MULTI = (
    "Tipo GUARDA-CHUVA (Multiple ... problems): o Davis agrupou vários problemas. Desça nas entidades "
    "relacionadas/afetadas e identifique o DENOMINADOR COMUM (serviço/dependência/infra) por trás do grupo."
)
_FOCUS_CUSTOM = (
    "Tipo ALERTA CUSTOM: comece pelo event.description (a regra do alerta explica o sintoma). Depois "
    "fundamente com os sinais coletados (falhas/latência/infra) e chegue à causa raiz observável."
)

# --- Tipos que caiam no focus GENERICO de CUSTOM_ALERT. Nao eram buraco de cobertura (nada
# caia no _DEFAULT) e sim de ESPECIFICIDADE: sao justamente os alertas cujo caminho diagnostico
# e mais proprio, e alguns deles estao entre os de maior volume.
_FOCUS_GMUD = (
    "Tipo GOVERNANCA DE MUDANCA (GMUD): NAO e sintoma de runtime. O alerta reporta janela de "
    "deploy fora do padrao ou mudanca reprovada -- a causa esta no PROCESSO, nao no codigo. "
    "Identifique aplicacao/versao/janela no event.description, correlacione com os deploys "
    "observados (changes) e diga se houve ou NAO houve impacto observavel em falha/latencia "
    "(service_health, baseline). Se nao houve impacto, DECLARE isso: nao invente degradacao "
    "para justificar o alerta."
)
_FOCUS_REPLICACAO = (
    "Tipo ATRASO DE REPLICACAO/CDC: o sintoma e LAG, nao falha de requisicao. Extraia do "
    "event.description o valor do lag e o limiar da regra. Identifique origem e destino "
    "(slot/publicacao/topico) e diga se o lag esta CRESCENDO ou estavel (baseline de 7 dias). "
    "Procure a causa no consumidor (processo parado, erro repetido em events) ou em recurso "
    "(disco/CPU em host_health). NAO persiga stacktrace de aplicacao: replicacao atrasada "
    "raramente lanca excecao no servico."
)
_FOCUS_FILA = (
    "Tipo ACUMULO EM FILA: compare a taxa de CHEGADA com a de CONSUMO -- backlog cresce quando o "
    "consumidor cai, fica lento, ou a carga sobe. Identifique a fila/topico no event.description; "
    "verifique se o servico consumidor esta falhando (failing_requests) ou lento (span_breakdown) "
    "e se houve deploy dele (changes). Compare o tamanho do backlog com o baseline de 7 dias."
)
_FOCUS_LOCKS = (
    "Tipo CONTENCAO NO BANCO (locks/deadlock): e diferente de falha de CONEXAO. Identifique a "
    "tabela/objeto e o volume de locks no event.description. Procure a transacao que segura o "
    "lock: endpoints lentos do servico que escreve (span_breakdown) e requisicoes que estouram "
    "tempo (failing_requests). Correlacione com deploy (changes) e diga se o efeito ficou no "
    "banco ou ja chegou ao cliente (service_health)."
)
_FOCUS_EXTERNO_5XX = (
    "Tipo FALHA EM INTEGRACAO EXTERNA (5xx de terceiro): a FRONTEIRA e o que importa. Identifique "
    "o host chamado no event.description e nos spans falhos (server.address), o codigo HTTP e o "
    "volume/percentual. Diga EXPLICITAMENTE se a falha nasce no terceiro ou no nosso lado "
    "(payload, timeout nosso, mTLS/certificado) -- e, quando os dados nao permitirem separar, "
    "declare isso como fronteira da analise em vez de escolher um culpado."
)
_FOCUS_VOLUME_IP = (
    "Tipo VOLUME ANOMALO DE ORIGEM EXTERNA: o alerta aponta um IP/origem acima do limiar, e isso "
    "e um PADRAO DE TRAFEGO, nao uma falha. Quantifique o volume e QUAIS endpoints foram alvo "
    "(span_breakdown); diga se houve impacto observavel em latencia/erro (service_health, "
    "failing_requests) ou se o servico absorveu. Compare com o baseline de 7 dias. NAO afirme "
    "INTENCAO (ataque, scraping, bot): o dado disponivel nao distingue isso."
)

# CUSTOM_ALERT: num alerta custom o significado mora no event.description, que traz a propria
# consulta e o limiar da regra. Quando uma regra de NOME casa, ela e mais especifica e deve
# vencer -- mas a instrucao de ler a descricao NAO pode ser perdida no caminho. Por isso este
# prefixo COMPOE com o focus escolhido em vez de substitui-lo (ver select_recipe).
_PREFIXO_CUSTOM = (
    "Este alerta e CUSTOM: a regra que o disparou esta no event.description (traz a propria "
    "consulta e o limiar). COMECE por ela para saber o que foi medido e so depois aplique o "
    "roteiro abaixo. "
)

# Regras por NOME (substring em texto normalizado). Ordem importa: primeira que casar vence.
# (keywords, Recipe)
_RULES: list[tuple[tuple[str, ...], Recipe]] = [
    (("multiple",), Recipe("multiple", _FULL_ERROR, _FOCUS_MULTI)),
    # Tokens ESTREITOS de proposito. "fila" sozinho casaria "perfila"; " locks" com espaco a
    # esquerda evita casar "blocks"; "alto volume" sozinho roubaria "alto volume de erros" do
    # error_rate, entao o gatilho e "ip externo".
    # GMUD nao tem sintoma de runtime: o que importa e `changes`/`recent_deploys` e o
    # `service_health` para dizer se houve OU NAO impacto. Span e breakdown nao respondem
    # nada aqui e sao a coleta mais cara.
    (("gmud",), Recipe("gmud", _SO_BASELINE, _FOCUS_GMUD,
                       sem_base=frozenset({"spans", "span_breakdown"}))),
    (("lag replication", "replication lag", "data replication", "cdc slot", "replicacao"),
     Recipe("replicacao", frozenset({BASELINE}), _FOCUS_REPLICACAO)),
    (("acumulo de mensagens", "servicebus", "service bus", "backlog", "dead letter",
      "fila de mensagens", "queue depth"),
     Recipe("fila", frozenset({FAILING_REQUESTS, BASELINE}), _FOCUS_FILA)),
    ((" locks", "deadlock", "lock wait", "blocking session"),
     Recipe("locks", frozenset({FAILING_REQUESTS, EXCEPTIONS, EXCEPTION_EVENTS, BASELINE}),
            _FOCUS_LOCKS)),
    (("integracao externa", "5xx", "integration error"),
     Recipe("externo_5xx", _FULL_ERROR, _FOCUS_EXTERNO_5XX)),
    (("ip externo", "external ip", "high volume ip"),
     Recipe("volume_ip", frozenset({FAILING_REQUESTS, BASELINE}), _FOCUS_VOLUME_IP)),
    (("failed database", "database connect", "banco"),
     Recipe("db", _FULL_ERROR, _FOCUS_DB)),
    (("timeout", "timout", "motor de"),
     Recipe("timeout", frozenset({FAILING_REQUESTS, EXCEPTIONS, EXCEPTION_EVENTS, FAILURE_SIGNATURES,
                                  BASELINE}), _FOCUS_TIMEOUT)),
    (("container restart", "backoff", "restart", "crashloop",
      "out-of-memory", "out of memory", "oom", "reinicio"),
     Recipe("restart", frozenset({FAILING_REQUESTS}), _FOCUS_RESTART)),
    (("failure rate", "error rate", "request error", "http 401", "unauthorized",
      "taxa de erro", "taxa de falha"),
     Recipe("error_rate", _FULL_ERROR, _FOCUS_ERROR)),
    (("response time", "duration degradation", "slowdown", "user action",
      "tempo de resposta", "lentidao"),
     Recipe("slowdown", _SLOW, _FOCUS_SLOW)),
    (("cpu", "memory", "memoria", "garbage", " gc", "disk", "disco", "resource", "recurso", "saturation"),
     Recipe("resource", _SO_BASELINE, _FOCUS_RESOURCE)),
    (("unknown host", "host nao encontrado", "host or monitoring", "monitoring unavailable",
      "global outage", "low traffic", "outage", "unavailable"),
     Recipe("availability", _SO_BASELINE, _FOCUS_AVAIL)),
]

# Fallback por CATEGORIA do Davis.
_BY_CATEGORY: dict[str, Recipe] = {
    "ERROR": Recipe("cat_error", _FULL_ERROR, _FOCUS_ERROR),
    "SLOWDOWN": Recipe("cat_slowdown", _SLOW, _FOCUS_SLOW),
    "RESOURCE_CONTENTION": Recipe("cat_resource", _SO_BASELINE, _FOCUS_RESOURCE),
    "AVAILABILITY": Recipe("cat_availability", _SO_BASELINE, _FOCUS_AVAIL),
    "MONITORING_UNAVAILABLE": Recipe("cat_monitoring", _SO_BASELINE, _FOCUS_AVAIL),
    "CUSTOM_ALERT": Recipe("cat_custom", frozenset(
        {FAILING_REQUESTS, EXCEPTIONS, EXCEPTION_EVENTS, FAILURE_SIGNATURES, BASELINE}), _FOCUS_CUSTOM),
}

_DEFAULT = Recipe("default", frozenset(
    {FAILING_REQUESTS, EXCEPTIONS, EXCEPTION_EVENTS, FAILURE_SIGNATURES, BASELINE}), _FOCUS_CUSTOM)


def _norm(text: str) -> str:
    """minúsculas + sem acento (tolerante a acento corrompido: remove não-ascii)."""
    t = unicodedata.normalize("NFKD", text or "")
    t = t.encode("ascii", "ignore").decode("ascii")   # descarta acentos e bytes corrompidos
    return t.lower().strip()


def select_recipe(event_name: str, event_category: str = "") -> Recipe:
    """Escolhe o recipe: casa por substring do nome (normalizado); senão cai na categoria; senão default.

    Em CUSTOM_ALERT a regra de nome continua vencendo (é mais específica), mas o focus ganha o
    prefixo que manda ler o `event.description` — antes essa instrução era PERDIDA sempre que um
    nome casava, e num alerta custom é ali que mora o significado (ex.: `Host Não Encontrado`,
    `coreDNS - High CPU Utilization`, `erro de conexão com banco de dados`).

    A CHAVE do recipe NÃO muda — o tipo de investigação é o mesmo; o que muda é uma instrução a
    mais. Dois testes ancoram a chave nesses casos, e os logs/rastreio dependem dela.
    """
    cat = (event_category or "").strip().upper()
    name = _norm(event_name)
    if name:
        for keywords, recipe in _RULES:
            if any(kw in name for kw in keywords):
                if cat == "CUSTOM_ALERT":
                    return replace(recipe, focus=_PREFIXO_CUSTOM + recipe.focus)
                return recipe
    return _BY_CATEGORY.get(cat, _DEFAULT)
