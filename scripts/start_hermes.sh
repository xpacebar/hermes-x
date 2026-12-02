#!/bin/bash
# ==============================================================================
# HERMES X — Interactive Agent Launcher (Linux / macOS Launcher)
# ==============================================================================
set -euo pipefail

MODE="${1:-dev}"
shift || true

if [ "$MODE" = "prod" ]; then
    COMPOSE_FILES=("-f" "compose.yaml" "-f" "compose.prod.yaml")
    MODE_LABEL="PRODUCTION"
else
    COMPOSE_FILES=("-f" "compose.yaml" "-f" "compose.dev.yaml")
    MODE_LABEL="DEVELOPMENT"
fi

echo "================================================="
echo "         HERMES X — INTERACTIVE CLI LAUNCHER     "
echo "         Mode: $MODE_LABEL                       "
echo "================================================="

if ! docker ps --filter "name=^/hermes-x$" --format "{{.Names}}" | grep -q "hermes-x"; then
    echo "Starting HERMES X container in background..."
    docker compose "${COMPOSE_FILES[@]}" up -d
    sleep 3
fi

echo "Connecting to HERMES X interactive CLI..."
if [ $# -gt 0 ]; then
    docker compose "${COMPOSE_FILES[@]}" exec -it hermes python -m hermes_cli.main "$@"
else
    docker compose "${COMPOSE_FILES[@]}" exec -it hermes python -m hermes_cli.main --cli
fi

