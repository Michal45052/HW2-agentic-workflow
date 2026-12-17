# MCP server - jediný vlastník SQLite databáze (PVC /data) a RAG indexu
#   docker build -f mcp_server/Dockerfile -t localhost/restaurant-mcp-server:1.0 .     (z kořene repa)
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
COPY mcp_server/ ./mcp_server/
COPY data/docs/ ./data/docs/

# 3. běh jako neprivilegovaný uživatel
RUN useradd --uid 10001 --no-create-home app && mkdir -p /data && chown 10001 /data
USER 10001

ENV DB_PATH=/data/restaurant.db \
    DOCS_DIR=/app/data/docs \
    MCP_HOST=0.0.0.0 \
    MCP_PORT=8050
EXPOSE 8050
CMD ["/app/.venv/bin/python", "-m", "mcp_server.server"]
