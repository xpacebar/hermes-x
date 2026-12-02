# ==============================================================================
# Stage 1: Dependency Builder
# ==============================================================================
FROM python:3.12-slim-bookworm AS builder

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /build

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    curl \
    git \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN python -m venv /opt/venv && \
    /opt/venv/bin/pip install --upgrade pip setuptools wheel && \
    /opt/venv/bin/pip install -r requirements.txt

# Install Playwright browser binary
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
RUN /opt/venv/bin/python -m playwright install chromium

# ==============================================================================
# Stage 2: Final Minimal Runtime Image
# ==============================================================================
FROM python:3.12-slim-bookworm AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/opt/venv/bin:$PATH" \
    HERMES_HOME="/app/hermes_home" \
    PYTHONPATH="/app:/app/hermes_home" \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

RUN apt-get update && apt-get install -y --no-install-recommends \
    tini \
    curl \
    git \
    ffmpeg \
    ca-certificates \
    libnss3 \
    libnspr4 \
    libatk1.0-0 \
    libcups2 \
    libdrm2 \
    libxkbcommon0 \
    libxcomposite1 \
    libxdamage1 \
    libxrandr2 \
    libgbm1 \
    libatk-bridge2.0-0 \
    libpango-1.0-0 \
    libasound2 \
    && rm -rf /var/lib/apt/lists/*

# Security: Create unprivileged application user
RUN groupadd -g 1000 hermes && \
    useradd -u 1000 -g hermes -m -s /bin/bash hermes

# Copy virtual environment and Playwright browsers from builder
COPY --from=builder /opt/venv /opt/venv
COPY --from=builder /ms-playwright /ms-playwright
RUN chown -R hermes:hermes /ms-playwright

WORKDIR /app

# Copy application code into image
COPY --chown=hermes:hermes hermes_x/ ./hermes_x/
COPY --chown=hermes:hermes config/ ./config/
COPY --chown=hermes:hermes scripts/ ./scripts/
COPY --chown=hermes:hermes skills/ ./skills/
COPY --chown=hermes:hermes examples/ ./examples/
COPY --chown=hermes:hermes sitecustomize.py ./sitecustomize.py

RUN mkdir -p /app/hermes_home && \
    chown -R hermes:hermes /app

COPY --chown=hermes:hermes entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh /app/scripts/*.sh /app/scripts/*.py

USER hermes

# Health Check verifies gateway API server responsiveness
HEALTHCHECK --interval=30s --timeout=10s --start-period=45s --retries=3 \
  CMD curl -f http://127.0.0.1:8642/health || exit 1

ENTRYPOINT ["/usr/bin/tini", "--", "/entrypoint.sh"]
CMD ["gateway"]

