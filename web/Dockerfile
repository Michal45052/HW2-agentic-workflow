# Schvalovací web pro šéfkuchaře (FastAPI) - MCP klient bez databáze a bez LLM
#   docker build -f web/Dockerfile -t localhost/restaurant-web:1.0 .     (z kořene repa)
FROM ghcr.io/astral-sh/uv:0.11.15-python3.12-trixie-slim

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PYTHONUNBUFFERED=1 \
    PYTHONIOENCODING=utf-8

# 1. závislosti - vrstva zůstane v cache, dokud se mění jen kód
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

# 2. kód
COPY web/ ./web/

# 3. běh jako neprivilegovaný uživatel
RUN useradd --uid 10001 --no-create-home app
USER 10001

ENV MCP_URL=http://mcp:8050/mcp
EXPOSE 8080
CMD ["/app/.venv/bin/uvicorn", "web.app:app", "--host", "0.0.0.0", "--port", "8080"]
