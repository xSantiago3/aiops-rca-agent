# RCA Incident Agent — imagem da API (FastAPI/uvicorn).
# Expõe o webhook do Dynatrace (/webhook/dynatrace) + /health e roda o fluxo de diagnóstico.
# Segredos NÃO entram na imagem — são injetados como env em runtime (k8s Secret / Key Vault).
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    CONFIG_DIR=config

WORKDIR /app

# Instala o pacote a partir do pyproject. O .dockerignore exclui .env/segredos/.git/.state.
# LLM_EXTRAS permite incluir o provider de RESERVA do failover, ex.: --build-arg LLM_EXTRAS=[anthropic]
ARG LLM_EXTRAS=""
COPY . /app
RUN pip install --upgrade pip && pip install ".${LLM_EXTRAS}"

# Usuário não-root
RUN useradd --create-home --uid 10001 appuser && chown -R appuser:appuser /app
USER appuser

EXPOSE 8000

# Healthcheck no /health (o mesmo endpoint que o k8s readiness/liveness vai usar)
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health',timeout=3).status==200 else 1)"

CMD ["uvicorn", "rca_agent.api.main:app", "--host", "0.0.0.0", "--port", "8000"]
