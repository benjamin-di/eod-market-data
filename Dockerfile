# syntax=docker/dockerfile:1.7
FROM ghcr.io/astral-sh/uv:0.9.26@sha256:9a23023be68b2ed09750ae636228e903a54a05ea56ed03a934d00fe9fbeded4b AS uv
FROM python:3.12.14-slim-trixie@sha256:f77ac9e44ae96ef2c90b8053ea08c31f8be030f824196b0ae4db6d462c84e51f AS builder

COPY --from=uv /uv /usr/local/bin/uv

WORKDIR /app
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src

ENV UV_PROJECT_ENVIRONMENT=/opt/venv
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable --extra mcp --extra centralbank --extra frankfurt --extra calendars --compile-bytecode

FROM python:3.12.14-slim-trixie@sha256:f77ac9e44ae96ef2c90b8053ea08c31f8be030f824196b0ae4db6d462c84e51f

WORKDIR /app
COPY --from=builder /opt/venv /opt/venv

RUN mkdir -p /state && chown 1000:1000 /state && chmod 0750 /state \
    && /opt/venv/bin/python -c "import eod_market_data.mcp_app, centralbank_data, websockets, exchange_calendars"

ARG VERSION=0.0.0
ARG VCS_REF=unknown
ARG BUILD_DATE=unknown
LABEL org.opencontainers.image.title="eod-market-data" \
      org.opencontainers.image.description="Read-only public EOD market-data MCP server (official exchanges, yields, swaps, FX, commodities)" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.source="https://github.com/benjamin-di/eod-market-data" \
      org.opencontainers.image.revision="${VCS_REF}" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.created="${BUILD_DATE}"

ENV PATH="/opt/venv/bin:${PATH}" PYTHONUNBUFFERED=1
USER 1000:1000
EXPOSE 8080
ENTRYPOINT ["eod-data-mcp"]
CMD ["--transport", "http", "--host", "0.0.0.0", "--port", "8080", "--db", "/state/market.db", "--preset", "macro"]
