#!/usr/bin/env bash
# Initializes/unseals OpenBao (idempotently), enables audit logging and the
# `netguard-devices` KV v2 mount, applies the least-privilege device-gateway
# policy, configures the `device-gateway` AppRole, and writes OPENBAO_ROLE_ID
# and OPENBAO_SECRET_ID into .env.device-gateway (mode 600) without printing
# any secrets to stdout.
#
# Usage:
#   ./openbao/bootstrap/bootstrap.sh
#
# Optional environment variables:
#   OPENBAO_CONTAINER     (default: netguard-openbao-1)
#   OPENBAO_MOUNT         (default: netguard-devices)
#   BAO_KEY_SHARES        (default: 3)
#   BAO_KEY_THRESHOLD     (default: 2)
#   APPROLE_SECRET_ID_TTL (default: 0; e.g. 720h to enforce 30-day rotation)
#   OPENBAO_INIT_FILE     (default: ./openbao-init-keys.json, gitignored, mode 600)
#   BAO_TOKEN             (if OpenBao is already initialized & unsealed without OPENBAO_INIT_FILE)

set -euo pipefail
umask 077

ROOT_DIR="$(cd "$(dirname "$0")/../.." && pwd)"
OPENBAO_CONTAINER="${OPENBAO_CONTAINER:-netguard-openbao-1}"
OPENBAO_MOUNT="${OPENBAO_MOUNT:-netguard-devices}"
BAO_KEY_SHARES="${BAO_KEY_SHARES:-3}"
BAO_KEY_THRESHOLD="${BAO_KEY_THRESHOLD:-2}"
APPROLE_SECRET_ID_TTL="${APPROLE_SECRET_ID_TTL:-0}"
INIT_FILE="${OPENBAO_INIT_FILE:-${ROOT_DIR}/openbao-init-keys.json}"
POLICY_FILE="${ROOT_DIR}/openbao/policies/device-gateway-policy.hcl"
GW_ENV_FILE="${ROOT_DIR}/.env.device-gateway"
GW_ENV_EXAMPLE="${ROOT_DIR}/.env.device-gateway.example"

[[ "$OPENBAO_CONTAINER" =~ ^[A-Za-z0-9_.-]+$ ]] || { echo "ERROR: Invalid OPENBAO_CONTAINER name." >&2; exit 2; }
[[ "$OPENBAO_MOUNT" =~ ^[A-Za-z0-9_-]+$ ]] || { echo "ERROR: Invalid OPENBAO_MOUNT name." >&2; exit 2; }
[[ "$BAO_KEY_SHARES" =~ ^[1-9][0-9]*$ ]] || { echo "ERROR: BAO_KEY_SHARES must be a positive integer." >&2; exit 2; }
[[ "$BAO_KEY_THRESHOLD" =~ ^[1-9][0-9]*$ ]] || { echo "ERROR: BAO_KEY_THRESHOLD must be a positive integer." >&2; exit 2; }
[ "$BAO_KEY_THRESHOLD" -le "$BAO_KEY_SHARES" ] || { echo "ERROR: BAO_KEY_THRESHOLD cannot exceed BAO_KEY_SHARES." >&2; exit 2; }
[ -f "$POLICY_FILE" ] || { echo "ERROR: Missing policy file ${POLICY_FILE}" >&2; exit 1; }

bao_exec() {
  docker exec -i -e BAO_ADDR=http://127.0.0.1:8200 "$OPENBAO_CONTAINER" bao "$@"
}

bao_auth_exec() {
  docker exec -i -e BAO_ADDR=http://127.0.0.1:8200 -e BAO_TOKEN="$ROOT_TOKEN" "$OPENBAO_CONTAINER" bao "$@"
}

echo "Checking OpenBao status in container '${OPENBAO_CONTAINER}'..."
STATUS_JSON="$(bao_exec status -format=json 2>/dev/null || true)"
if [ -z "$STATUS_JSON" ]; then
  echo "ERROR: Could not reach OpenBao inside '${OPENBAO_CONTAINER}'. Is it running?" >&2
  exit 1
fi

