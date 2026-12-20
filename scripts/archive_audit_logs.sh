#!/usr/bin/env bash
# Archive immutable `audit_logs` rows older than AUDIT_LOG_RETENTION_DAYS (default: 30)
# to gzipped JSONL + SHA-256 checksum inside ARCHIVE_DIR.
#
# By default this script is ARCHIVE-ONLY (never modifies audit_logs).
# Passing --prune explicitly lets the PostgreSQL owner role disable
# `trg_audit_logs_prevent_tamper` inside a single transaction, delete only the
# archived rows, re-enable the trigger, and verify row counts.
set -euo pipefail
umask 077

RETENTION_DAYS="${AUDIT_LOG_RETENTION_DAYS:-30}"
ARCHIVE_DIR="${AUDIT_LOG_ARCHIVE_DIR:-./audit-archives}"
DB_CONTAINER="${DB_CONTAINER:-netguard-db-1}"
DB_USER="${POSTGRES_USER:-netguard}"
DB_NAME="${POSTGRES_DB:-netguard}"
PRUNE=false

for arg in "$@"; do
  case "$arg" in
    --prune) PRUNE=true ;;
    *) echo "Usage: $0 [--prune]" >&2; exit 2 ;;
  esac
done

[[ "$RETENTION_DAYS" =~ ^[1-9][0-9]*$ ]] || { echo "ERROR: AUDIT_LOG_RETENTION_DAYS must be a positive integer." >&2; exit 2; }
[[ "$DB_CONTAINER" =~ ^[A-Za-z0-9_.-]+$ ]] || { echo "ERROR: Invalid DB_CONTAINER name." >&2; exit 2; }
[[ "$DB_USER" =~ ^[A-Za-z0-9_-]+$ ]] || { echo "ERROR: Invalid POSTGRES_USER name." >&2; exit 2; }
[[ "$DB_NAME" =~ ^[A-Za-z0-9_-]+$ ]] || { echo "ERROR: Invalid POSTGRES_DB name." >&2; exit 2; }

mkdir -p "$ARCHIVE_DIR"
chmod 700 "$ARCHIVE_DIR"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
CUTOFF="$(date -u -d "${RETENTION_DAYS} days ago" +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || python3 -c "import datetime; print((datetime.datetime.now(datetime.timezone.utc)-datetime.timedelta(days=${RETENTION_DAYS})).isoformat())")"
OUT_FILE="${ARCHIVE_DIR}/audit_logs_before_${STAMP}.jsonl.gz"

echo "Checking audit_logs older than ${RETENTION_DAYS} days (cutoff: ${CUTOFF})..."
ROW_COUNT="$(docker exec -i "$DB_CONTAINER" psql -v ON_ERROR_STOP=1 -v cutoff="$CUTOFF" -U "$DB_USER" -d "$DB_NAME" -tA <<'SQL'
SELECT count(*) FROM audit_logs WHERE created_at < :'cutoff';
SQL
)"
ROW_COUNT="$(echo "$ROW_COUNT" | tr -d '[:space:]')"

if [ "${ROW_COUNT:-0}" -eq 0 ]; then
  echo "No audit_logs rows older than ${RETENTION_DAYS} days."
  exit 0
fi

echo "Archiving ${ROW_COUNT} rows to ${OUT_FILE}..."
docker exec -i "$DB_CONTAINER" psql -v ON_ERROR_STOP=1 -v cutoff="$CUTOFF" -U "$DB_USER" -d "$DB_NAME" -tA <<'SQL' \
  | gzip -9 > "$OUT_FILE"
SELECT row_to_json(t) FROM (SELECT * FROM audit_logs WHERE created_at < :'cutoff' ORDER BY seq ASC NULLS LAST, created_at ASC) t;
SQL
chmod 600 "$OUT_FILE"

if command -v sha256sum >/dev/null 2>&1; then
  sha256sum "$OUT_FILE" > "${OUT_FILE}.sha256"
  chmod 600 "${OUT_FILE}.sha256"
fi

ARCHIVED_LINES="$(gzip -dc "$OUT_FILE" | wc -l | tr -d '[:space:]')"
if [ "$ARCHIVED_LINES" -ne "$ROW_COUNT" ]; then
  echo "ERROR: Expected ${ROW_COUNT} archived lines, got ${ARCHIVED_LINES}. Aborting." >&2
  exit 1
fi
echo "Verified archive: ${OUT_FILE} (${ARCHIVED_LINES} rows)."

if [ "$PRUNE" = true ]; then
  echo "Pruning ${ROW_COUNT} archived rows in a single transaction..."
  docker exec -i "$DB_CONTAINER" psql -v ON_ERROR_STOP=1 -v cutoff="$CUTOFF" -U "$DB_USER" -d "$DB_NAME" <<'SQL'
BEGIN;
ALTER TABLE audit_logs DISABLE TRIGGER trg_audit_logs_prevent_tamper;
DELETE FROM audit_logs WHERE created_at < :'cutoff';
ALTER TABLE audit_logs ENABLE TRIGGER trg_audit_logs_prevent_tamper;
COMMIT;
SQL
  echo "Pruned ${ROW_COUNT} rows and re-enabled trg_audit_logs_prevent_tamper."
else
  echo "Dry-run archive complete (no rows deleted). Re-run with --prune after verifying backup."
fi
