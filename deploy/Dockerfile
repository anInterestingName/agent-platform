# syntax=docker/dockerfile:1

FROM ghcr.io/astral-sh/uv:0.6 AS uv-bin

FROM python:3.12-slim AS builder

WORKDIR /app

COPY --from=uv-bin /uv /uvx /usr/local/bin/

# 强制复用镜像内置 Python 3.12 并编译字节码，确保 .venv 拷贝到 runtime 阶段后路径一致
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

FROM python:3.12-slim AS runtime

WORKDIR /app

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH="/app"

RUN groupadd --gid 10001 appuser \
    && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin appuser

COPY --from=builder --chown=10001:10001 /app/.venv /app/.venv
COPY --chown=10001:10001 alembic.ini ./
COPY --chown=10001:10001 alembic ./alembic
COPY --chown=10001:10001 core ./core
COPY --chown=10001:10001 channels ./channels
COPY --chown=10001:10001 agents ./agents
COPY --chown=10001:10001 apps ./apps

RUN chown 10001:10001 /app

USER appuser

EXPOSE 8088

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python", "-c", "import sys, urllib.request; r = urllib.request.urlopen('http://127.0.0.1:8088/healthz/live', timeout=3); code = r.status; r.close(); sys.exit(0 if code == 200 else 1)"]

CMD ["uvicorn", "apps.api.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8088", "--proxy-headers"]
