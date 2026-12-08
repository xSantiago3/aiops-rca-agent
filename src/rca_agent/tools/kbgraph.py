"""Consulta o Knowledge Graph do MESMO namespace, quando ele existe (spec: TOOL-kbgraph).

O QUE ESTE MODULO NAO FAZ: nao pergunta ao grafo por entidade do Dynatrace. O grafo NAO
ingere nada do Dynatrace -- e requisito do produto, nao limitacao. A primeira versao deste
modulo chamava `/for-incident`, que casa em `(s:Service {id: "SERVICE-..."})`, e isso
devolvia `{}` para TODO serviço: `MATCH (n:Service) RETURN count(n)` respondia 0, porque essa
camada nunca foi ingerida nem deve ser.

O QUE ELE FAZ: correlaciona por IDENTIDADE DE CODIGO, que os dois lados já conhecem.

  do Dynatrace o RCA já extrai      no grafo isso casa com
  ------------------------------    -----------------------------------------------
  `code.namespace` + `code.function`  /code-for-failure?code_function=<metodo>&classe=<fqcn>
  endpoint `getPartnerList`  /code-for-failure?endpoint=...
  nome do serviço `ShopApiController`  /search?q=...  (fallback, aproximado)

Nenhuma das três precisa que o grafo saiba o que é um SERVICE-xxx.

O /chat DO GRAFO NAO E MAIS USADO. Ele entrou porque, num alerta em que as rotas exatas
devolveram ZERO, o /chat achou repo, classe e limite de retry. O problema foi o custo e o
destino da resposta: uma dezena de tools e centenas de milhares de tokens POR ALERTA no grafo,
ate 60 s; a resposta nao chegava ao card, so ao payload do LLM, no fim da fila; e o unico
pedaco que virava DECISAO era o +1 "servico sustenta jornada" da regua -- que pesava em boa
parte das faixas e muitas vezes citava jornada de TESTE. O +1 saiu da regua, e a pergunta com ele.

O caminho que fica e o de CHAVE EXATA (`code_context`, `pistas_do_contexto`): deterministico,
milissegundos, e o que casa classe+metodo e endpoint+path no graph-api. O que a pergunta aberta
achava por convencao de nome (repo do servico) e trabalho das tools do graph-mcp (JSON, sem LLM
no grafo; ver `kbgraph_mcp`).

DEGRADAR É REQUISITO: o cliente pode nunca deployar o grafo, ou deployá-lo semanas depois.
Sem `GRAPH_API_URL`, toda função aqui devolve vazio. Nada aqui levanta exceção: falha de rede
devolve vazio e para a fase 2 na primeira (ver `_FALHOU`).
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from ..config import get_config
from ..observability import get_logger

_log = get_logger(__name__)

# Curto DE PROPÓSITO: o grafo é ENRIQUECIMENTO e o alerta já está aberto. As rotas usadas
# aqui são determinísticas (índice + match por id), na casa de milissegundos -- 6s é folga
# larga, não expectativa.
_TIMEOUT_S = 6
_MAX_PISTAS = 3          # quantas funções/endpoints perguntar (o contexto do LLM tem orçamento)
_MAX_ACHADOS = 8         # quantos nós devolver no total


def base_url() -> str:
    """URL do graph-api irmão, sem barra no fim. Vazio = grafo não deployado neste namespace."""
    return (get_config().settings.graph_api_url or "").strip().rstrip("/")


def enabled() -> bool:
    """True só se há URL configurada. NÃO faz I/O: quem chama decide se vale tentar."""
    return bool(base_url())


# DISJUNTOR DO GRAFO, compartilhado por todos os diagnósticos do processo.
#
# Até a pergunta em prosa sair, era ela, na fase 1, que dizia "o grafo está fora": com
# `kbgraph_chat=timeout`, o RCA nem pedia a lista de repos, nem o casamento exato, nem abria sessão
# MCP. Sem ela, cada alerta com o grafo fora pagaria os três em série -- 6 s da lista de repos, 6 s
# do casamento exato e 15 s do MCP, ~27 s --, e numa tempestade de alertas, todos pagariam.
#
# Agora qualquer falha de REDE com o grafo (REST aqui, MCP em `kbgraph_mcp`) pausa o grafo por
# `_PAUSA_S` para todos: o primeiro alerta paga um timeout, os seguintes nem tentam. Resposta
# inválida ou "não achei" não pausa -- o grafo respondeu.
_PAUSA_S = 60.0
_pausa: dict = {"ate": 0.0}


def marcar_fora() -> None:
    """Uma falha de rede com o grafo: pausa as próximas chamadas por `_PAUSA_S`."""
    _pausa["ate"] = time.time() + _PAUSA_S


def disponivel() -> bool:
    """`enabled()` E fora da pausa que segue uma falha de rede. É o que o `_enrich` consulta antes
    de cada passo do grafo; `enabled()` sozinho continua dizendo só "há grafo configurado"."""
    return enabled() and time.time() >= _pausa["ate"]


# O que sai de `_get` quando a REDE falhou. Separado de `None` (sem grafo / sem parametro) porque
# a fase 2 para na primeira falha: com o grafo fora, cada rota levava os 6s inteiros, e eram ate
# 8 rotas em serie -- ~48s somados ao diagnostico para nao achar nada.
_FALHOU = object()


def _get(rota: str, params: dict[str, str]) -> Any:
    base = base_url()
    if not base:
        return None
    limpos = {k: v for k, v in params.items() if v}
    if not limpos:
        return None
    url = f"{base}/api/{rota}?{urllib.parse.urlencode(limpos)}"
    try:
        with urllib.request.urlopen(url, timeout=_TIMEOUT_S) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except ValueError as exc:
        # JSON invalido: o grafo RESPONDEU (nao esta fora), so nao com o que se esperava.
        _log.warning("kbgraph: %s devolveu corpo invalido (%s).", rota, exc)
        return None
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError) as exc:
        # Aviso, não erro: grafo ausente/lento é estado previsto. O nome do módulo no log faz
        # "sem contexto de código" ser explicável sem abrir o pod.
        _log.warning("kbgraph: %s falhou (%s); diagnóstico segue sem contexto de código.", rota, exc)
        marcar_fora()
        return _FALHOU


def _dedup(nos: list[dict]) -> list[dict]:
    """Um nó por id (ou por nome, quando não há id). Preserva a ordem de chegada."""
    vistos: set[str] = set()
    out: list[dict] = []
    for n in nos:
        if not isinstance(n, dict):
            continue
        chave = str(n.get("id") or n.get("name") or n)
        if chave in vistos:
            continue
        vistos.add(chave)
        out.append(n)
    return out


# --- REPO DO ALERTA pela IMAGEM do deploy --------------------------------------------------- #
#
# O nome do Deployment não diz o repo (`sales-graphql-app`), mas o nome da IMAGEM que roda na
# namespace do alerta diz, na maioria dos casos (`.../acme.cross.bff.graphql.app:3.61.2`).
# Num tenant grande, o nome exato resolve a maior parte; o normalizado e o sufixo (sem o prefixo
# legado de imagem) cobrem mais uma fatia; o resto é infra (kafdrop, gatekeeper) ou repo que o
# grafo não ingeriu. O sufixo é `provavel`: um candidato só, mas por semelhança de nome.
_TTL_REPOS_S = 3600
_cache_repos: dict = {"quando": 0.0, "nomes": []}
_PREFIXO_LEGADO = re.compile(r"^(ret[-.])?(my-org|rca|cliente-a)[-.]", re.I)
_MIN_SUFIXO = 8          # sufixo curto ("core.app") casaria com meio grafo


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def repos_do_grafo() -> list[str]:
    """Nomes dos repos do grafo (`/api/repos`), em cache por 1h. `[]` sem grafo ou se ele falhou --
    e a falha NÃO é guardada no cache, para a próxima chamada tentar de novo."""
    agora = time.time()
    if _cache_repos["nomes"] and agora - _cache_repos["quando"] < _TTL_REPOS_S:
        return _cache_repos["nomes"]
    r = _get("repos", {"_": "1"})            # `_get` exige um parâmetro; o FastAPI ignora o extra
    nomes = [str(x["name"]) for x in r if isinstance(x, dict) and x.get("name")] if isinstance(r, list) else []
    if nomes:
        _cache_repos.update(quando=agora, nomes=nomes)
    return nomes


def repo_pela_imagem(imagem: str, repos: list[str] | None = None) -> dict:
    """Nome da imagem -> `{repo, como[, provavel]}`; `{}` quando não dá UM repo com segurança.

    `como`: `imagem` (nome idêntico), `imagem-normalizada` (só pontuação/caixa diferem, um repo) ou
    `imagem-sufixo` (sem o prefixo legado de imagem, `_PREFIXO_LEGADO`, um repo termina igual;
    `provavel`). Dois candidatos ou mais = `{}`: escolher seria chutar o fork."""
    nome = (imagem or "").strip()
    if not nome:
        return {}
    repos = repos if repos is not None else repos_do_grafo()
    if not repos:
        return {}
    if nome in repos:
        return {"repo": nome, "como": "imagem"}
    alvo = _norm(nome)
    iguais = [r for r in repos if _norm(r) == alvo]
    if len(iguais) == 1:
        return {"repo": iguais[0], "como": "imagem-normalizada"}
    if iguais:
        return {}
    base = _norm(_PREFIXO_LEGADO.sub("", nome))
    if len(base) >= _MIN_SUFIXO:
        cands = [r for r in repos if _norm(r).endswith(base)]
        if len(cands) == 1:
            return {"repo": cands[0], "como": "imagem-sufixo", "provavel": True}
    return {}


# --- LINK para a LINHA no Azure DevOps ----------------------------------------------------- #
#
# O RCA não tem org/projeto do ADO na configuração; o grafo tem (é de onde ele ingere), e diz no
# `/api/health` (`ado_org`, `ado_project`). Branch `master`: é o que vai para produção e é o que o
# grafo ingere.
_cache_ado: dict = {"quando": 0.0, "destino": None}


def destino_ado() -> tuple[str, str] | None:
    """(`https://dev.azure.com/<org>`, `<projeto>`) do grafo irmão, em cache por 1h. None se não souber."""
    agora = time.time()
    if _cache_ado["destino"] and agora - _cache_ado["quando"] < _TTL_REPOS_S:
        return _cache_ado["destino"]
    h = _get("health", {"_": "1"})
    if isinstance(h, dict) and h.get("ado_org") and h.get("ado_project"):
        _cache_ado.update(quando=agora, destino=(f"https://dev.azure.com/{h['ado_org']}", str(h["ado_project"])))
        return _cache_ado["destino"]
    return None


def caminho_no_repo(arquivo: str, repo: str) -> str:
    """Caminho do grafo (`<repo>/main/java/...`) -> caminho no repo do ADO (`/src/main/java/...`).

    A ingestão baixa `/src/main` pelo ZIP do ADO, que enraíza no ÚLTIMO segmento do escopo: o
    `src/` some. É o mesmo ajuste que o handoff ao self-healing faz."""
    rel = (arquivo or "").strip().lstrip("/")
    if repo and rel.startswith(repo + "/"):
        rel = rel[len(repo) + 1:]
    if rel.startswith(("main/", "test/")):
        rel = "src/" + rel
    return "/" + rel if rel else ""


def link_da_linha(repo: str, caminho: str, linha: int | None = None, linha_fim: int | None = None) -> str:
    """URL do arquivo no ADO, na branch master, com a(s) linha(s) marcada(s). "" sem destino."""
    dest = destino_ado()
    if not (dest and repo and caminho):
        return ""
    org, projeto = dest
    q = {"path": caminho, "version": "GBmaster", "_a": "contents"}
    if linha:
        q.update(line=str(linha), lineEnd=str(linha_fim or linha), lineStartColumn="1",
                 lineEndColumn="1", lineStyle="plain")
    return (f"{org}/{urllib.parse.quote(projeto)}/_git/{urllib.parse.quote(repo)}?"
            + urllib.parse.urlencode(q))


def _classe_e_metodo(pista: str) -> tuple[str, str]:
    """`com.x.Y.metodo` -> (`com.x.Y`, `metodo`); nome sem ponto -> (`""`, nome).

    POR QUE PARTIR: no grafo, `Function.name` é o MÉTODO e `Function.fqcn` é o FQCN da CLASSE
    (nó Function do grafo de código). `com.x.Y.metodo` inteiro não é igual a nenhum dos dois, então
    a versão anterior perguntava assim e recebia ZERO -- sempre."""
    p = (pista or "").strip()
    if "." not in p:
        return "", p
    classe, metodo = p.rsplit(".", 1)
    return classe, metodo


def code_context(code_functions: list[str] | None = None, endpoints: list[str] | None = None,
                 service_names: list[str] | None = None, repo: str | None = None) -> dict:
    """Contexto de CÓDIGO para este incidente, correlacionado por identidade de código.

    `code_functions` aceita `com.x.Y.metodo` (classe + método) ou só o nome do método.

    `repo` (o do alerta, resolvido pela imagem do deploy) restringe tudo a ele: vai ao grafo, que
    filtra no servidor (graph-api recente), e o resultado de OUTRO repo é descartado aqui também.
    Achado sem `repo` (grafo antigo, que não devolve o campo) fica -- não há com o que comparar.

    Devolve `{}` quando não há grafo, quando nada casa, ou quando o grafo falha -- as três
    situações são a mesma para o diagnóstico: sem contexto de código. Na PRIMEIRA falha de rede
    para de perguntar (ver `_FALHOU`).

    A busca por NOME só roda se as pistas de código não acharam nada: ela é aproximada (é
    índice full-text), então serve de rede, não de primeira escolha.
    """
    if not enabled():
        return {}
    achados: list[dict] = []
    for fn in (code_functions or [])[:_MAX_PISTAS]:
        classe, metodo = _classe_e_metodo(fn)
        if not metodo:
            continue
        # `classe` vai junto para o grafo filtrar no servidor (graph-api que já entende o
        # parâmetro); o grafo antigo o ignora e casa só pelo nome do método -- em QUALQUER repo,
        # até 5. Por isso o filtro abaixo também roda aqui: sem ele, um `execute` qualquer de
        # outro repo viraria "o código que falhou".
        r = _get("code-for-failure", {"code_function": metodo, "classe": classe, "repo": repo or ""})
        if r is _FALHOU:
            return {}
        if isinstance(r, list):
            achados += [n for n in r if not classe or (isinstance(n, dict) and n.get("fqcn") == classe)]
    for ep in (endpoints or [])[:_MAX_PISTAS]:
        r = _get("code-for-failure", {"endpoint": ep, "repo": repo or ""})
        if r is _FALHOU:
            return {}
        if isinstance(r, list):
            achados += r
    if repo:
        achados = [n for n in achados if isinstance(n, dict) and n.get("repo") in (None, repo)]

    out: dict = {}
    if achados:
        out["code_for_failure"] = _dedup(achados)[:_MAX_ACHADOS]
        # O MESMO FQCN e o MESMO path existem em forks de repo (a mesma classe+metodo, ou o
        # mesmo endpoint, em varios repos de um tenant grande).
        # Enquanto o RCA nao resolve o repo pelo workload, quem le precisa saber que sao
        # CANDIDATOS -- senao cita o arquivo do fork errado como "o codigo que falhou".
        repos = sorted({str(n["repo"]) for n in out["code_for_failure"]
                        if isinstance(n, dict) and n.get("repo")})
        if len(repos) > 1:
            out["code_for_failure_repos"] = repos
        return out

    for nome in (service_names or [])[:2]:
        r = _get("search", {"q": nome, "limit": "5", "repo": repo or ""})
        if r is _FALHOU:
            return {}
        if isinstance(r, list) and r:
            out.setdefault("por_nome", []).extend(r)
    if out.get("por_nome"):
        out["por_nome"] = _dedup(out["por_nome"])[:_MAX_ACHADOS]
    return out


def _pistas_de_codigo(context: dict) -> list[str]:
    """`classe.metodo` reais tirados dos sinais do Dynatrace, na ordem de confiança.

    De ONDE vêm, e por que estes e não outros:
      - `exceptions`: lista de DICTS `{code.namespace, code.function, ...}` do Grail (o método
        instrumentado onde o span falhou). A versão anterior só aceitava texto e descartava
        TODOS -- era o único sinal que casa com o grafo.
      - `stacktrace`: o mesmo par, do span representativo.
    O `exception` de `failure_signatures` é `"ClasseCurta: mensagem"` -- não identifica código
    e nunca casou; não entra mais.
    """
    pares: list[str] = []
    fontes = list(context.get("exceptions") or [])
    st = context.get("stacktrace")
    if isinstance(st, dict):
        fontes.append(st)
    for e in fontes:
        if isinstance(e, dict):
            ns, fn = str(e.get("code.namespace") or "").strip(), str(e.get("code.function") or "").strip()
            if ns and fn and " " not in ns + fn:
                pares.append(f"{ns}.{fn}")
        elif isinstance(e, str) and "." in e and " " not in e.strip():
            pares.append(e.strip())        # texto já no formato com.x.Y.metodo (compatível)
    return list(dict.fromkeys(pares))       # sem repetição, mantendo a ordem


def pistas_do_contexto(context: dict, nomes: list[str] | None = None) -> dict:
    """Extrai as pistas dos sinais JÁ coletados e consulta o grafo. `{}` se não houver pista.

    POR QUE ISTO EXISTE AQUI: as pistas (`exception`, `endpoint`) vêm de OUTROS coletores
    (`failure_signatures`), então esta consulta não pode rodar no pool paralelo -- ela
    depende do resultado dele. Ficar neste módulo mantém o `alerts.py` com uma chamada só.
    """
    if not enabled():
        return {}
    sigs = context.get("failure_signatures") or []
    funcs = _pistas_de_codigo(context)
    eps = list(dict.fromkeys(
        s.get("endpoint") for s in sigs
        if isinstance(s, dict) and s.get("endpoint") and s.get("endpoint") != "—"))
    if not (funcs or eps or nomes):
        return {}
    # O repo do alerta, quando o `_enrich` o resolveu pela imagem do deploy (`repo_resolvido`).
    # O `provavel` (por sufixo de nome) NAO restringe: um repo errado aqui esconderia o certo.
    rr = context.get("repo_resolvido") or {}
    repo = str(rr.get("repo") or "") if isinstance(rr, dict) and not rr.get("provavel") else ""
    return code_context(funcs, eps, nomes or [], repo=repo or None)
