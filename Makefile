# Makefile — atalhos do projeto (uv). Uso: make <alvo>.
.PHONY: install build bump format check_types test doc run healthcheck ingest eval

install:            ## Instalação rápida das dependências
	uv sync --extra dev

build: install      ## Build completo: sync + lint + format + type-check + docs
	uv run poe check
	uv run poe format
	uv run poe check_types
	uv run poe doc

bump:               ## Atualiza todas as dependências
	uv lock --upgrade

format:             ## Lint + format + type-check do código
	uv run poe check
	uv run poe format
	uv run poe check_types

check_types:        ## Verificação de tipos (mypy)
	uv run poe check_types

test:               ## Executa testes com cobertura
	uv run poe test

doc:                ## Gera documentação técnica (pdoc3)
	uv run poe doc

run:                ## Sobe a API (webhook + /health)
	uv run uvicorn rca_agent.api.main:app --reload

healthcheck:        ## Testa conectividade: LLM + MCP (ServiceNow/Dynatrace)
	uv run python -m rca_agent.healthcheck

ingest:             ## Ingestão do RAG (catalog.yaml + rag.yaml)
	uv run python -m rca_agent.tools.vector_search --ingest

eval:               ## Harness de avaliação (golden-set)
	uv run python -m eval.run_eval
