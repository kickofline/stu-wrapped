# Base and uv are pinned by digest (multi-arch indexes; the server is arm64). To update,
# resolve new digests with `docker buildx imagetools inspect <image>:<tag>`.
FROM ghcr.io/astral-sh/uv:0.13.9@sha256:d3b601f0c7b118bc1753febf7c41cc80981df678445e0254284eecf84db79a7d AS uv
FROM python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b

COPY --from=uv /uv /usr/local/bin/uv

WORKDIR /app

# curl: Coolify's deploy health check runs `curl http://localhost:8000/healthz` inside the
# container and rolls back to the old container when it fails.
RUN apt-get update && apt-get upgrade -y \
    && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/* \
    && python -m pip uninstall -y pip

# The app runs as an unprivileged user. Its persistent volume (/app/data) must be owned
# by this uid: chown -R 10001:10001 the volume once when moving from a root image.
RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --home-dir /app --no-create-home app

# Install Python packages exactly as locked, against the image's own Python
COPY pyproject.toml uv.lock ./
RUN UV_PYTHON_DOWNLOADS=never uv sync --frozen --no-dev --no-cache

# Copy application source (root-owned and read-only for the app user)
COPY . .

RUN mkdir -p data && chown app:app data

USER app

ENV PORT=8000
EXPOSE 8000

HEALTHCHECK --interval=10s --timeout=5s --start-period=20s --retries=3 \
    CMD ["curl", "-fsS", "-o", "/dev/null", "http://127.0.0.1:8000/healthz"]

# Settings (one worker, eight threads, job recovery at boot) live in gunicorn.conf.py
CMD [".venv/bin/gunicorn", "app:app"]
