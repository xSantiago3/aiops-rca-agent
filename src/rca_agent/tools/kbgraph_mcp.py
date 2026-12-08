"""Consultas ESTRUTURADAS ao graph-mcp irmão: JSON determinístico, sem LLM no meio.

POR QUE ISTO EXISTE: o RCA só falava com o grafo por uma pergunta aberta ao /chat (uma dezena
de tools e centenas de milhares de tokens por alerta, resposta em prosa que nunca chegava ao
card). As tools do graph-mcp devolvem o MESMO dado em JSON, em milissegundos a segundos:

  code_dependents(repo)  -> quantos repos dependem deste, e quais        (raio de impacto)
  repo_changes(repo)     -> commits e PRs recentes, lidos do ADO na hora (o que mudou, quem mexeu)

`repo_changes` só existe no graph-mcp: a credencial do ADO é montada só naquele container.

ENDEREÇO SEM VARIÁVEL NOVA: no namespace do tenant, `graph-api:80` e `graph-mcp:8081` ficam lado a
lado. O endereço sai do `GRAPH_API_URL` que o pipeline já escreve;
uma variável nova seria mais um fio que o pipeline precisaria ligar -- e variável que ninguém
escreve não dá erro nenhum. Sem `graph-api` no nome do host, fica desligado.

PROTOCOLO: MCP streamable HTTP -- `initialize`, `notifications/initialized` e `tools/call`, com o
`mcp-session-id` devolvido no primeiro. A resposta pode vir em JSON ou em SSE (`data: ...`).

DEGRADA: sem URL, `enabled()` é False. Falha de rede ou de protocolo LEVANTA `GrafoIndisponivel`
(o chamador grava `timeout`/`erro`, nunca `vazio`).
"""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from .kbgraph import base_url, marcar_fora


class GrafoIndisponivel(Exception):
    """O graph-mcp NÃO respondeu -- diferente de "respondeu e não achou nada".

    Morava em `kbgraph`, levantada pelo /chat, que saiu. A mensagem é lida por
    `alerts._classifica_falha`: com "timeout" dentro vira `timeout`, o resto vira `erro`. Por isso
    ela nunca carrega "token"/"403", que seriam lidos como falta de credencial."""

_TIMEOUT_S = 15          # repo_changes lê o ADO na hora: segundos, não milissegundos
_PROTOCOLO = "2025-03-26"


def url() -> str:
    """`http://graph-api.<ns>.svc.cluster.local` -> `http://graph-mcp.<ns>.svc.cluster.local:8081/mcp`."""
    base = base_url()
    if not base:
        return ""
    p = urllib.parse.urlsplit(base)
    host = p.hostname or ""
    if not host.startswith("graph-api"):
        return ""
    return f"{p.scheme or 'http'}://graph-mcp{host[len('graph-api'):]}:8081/mcp"


def enabled() -> bool:
    return bool(url())


def _post(destino: str, corpo: dict, sessao: str | None) -> tuple[str | None, Any]:
    cab = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if sessao:
        cab["mcp-session-id"] = sessao
    req = urllib.request.Request(destino, method="POST", data=json.dumps(corpo).encode(), headers=cab)
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT_S) as resp:
            texto = resp.read().decode("utf-8", "replace")
            sid = resp.headers.get("mcp-session-id")
    except (TimeoutError, urllib.error.URLError, urllib.error.HTTPError, OSError) as exc:
        estourou = isinstance(exc, TimeoutError) or "timed out" in str(exc).lower()
        marcar_fora()                     # falha de REDE: pausa o grafo inteiro (ver kbgraph.disponivel)
        raise GrafoIndisponivel(f"graph-mcp: timeout em {_TIMEOUT_S}s" if estourou
                                else f"graph-mcp nao respondeu: {type(exc).__name__}") from exc
    if "data:" in texto:            # SSE: o JSON-RPC vem nas linhas `data:`
        texto = "\n".join(linha[5:].strip() for linha in texto.splitlines() if linha.startswith("data:"))
    try:
        return sid, (json.loads(texto) if texto.strip() else None)
    except ValueError as exc:
        raise GrafoIndisponivel("graph-mcp devolveu corpo ilegivel") from exc


class Sessao:
    """Uma sessão MCP por diagnóstico: o `initialize` vale para todas as tools seguintes."""

    def __init__(self) -> None:
        self._url = url()
        self._sid: str | None = None
        self._n = 0

    def _abrir(self) -> None:
        if not self._url:
            raise GrafoIndisponivel("graph-mcp sem endereco")
        self._sid, _ = _post(self._url, {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
            "protocolVersion": _PROTOCOLO, "capabilities": {},
            "clientInfo": {"name": "rca-agent", "version": "1"}}}, None)
        _post(self._url, {"jsonrpc": "2.0", "method": "notifications/initialized"}, self._sid)

    def chamar(self, tool: str, **args: Any) -> Any:
        """Resultado da tool já decodificado (as tools do grafo devolvem JSON em texto)."""
        if self._sid is None:
            self._abrir()
        self._n += 1
        _, r = _post(self._url, {"jsonrpc": "2.0", "id": self._n, "method": "tools/call",
                                 "params": {"name": tool, "arguments": args}}, self._sid)
        if not isinstance(r, dict) or r.get("error"):
            raise GrafoIndisponivel(f"graph-mcp: {tool} recusou ({(r or {}).get('error')})")
        res = r.get("result") or {}
        if res.get("isError"):
            raise GrafoIndisponivel(f"graph-mcp: {tool} falhou")
        # `structuredContent` é o retorno EXATO da tool; o FastMCP embrulha o que não é objeto (uma
        # lista, p.ex.) em {"result": ...}. Sem ele, o `content` traz UM bloco de texto POR ELEMENTO
        # de uma lista -- ler só o primeiro devolvia 1 linha de um `run_cypher` de várias.
        sc = res.get("structuredContent")
        if isinstance(sc, dict):
            return sc["result"] if set(sc) == {"result"} else sc
        textos = [c.get("text") for c in res.get("content") or [] if isinstance(c, dict) and c.get("text")]
        if not textos:
            return None
        lidos = []
        for txt in textos:
            try:
                lidos.append(json.loads(txt))
            except ValueError:
                lidos.append(txt)
        return lidos if len(lidos) > 1 else lidos[0]
