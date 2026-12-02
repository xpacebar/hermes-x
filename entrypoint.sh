#!/bin/bash
set -e

echo "=== HERMES X Container Initializing ==="
echo "Runtime: Linux $(uname -r) | Architecture: $(uname -m)"
echo "Target HERMES_HOME: $HERMES_HOME"

# 1. Ensure required runtime subdirectories exist in HERMES_HOME
mkdir -p "$HERMES_HOME/cron" "$HERMES_HOME/memories" "$HERMES_HOME/sessions" "$HERMES_HOME/skills"

# 2. Database Pre-Flight Check & WAL Verification
for db in "$HERMES_HOME/state.db" "$HERMES_HOME/kanban.db" "$HERMES_HOME/cron/executions.db"; do
    if [ -f "$db" ]; then
        echo "Validating SQLite integrity: $(basename "$db")..."
        python -c "import sqlite3; conn=sqlite3.connect('$db'); res=conn.execute('PRAGMA integrity_check;').fetchone()[0]; assert res == 'ok', f'Integrity failed: {res}'"
    fi
done

# 3. Command Dispatch
case "$1" in
    gateway)
        echo "Starting HERMES X Gateway (Telegram, REST API, Cron)..."
        exec python -m hermes_cli.main gateway run
        ;;
    cli)
        shift
        echo "Starting HERMES X Interactive CLI Console..."
        exec python -m hermes_cli.main "$@"
        ;;
    test)
        echo "Executing Automated Verification Suite..."
        exec python /app/scripts/verify_environment.py
        ;;
    *)
        exec "$@"
        ;;
esac

