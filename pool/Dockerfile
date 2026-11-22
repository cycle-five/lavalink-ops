FROM python:3.12-slim

RUN apt-get update && \
    apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

WORKDIR /app

COPY pyproject.toml .
RUN uv pip install --system --no-cache -r pyproject.toml

COPY app/ app/
COPY scripts/ scripts/

# Non-root user; uid pinned so the data volume can be chowned to match.
RUN useradd -m -u 1001 -U appuser
USER appuser

# 8090 donor pages, 8091 private node API.
EXPOSE 8090 8091

CMD ["python", "-m", "app.main"]
