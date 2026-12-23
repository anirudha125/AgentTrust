# syntax=docker/dockerfile:1
FROM node:22.20.0-bookworm-slim AS frontend
WORKDIR /build
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/index.html frontend/tsconfig.json frontend/vite.config.ts ./
COPY frontend/src ./src
RUN --network=none npm run build

FROM python:3.12-slim-bookworm AS app

ENV AGENTTRUST_MODE=guided \
    HOME=/tmp \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    OPENBLAS_NUM_THREADS=1 \
    OMP_NUM_THREADS=1

RUN groupadd --gid 10001 agenttrust \
    && useradd --uid 10001 --gid 10001 --no-create-home --home-dir /tmp agenttrust

WORKDIR /app
COPY requirements-runtime.txt ./
RUN python -m pip install --no-cache-dir --only-binary=:all: -r requirements-runtime.txt \
    && python -m pip check

COPY --chmod=0644 agent.py api.py api_schemas.py cli.py conversations.py evaluate.py mcp_client.py mcp_server.py model_context.py \
    paypal_sandbox.py public_guided.py refund_policy.py refunds.py trajectory.py transactions.py web_session.py ./

USER 10001:10001

FROM app AS evaluation
WORKDIR /tmp
RUN --network=none python /app/evaluate.py

FROM app AS demo
COPY --from=frontend /build/dist /app/frontend/dist
COPY --from=evaluation --chmod=0644 /tmp/evaluation-report.json /app/evaluation-report.json

EXPOSE 8501
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "from urllib.request import urlopen; import json; assert json.load(urlopen('http://127.0.0.1:8501/api/health', timeout=3)) == {'status': 'ok'}; assert urlopen('http://127.0.0.1:8501/', timeout=3).status == 200"]

CMD ["python", "public_guided.py"]
