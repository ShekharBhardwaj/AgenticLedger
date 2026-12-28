# syntax=docker/dockerfile:1
FROM python:3.12-slim

WORKDIR /app

# Install source resolution:
#   - Candidate builds use --build-arg REQUIRE_WHEEL=1 to require exactly
#     one freshly built agentic-ledger wheel in dist/.
#   - A cold build from a plain checkout has only dist/.gitkeep, so the build
#     falls back to the published release on PyPI. Pin a version with
#     `--build-arg AGENTICLEDGER_VERSION=X.Y.Z`.
ARG AGENTICLEDGER_VERSION=
ARG REQUIRE_WHEEL=0
COPY dist/ /tmp/dist/
RUN set -eu; \
    set -- /tmp/dist/*.whl; \
    if [ "$#" -gt 1 ]; then \
        echo "Multiple wheels in dist/. Leave only the candidate wheel." >&2; exit 1; \
    elif [ -f "$1" ]; then \
        case "$1" in \
            /tmp/dist/agentic_ledger-*.whl) pip install --no-cache-dir "${1}[otel,postgres,policy]" ;; \
            *) echo "Expected an agentic-ledger wheel in dist/." >&2; exit 1 ;; \
        esac; \
    elif [ "$REQUIRE_WHEEL" = 0 ]; then \
        pip install --no-cache-dir "agentic-ledger[otel,postgres,policy]${AGENTICLEDGER_VERSION:+==${AGENTICLEDGER_VERSION}}"; \
    else \
        echo "REQUIRE_WHEEL requires exactly one agentic-ledger wheel in dist/." >&2; exit 1; \
    fi; \
    rm -rf /tmp/dist

# Drop root: the proxy runs as a dedicated system user. /data (the SQLite
# volume) is owned by that user; named volumes inherit this ownership on first
# mount. Bind mounts on Linux hosts need `chown 10001` on the host directory —
# see docs/deployment.md.
RUN useradd --uid 10001 --create-home --home-dir /home/agenticledger --shell /usr/sbin/nologin agenticledger \
    && mkdir -p /data \
    && chown agenticledger:agenticledger /data
USER agenticledger

ENV AGENTICLEDGER_HOST=0.0.0.0
ENV AGENTICLEDGER_PORT=8000
ENV AGENTICLEDGER_DSN=sqlite:////data/agenticledger.db

VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('AGENTICLEDGER_PORT', '8000') + '/health', timeout=4)"]

CMD ["python", "-m", "agenticledger.proxy"]
