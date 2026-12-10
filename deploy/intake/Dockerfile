# Intake services image (worker + http/MCP). Same hardening as the platform-services image: base pinned by digest,
# non-root uid 10001, no secrets baked in, no external tools (intake needs none: no gh, no scanners, no SMTP).
FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN useradd --uid 10001 --user-group --create-home --home-dir /home/chief chief
WORKDIR /app
COPY requirements.txt ./
RUN pip install -r requirements.txt
COPY src ./src
COPY config ./config
COPY policy ./policy
COPY intentions ./intentions
COPY deploy/intake/Dockerfile ./deploy/intake/Dockerfile
RUN mkdir -p /app/var && chown chief:chief /app/var
ENV PYTHONPATH=/app/src CHIEF_CONFIG=/app/config/orchestrator.yaml HOME=/home/chief
USER chief
HEALTHCHECK NONE
CMD ["python", "-m", "orchestrator.intake.service", "adapters"]