read -r INITIALIZED SEALED < <(python3 -c "
import json, sys
d = json.loads(sys.argv[1])
print(str(d.get('initialized', False)).lower(), str(d.get('sealed', True)).lower())
" "$STATUS_JSON")

if [ "$INITIALIZED" = "false" ]; then
  echo "Initializing OpenBao (shares=${BAO_KEY_SHARES}, threshold=${BAO_KEY_THRESHOLD})..."
  bao_exec operator init \
    -key-shares="$BAO_KEY_SHARES" \
    -key-threshold="$BAO_KEY_THRESHOLD" \
    -format=json > "$INIT_FILE"
  chmod 600 "$INIT_FILE"
  echo "Saved unseal keys and root token to ${INIT_FILE} (mode 600)."
fi

if [ "$SEALED" = "true" ]; then
  echo "Unsealing OpenBao..."
  if [ -f "$INIT_FILE" ]; then
    mapfile -t UNSEAL_KEYS < <(python3 -c "
import json, sys
d = json.load(open(sys.argv[1], encoding='utf-8'))
for k in d.get('unseal_keys_b64', [])[:int(sys.argv[2])]:
    print(k)
" "$INIT_FILE" "$BAO_KEY_THRESHOLD")
    for key in "${UNSEAL_KEYS[@]}"; do
      bao_exec operator unseal "$key" >/dev/null
    done
  else
    for i in $(seq 1 "$BAO_KEY_THRESHOLD"); do
      read -rsp "Enter OpenBao unseal key ${i}/${BAO_KEY_THRESHOLD}: " key
      echo
      bao_exec operator unseal "$key" >/dev/null
    done
  fi
  echo "OpenBao unsealed."
fi

ROOT_TOKEN="${BAO_TOKEN:-}"
if [ -z "$ROOT_TOKEN" ] && [ -f "$INIT_FILE" ]; then
  ROOT_TOKEN="$(python3 -c "import json, sys; print(json.load(open(sys.argv[1], encoding='utf-8')).get('root_token', ''))" "$INIT_FILE")"
fi
if [ -z "$ROOT_TOKEN" ]; then
  read -rsp "Enter OpenBao admin/root token: " ROOT_TOKEN
  echo
fi
[ -n "$ROOT_TOKEN" ] || { echo "ERROR: Empty OpenBao token." >&2; exit 1; }

echo "Configuring audit log, KV v2 mount '${OPENBAO_MOUNT}', policy, and AppRole..."
bao_auth_exec audit list -format=json | python3 -c "
import json, sys
sys.exit(0 if 'file/' in json.load(sys.stdin) else 1)
" || bao_auth_exec audit enable file file_path=/vault/data/audit.log >/dev/null || echo "WARNING: Could not enable file audit device." >&2

bao_auth_exec secrets list -format=json | python3 -c "
import json, sys
sys.exit(0 if f'{sys.argv[1]}/' in json.load(sys.stdin) else 1)
" "$OPENBAO_MOUNT" || bao_auth_exec secrets enable -path="$OPENBAO_MOUNT" -version=2 kv >/dev/null

bao_auth_exec policy write device-gateway - < "$POLICY_FILE" >/dev/null

bao_auth_exec auth list -format=json | python3 -c "
import json, sys
sys.exit(0 if 'approle/' in json.load(sys.stdin) else 1)
" || bao_auth_exec auth enable approle >/dev/null

bao_auth_exec write auth/approle/role/device-gateway \
  token_policies="device-gateway" \
  token_ttl="1h" \
  token_max_ttl="4h" \
  secret_id_ttl="$APPROLE_SECRET_ID_TTL" >/dev/null

ROLE_ID="$(bao_auth_exec read -field=role_id auth/approle/role/device-gateway/role-id)"
SECRET_ID="$(bao_auth_exec write -f -field=secret_id auth/approle/role/device-gateway/secret-id)"

[ -n "$ROLE_ID" ] && [ -n "$SECRET_ID" ] || { echo "ERROR: Failed to obtain AppRole credentials." >&2; exit 1; }

OPENBAO_ROLE_ID="$ROLE_ID" OPENBAO_SECRET_ID="$SECRET_ID" python3 - "$GW_ENV_FILE" "$GW_ENV_EXAMPLE" <<'PY'
import os
import pathlib
import re
import sys

gw_path = pathlib.Path(sys.argv[1])
ex_path = pathlib.Path(sys.argv[2])
role_id = os.environ["OPENBAO_ROLE_ID"]
secret_id = os.environ["OPENBAO_SECRET_ID"]

if gw_path.exists():
    text = gw_path.read_text(encoding="utf-8")
elif ex_path.exists():
    text = ex_path.read_text(encoding="utf-8")
else:
    text = ""

updates = {"OPENBAO_ROLE_ID": role_id, "OPENBAO_SECRET_ID": secret_id}
seen = set()
out_lines = []
for line in text.splitlines():
    m = re.match(r"^([A-Z0-9_]+)=", line)
    if m and m.group(1) in updates:
        key = m.group(1)
        out_lines.append(f"{key}={updates[key]}")
        seen.add(key)
    else:
        out_lines.append(line)

for key, val in updates.items():
    if key not in seen:
        out_lines.append(f"{key}={val}")

tmp = gw_path.with_suffix(gw_path.suffix + ".tmp")
fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w", encoding="utf-8") as fh:
    fh.write("\n".join(out_lines) + "\n")
os.replace(tmp, gw_path)
os.chmod(gw_path, 0o600)
PY

unset ROOT_TOKEN SECRET_ID UNSEAL_KEYS
echo "Updated ${GW_ENV_FILE} with OPENBAO_ROLE_ID and OPENBAO_SECRET_ID (mode 600)."
echo "Next steps:"
echo "  1. Move ${INIT_FILE} to an offline vault/password manager and delete it from this host."
echo "  2. Recreate device-gateway to load the new AppRole credentials:"
echo "     docker compose up -d --force-recreate device-gateway"
