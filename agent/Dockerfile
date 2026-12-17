# Týdenní běh agenta - spouští ho CronJob, doběhne a skončí
#   docker build -f agent/Dockerfile -t localhost/restaurant-agent:1.0 .     (z kořene repa)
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
COPY agent/ ./agent/

# 3. běh jako neprivilegovaný uživatel
RUN useradd --uid 10001 --no-create-home app
USER 10001

ENV MCP_URL=http://mcp:8050/mcp

CMD ["/app/.venv/bin/python", "-m", "agent.weekly_run"]
