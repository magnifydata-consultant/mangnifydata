# =============================================================================
# MagnifyData (BYOD) — THE application image: backend AND web UI
# =============================================================================
# one folder, one image, one container. The backend modules
# and the web UI (`ui/`: app.py, auth.py, templates/) ship together; the
# container starts the UI on port 5000, and every command runs in the same
# container (`docker compose exec app python <script>.py ...`). This image
# talks to PostgreSQL over the network -- it does NOT bundle a database.
# =============================================================================
# the Debian release is PINNED (bookworm = Debian 12). The plain `python:3.11-slim` tag moved to
# Debian 13, whose Microsoft package list is signed with a key the ODBC step below does not fetch -- the build failed.
# (Phase 3): for a REPRODUCIBLE build, pin the base image by DIGEST. On the build machine:
#   docker pull python:3.11-slim-bookworm
#   docker inspect --format='{{index .RepoDigests 0}}' python:3.11-slim-bookworm
# then replace the line below with:  FROM python:3.11-slim-bookworm@sha256:<the digest>
# (updated deliberately when you choose to move to a newer base). The tag below still builds without that step.
FROM python:3.11-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app

WORKDIR /app

# Install Python dependencies first so this layer is cached across code changes.
# Microsoft ODBC Driver 18 -- SQL Server, Azure SQL and Microsoft Fabric connect through it
# The Debian version is read from the (pinned) base image; Microsoft's list for Debian 12 is the fallback.
# `apt-get upgrade` takes the Debian security updates published since the base image was cut (the
# image scan in CI fails on HIGH findings that already have a fix).
RUN apt-get update && apt-get upgrade -y \
 && apt-get install -y --no-install-recommends curl gnupg ca-certificates unixodbc \
 && curl -fsSL https://packages.microsoft.com/keys/microsoft.asc | gpg --dearmor -o /usr/share/keyrings/microsoft-prod.gpg \
 && . /etc/os-release \
 && (curl -fsSL "https://packages.microsoft.com/config/debian/${VERSION_ID}/prod.list" \
     || curl -fsSL https://packages.microsoft.com/config/debian/12/prod.list) > /etc/apt/sources.list.d/mssql-release.list \
 && apt-get update && ACCEPT_EULA=Y apt-get install -y --no-install-recommends msodbcsql18 \
 && rm -rf /var/lib/apt/lists/*

# the base image's setuptools 79.0.1 BUNDLES jaraco.context 5.3.0 and wheel 0.45.1 (both with known
# vulnerabilities); installing those packages separately would leave the bundled copies. Upgrading setuptools replaces
# them (84.2.1 bundles jaraco.context 6.1.0 and wheel 0.46.3); pkg_resources is still there.
RUN pip install --no-cache-dir --upgrade "pip>=26.0" "setuptools>=84.2.1" "wheel>=0.46.2"
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# libraries added after the base -- their own small step, so the step above stays cached.
COPY requirements-added.txt .
RUN pip install --no-cache-dir -r requirements-added.txt

# tiktoken downloads its encoding file
# (cl100k_base.tiktoken) from openaipublic.blob.core.windows.net on FIRST
# USE, not at install time -- verified failing here in a network-restricted
# build (403). Pre-cached at BUILD time, inside this network-permitting
# stage, so embedding_budget.py's accurate token counting works at runtime
# even when the running container's own egress is restricted. Falls back to
# a conservative chars/2 estimate if this line itself can't reach the network
# (embedding_budget.py handles that -- this is a best-effort optimization,
# not a hard requirement).
ENV TIKTOKEN_CACHE_DIR=/opt/tiktoken_cache
RUN mkdir -p "$TIKTOKEN_CACHE_DIR" && \
    python -c "import tiktoken; tiktoken.get_encoding('cl100k_base')" || \
    echo "tiktoken encoding pre-cache failed (no network access at build time?) -- embedding_budget.py will use its chars/2 fallback estimate at runtime."

# Then copy the actual application code.
COPY . .

RUN chmod +x docker/entrypoint.sh \
    && useradd --create-home --shell /bin/bash byod \
    && chown -R byod:byod /app

# Run as an unprivileged user in production; local dev via docker-compose.yml
# (which bind-mounts the repo over this) is unaffected either way.
USER byod

ENTRYPOINT ["docker/entrypoint.sh"]

# the container runs the web UI; commands run beside it
# with `docker compose exec app python <script>.py ...`.
# served by gunicorn (docker/start_web.sh), not Flask's development server.
EXPOSE 5000
CMD ["bash", "docker/start_web.sh"]
