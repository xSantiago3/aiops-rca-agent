"""Healthcheck de conectividade (spec: HEALTHCHECK).

Testa, com a configuração atual (config/*.yaml + .env):
- a LLM (chat) — faz um "ping";
- cada servidor MCP (ServiceNow, Dynatrace, ...) — conecta e LISTA as tools disponíveis,
  conferindo se os nomes mapeados em mcp.yaml existem de fato no servidor.

Uso:
    python -m rca_agent.healthcheck
    python -m rca_agent.healthcheck --skip-llm      # só os MCP
    python -m rca_agent.healthcheck --only dynatrace  # um servidor MCP específico

ONDE MEXER: nada — é uma ferramenta de diagnóstico. Ajuste os nomes das tools em config/mcp.yaml.
"""

from __future__ import annotations  # anotações de tipo adiantadas

import argparse  # parser de argumentos
import sys  # código de saída

from .config import get_config  # config (llm + mcp)
from .observability import setup_observability  # logging


def _check_llm() -> bool:  # testa o modelo de chat com um "ping"
    cfg = get_config().llm.chat  # config do chat (provider/modelo)
    print(f"\n[LLM] provider={cfg.provider} model={cfg.model}")  # mostra o que está configurado
    try:                                  # tenta um invoke curto
        from .llm import invoke_chat      # ponto único (o ping também custa e entra na conta)
        # so_primario: o ping testa o PRIMÁRIO; a reserva responder esconderia a falha dele
        resp = invoke_chat([("user", "Responda apenas: ok")], purpose="healthcheck", so_primario=True)
        content = getattr(resp, "content", str(resp))  # extrai o texto
        print(f"[LLM] OK — resposta: {str(content)[:80]}")  # sucesso
        return True                        # passou
    except Exception as exc:              # qualquer falha (chave/pacote/rede)...
        print(f"[LLM] FALHOU — {exc}")     # mostra o erro
        return False                       # falhou


def _check_mcp(name: str) -> bool:  # testa um servidor MCP: conecta e lista tools
    from .tools.mcp_client import MCPClient  # cliente MCP

    srv = get_config().get_mcp(name)  # config do servidor
    print(f"\n[MCP:{name}] transport={srv.transport} url={srv.url() or '(stdio)'}")  # o que está configurado
    try:                                  # tenta listar as tools
        client = MCPClient.from_config(name)  # monta o cliente
        tools = client.list_tools()       # lista as tools do servidor
        available = {t["name"] for t in tools}  # nomes disponíveis
        print(f"[MCP:{name}] OK — {len(tools)} tools disponíveis:")  # sucesso
        for t in tools:                    # imprime cada tool com a descrição
            print(f"    - {t['name']}: {(t.get('description') or '')[:70]}")
        # Confere se os nomes mapeados em mcp.yaml realmente existem no servidor:
        for logical, real in srv.tools.items():  # para cada mapeamento configurado
            mark = "OK" if real in available else "AUSENTE (ajuste em mcp.yaml)"  # existe?
            print(f"    mapeado: {logical} -> {real}  [{mark}]")
        return True                        # passou
    except Exception as exc:              # falha de conexão/auth...
        print(f"[MCP:{name}] FALHOU — {exc}")  # mostra o erro
        return False                       # falhou


def main() -> None:  # ponto de entrada
    parser = argparse.ArgumentParser(description="Healthcheck: LLM + servidores MCP.")  # CLI
    parser.add_argument("--skip-llm", action="store_true", help="Não testar a LLM")  # pular LLM
    parser.add_argument("--only", default="", help="Testar só um servidor MCP (ex.: dynatrace)")  # filtro
    args = parser.parse_args()  # lê argumentos

    setup_observability()               # liga logging
    cfg = get_config()                  # carrega a config (valida os YAMLs)
    ok = True                           # acumula o resultado geral

    if not args.skip_llm:               # testa a LLM, salvo se pediram para pular
        ok = _check_llm() and ok

    servers = [args.only] if args.only else list(cfg.mcp.servers.keys())  # quais MCP testar
    for name in servers:                # testa cada servidor MCP
        ok = _check_mcp(name) and ok

    print("\n=== RESULTADO:", "TUDO OK ===" if ok else "HÁ FALHAS (veja acima) ===")  # resumo
    sys.exit(0 if ok else 1)            # código de saída (0 ok, 1 falha)


if __name__ == "__main__":  # permite `python -m rca_agent.healthcheck`
    main()  # executa
