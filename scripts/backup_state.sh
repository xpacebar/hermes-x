#!/bin/bash
# ==============================================================================
# HERMES X — State Backup & Restoration Utility
# Performs SQLite-consistent online backups and operational state archiving
# ==============================================================================
set -euo pipefail

BACKUP_DIR="${HERMES_BACKUP_DIR:-./backups}"
TIMESTAMP=$(date +%Y%m%d_%H%M%S)

# Parameterized remote backup targets (read from environment or defaults)
REMOTE_HOST="${VPS_HOST:-your-server-ip-or-domain}"
REMOTE_USER="${VPS_USER:-deploy}"
REMOTE_KEY="${VPS_KEY_PATH:-~/.ssh/id_rsa}"
REMOTE_DIR="${VPS_REMOTE_DIR:-/srv/hermes/backups}"

usage() {
    echo "Usage: $0 <backup|restore <backup_archive>|export-hint>"
    echo "Commands:"
    echo "  backup               Create an immediate SQLite-consistent state snapshot"
    echo "  restore <archive>    Restore hermes_home state from a tar.gz backup"
    echo "  export-hint          Display commands for copying backups off-server"
    exit 1
}

if [ $# -lt 1 ]; then
    usage
fi

ACTION="$1"

case "$ACTION" in
    backup)
        mkdir -p "$BACKUP_DIR"
        echo "=== Creating HERMES X Operational State Snapshot ==="

        # Checkpoint active SQLite databases safely without corrupting active WAL files
        if command -v sqlite3 >/dev/null 2>&1; then
            for db in hermes_home/state.db hermes_home/kanban.db hermes_home/cron/executions.db hermes_home/response_store.db; do
                if [ -f "$db" ]; then
                    DB_NAME=$(basename "$db" .db)
                    echo "Flushing WAL and check-pointing $db..."
                    sqlite3 "$db" "PRAGMA wal_checkpoint(TRUNCATE);"
                    sqlite3 "$db" ".backup '$BACKUP_DIR/${DB_NAME}_${TIMESTAMP}.bak'"
                fi
            done
        else
            echo "Notice: sqlite3 CLI not found on host. Relying on tar file snapshot."
        fi

        ARCHIVE_FILE="$BACKUP_DIR/hermes_home_${TIMESTAMP}.tar.gz"
        tar --exclude="*.log" \
            --exclude="cache" \
            --exclude="audio_cache" \
            --exclude="image_cache" \
            --exclude="pastes" \
            --exclude="sandboxes" \
            --exclude="state/*.tmp" \
            -czf "$ARCHIVE_FILE" hermes_home/

        echo "Backup complete: $ARCHIVE_FILE"
        echo "Run '$0 export-hint' to view commands for copying this backup off-server."
        ;;

    restore)
        if [ $# -lt 2 ]; then
            echo "ERROR: Please specify the archive file to restore."
            echo "Usage: $0 restore /path/to/hermes_home_YYYYMMDD_HHMMSS.tar.gz"
            exit 1
        fi
        RESTORE_FILE="$2"
        if [ ! -f "$RESTORE_FILE" ]; then
            echo "ERROR: Restore archive not found: $RESTORE_FILE"
            exit 1
        fi

        echo "WARNING: Restoring will overwrite existing runtime state in hermes_home/."
        read -p "Are you sure you wish to proceed? (yes/no): " CONFIRM
        if [ "$CONFIRM" != "yes" ]; then
            echo "Restore aborted."
            exit 0
        fi

        echo "Stopping containers if running..."
        docker compose -f compose.yaml -f compose.prod.yaml down 2>/dev/null || true

        echo "Extracting $RESTORE_FILE..."
        tar -xzf "$RESTORE_FILE" -C .

        echo "Cleaning up stale lock and temporary files..."
        rm -f hermes_home/*.lock hermes_home/*/*.lock hermes_home/state/*.tmp 2>/dev/null || true

        echo "State restoration complete. Run 'docker compose up -d' to resume services."
        ;;

    export-hint)
        echo "=== Off-Server Backup Guidance (Disaster Recovery) ==="
        echo "Configured VPS Target: ${REMOTE_USER}@${REMOTE_HOST}"
        echo ""
        echo "  # Pull the latest backup archive from your server to your local workstation:"
        echo "  scp -i \"${REMOTE_KEY}\" ${REMOTE_USER}@${REMOTE_HOST}:${REMOTE_DIR}/hermes_home_*.tar.gz ./backups/"
        echo ""
        echo "  # Or via rsync (Linux/macOS):"
        echo "  rsync -avz -e \"ssh -i ${REMOTE_KEY}\" ${REMOTE_USER}@${REMOTE_HOST}:${REMOTE_DIR}/ ./backups/"
        ;;

    *)
        usage
        ;;
esac

