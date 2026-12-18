#!/bin/bash
# Manual on-demand Vantage database dump. Scheduled snapshots are handled by
# the homelab backup timer; this script is for ad-hoc local dumps.
set -euo pipefail

BACKUP_DIR="${VANTAGE_BACKUP_DIR:-/home/riley/backups/vantage-manual}"
CONTAINER="${VANTAGE_DB_CONTAINER:-vantage-db}"
TIMESTAMP=$(date +%Y%m%d_%H%M%S)
BACKUP_FILE="$BACKUP_DIR/vantage_$TIMESTAMP.dump"

mkdir -p "$BACKUP_DIR"
if docker exec "$CONTAINER" pg_dump -U rainbow -d rainbow -Fc > "$BACKUP_FILE"; then
    chmod 600 "$BACKUP_FILE"
    logger -t vantage-backup "Backup succeeded: vantage_$TIMESTAMP.dump"
else
    rm -f "$BACKUP_FILE"
    logger -t vantage-backup "Backup FAILED"
    exit 1
fi

ls -1t "$BACKUP_DIR"/*.dump 2>/dev/null | tail -n +8 | xargs -r rm --
