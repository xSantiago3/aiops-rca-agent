"""Skills = capacidades de negócio, cada uma é um nó do grafo LangGraph.

Assinatura padrão de um nó:  def skill(state: GraphState) -> dict  (retorna o patch do estado).
Uma skill compõe tools + prompts; não fala com rede diretamente (isso é papel das tools).
"""
