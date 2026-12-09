# One image for every orchestration service; the service is chosen by the command (python -m orchestrator.service run <name>).
# Base pinned by digest; tools pinned by version and checked against deploy/tools.sha256; runs as a non-root user; no secrets.
FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
ARG TARGETARCH
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl git procps postgresql-client \
    && rm -rf /var/lib/apt/lists/*
COPY deploy/tools.sha256 /tmp/tools.sha256
RUN set -eux; cd /tmp; \
    case "${TARGETARCH:-arm64}" in arm64) A=arm64; T=ARM64; X=arm64 ;; amd64) A=amd64; T=64bit; X=x64 ;; *) exit 1 ;; esac; \
    get() { curl -fsSL -o "$2" "$1"; grep " $2\$" /tmp/tools.sha256 | sha256sum -c -; }; \
    get "https://github.com/cli/cli/releases/download/v2.103.3/gh_2.103.3_linux_${A}.tar.gz" "gh_2.103.3_linux_${A}.tar.gz"; \
    tar xzf "gh_2.103.3_linux_${A}.tar.gz"; install -m 0755 "gh_2.103.3_linux_${A}/bin/gh" /usr/local/bin/gh; \
    get "https://github.com/gitleaks/gitleaks/releases/download/v8.30.1/gitleaks_8.30.1_linux_${X}.tar.gz" "gitleaks_8.30.1_linux_${X}.tar.gz"; \
    tar xzf "gitleaks_8.30.1_linux_${X}.tar.gz" gitleaks; install -m 0755 gitleaks /usr/local/bin/gitleaks; \
    get "https://github.com/aquasecurity/trivy/releases/download/v0.74.0/trivy_0.74.0_Linux-${T}.tar.gz" "trivy_0.74.0_Linux-${T}.tar.gz"; \
    tar xzf "trivy_0.74.0_Linux-${T}.tar.gz" trivy; install -m 0755 trivy /usr/local/bin/trivy; \
    get "https://github.com/google/osv-scanner/releases/download/v2.7.1/osv-scanner_linux_${A}" "osv-scanner_linux_${A}"; \
    install -m 0755 "osv-scanner_linux_${A}" /usr/local/bin/osv-scanner; \
    get "https://github.com/0sec-labs/0security/releases/download/v0.49.0/0security-linux-${X}" "0security-linux-${X}"; \
    install -m 0755 "0security-linux-${X}" /usr/local/bin/0security; \
    get "https://github.com/0sec-labs/0security/releases/download/v0.49.0/foxguard-linux-${X}" "foxguard-linux-${X}"; \
    install -m 0755 "foxguard-linux-${X}" /usr/local/bin/foxguard; \
    rm -rf /tmp/*
RUN useradd --uid 10001 --user-group --create-home --home-dir /home/chief chief \
    && git config --system --add safe.directory '*'
WORKDIR /app
COPY requirements.txt ./
RUN pip install -r requirements.txt
COPY src ./src
COPY config ./config
COPY policy ./policy
COPY intentions ./intentions
COPY release ./release
COPY templates ./templates
COPY deploy/config ./deploy/config
RUN mkdir -p /app/var /cache /locks && chown chief:chief /app/var /cache /locks
ENV PYTHONPATH=/app/src CHIEF_CONFIG=/app/config/orchestrator.yaml CHIEF_CONFIG_OVERLAY=/app/deploy/config/container.yaml \
    HOME=/home/chief XDG_CACHE_HOME=/cache TRIVY_CACHE_DIR=/cache/trivy CHIEF_SERVICE=den
USER chief
HEALTHCHECK --interval=30s --timeout=20s --start-period=60s --retries=3 CMD python -m orchestrator.health "$CHIEF_SERVICE"
CMD ["python", "-m", "orchestrator.service", "list"]
