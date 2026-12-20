#!/usr/bin/env bash
# NetGuard One-Command Portable Deployment Script
# Usage:
#   ./deploy.sh                         # Generate secure .env (if missing) & start stack
#   ./deploy.sh --lan-ip 192.168.1.50   # Expose frontend & ntfy on a LAN IP (keeps DB/API local)
#   ./deploy.sh --domain netguard.local # Also configure URLs/CORS for your domain
#   ./deploy.sh --env prod              # Set ENVIRONMENT=prod (default: prod)
#   ./deploy.sh --force                 # Regenerate .env secrets (backs up old .env first)
#   ./deploy.sh --no-start              # Only generate/validate .env without starting Docker

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

DOMAIN=""
LAN_IP=""
ENV_NAME="prod"
FORCE=0
NO_START=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --domain)
      DOMAIN="${2:-}"
      shift 2
      ;;
    --lan-ip)
      LAN_IP="${2:-}"
      shift 2
      ;;
    --env)
      ENV_NAME="${2:-prod}"
      shift 2
      ;;
    --force)
      FORCE=1
      shift
      ;;
    --no-start)
      NO_START=1
      shift
      ;;
    -h|--help)
      sed -n '2,9p' "$0"
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 1
      ;;
  esac
done

require_cmd() {
  if ! command -v "$1" >/dev/null 2>&1; then
    echo "Error: required command '$1' not found." >&2
    exit 1
  fi
}

require_cmd docker
require_cmd python3

if ! docker compose version >/dev/null 2>&1; then
  echo "Error: 'docker compose' plugin is required." >&2
  exit 1
fi

if [[ ! -f ".env.example" ]]; then
  echo "Error: .env.example not found in $SCRIPT_DIR" >&2
  exit 1
fi

# Generate cryptographically secure secrets safely via Python's secrets module
gen_env() {
  python3 - "$ENV_NAME" "$DOMAIN" <<'PYEOF'
import base64
import os
import re
import secrets
import sys
from pathlib import Path

env_name = sys.argv[1] or "prod"
domain = (sys.argv[2] or "").strip().rstrip("/")

def rand_pw(nbytes: int = 24) -> str:
    # URL-safe alphanumeric + '-_' avoids shell/URI escaping issues in DSNs
    return secrets.token_urlsafe(nbytes)

def rand_hex(nbytes: int = 32) -> str:
    return secrets.token_hex(nbytes)

def fernet_key() -> str:
    return base64.urlsafe_b64encode(os.urandom(32)).decode("ascii")

def vapid_keys() -> tuple[str, str]:
    try:
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives import serialization
        priv = ec.generate_private_key(ec.SECP256R1())
        priv_bytes = priv.private_numbers().private_value.to_bytes(32, "big")
        pub_bytes = priv.public_key().public_bytes(
            encoding=serialization.Encoding.X962,
            format=serialization.PublicFormat.UncompressedPoint,
        )
        return (
            base64.urlsafe_b64encode(pub_bytes).rstrip(b"=").decode("ascii"),
            base64.urlsafe_b64encode(priv_bytes).rstrip(b"=").decode("ascii"),
        )
    except Exception:
        # Optional: operator can populate VAPID keys later if cryptography isn't installed on host
        return ("", "")

pub_vapid, priv_vapid = vapid_keys()

overrides = {
    "ENVIRONMENT": env_name,
    "SECRET_KEY": rand_hex(32),
    "SECRET_ENCRYPTION_KEY": fernet_key(),
    "DEVICE_JOB_SIGNING_KEY": rand_hex(32),
    "POSTGRES_PASSWORD": rand_pw(24),
    "NETGUARD_APP_DB_PASSWORD": rand_pw(24),
    "NATS_SYS_PASSWORD": rand_pw(24),
    "NATS_API_PASSWORD": rand_pw(24),
    "NATS_GATEWAY_PASSWORD": rand_pw(24),
    "NATS_AUDIT_PASSWORD": rand_pw(24),
    "GRAFANA_ADMIN_PASSWORD": rand_pw(20),
    "KEYCLOAK_DB_PASSWORD": rand_pw(24),
    "KEYCLOAK_ADMIN_PASSWORD": rand_pw(20),
}
if pub_vapid and priv_vapid:
    overrides["VAPID_PUBLIC_KEY"] = pub_vapid
    overrides["VAPID_PRIVATE_KEY"] = priv_vapid

if domain:
    scheme = "http" if domain.startswith("localhost") or domain.startswith("127.") else "https"
    clean_host = re.sub(r"^https?://", "", domain)
    base_url = f"{scheme}://{clean_host}"
    overrides["FRONTEND_URL"] = base_url
    overrides["API_BASE_URL"] = f"{base_url}/api"
    overrides["CORS_ALLOWED_ORIGINS"] = base_url
    overrides["NTFY_PUBLIC_URL"] = f"{base_url}:8090"

lines = Path(".env.example").read_text(encoding="utf-8").splitlines()
out = []
seen = set()
for line in lines:
    m = re.match(r"^([A-Z0-9_]+)=(.*)$", line)
    if m and m.group(1) in overrides:
        k = m.group(1)
        out.append(f"{k}={overrides[k]}")
        seen.add(k)
    else:
        out.append(line)

for k, v in overrides.items():
    if k not in seen:
        out.append(f"{k}={v}")

tmp = Path(".env.tmp")
fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w", encoding="utf-8") as fh:
    fh.write("\n".join(out) + "\n")
os.replace(tmp, ".env")
print(f"Generated .env with mode 0600 ({len(overrides)} randomized settings).")
if not pub_vapid:
    print("Note: host Python lacks 'cryptography'; VAPID keys left blank (optional browser push).")
PYEOF
}

if [[ -f ".env" && "$FORCE" -eq 0 ]]; then
  echo "Existing .env found — preserving current secrets (use --force to regenerate)."
  chmod 600 .env
else
  if [[ -f ".env" && "$FORCE" -eq 1 ]]; then
    BACKUP=".env.bak.$(date +%Y%m%d%H%M%S)"
    cp -p .env "$BACKUP"
    chmod 600 "$BACKUP"
    echo "Backed up previous .env to $BACKUP"
  fi
  gen_env
fi

apply_lan_ip() {
  python3 - "$LAN_IP" <<'PYEOF'
import ipaddress
import os
import re
import sys
from pathlib import Path

raw_ip = sys.argv[1].strip()
try:
    ipaddress.ip_address(raw_ip)
except ValueError:
    print(f"Error: invalid IP address for --lan-ip: {raw_ip}", file=sys.stderr)
    sys.exit(1)

env_path = Path(".env")
lines = env_path.read_text(encoding="utf-8").splitlines()
kv = {}
for line in lines:
    m = re.match(r"^([A-Z0-9_]+)=(.*)$", line)
    if m:
        kv[m.group(1)] = m.group(2)

fe_port = kv.get("FRONTEND_PORT") or "6001"
ntfy_port = kv.get("NTFY_PORT") or "8090"

updates = {
    "FRONTEND_BIND": "0.0.0.0",
    "NTFY_BIND": "0.0.0.0",
    "FRONTEND_URL": f"http://{raw_ip}:{fe_port}",
    "API_BASE_URL": f"http://{raw_ip}:{fe_port}/api",
    "CORS_ALLOWED_ORIGINS": f"http://{raw_ip}:{fe_port}",
    "NTFY_PUBLIC_URL": f"http://{raw_ip}:{ntfy_port}",
}

out = []
seen = set()
for line in lines:
    m = re.match(r"^([A-Z0-9_]+)=(.*)$", line)
    if m and m.group(1) in updates:
        k = m.group(1)
        out.append(f"{k}={updates[k]}")
        seen.add(k)
    else:
        out.append(line)
for k, v in updates.items():
    if k not in seen:
        out.append(f"{k}={v}")

tmp = Path(".env.tmp")
fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w", encoding="utf-8") as fh:
    fh.write("\n".join(out) + "\n")
os.replace(tmp, env_path)
print(f"Configured LAN IP access for {raw_ip} (frontend :{fe_port}, ntfy :{ntfy_port}).")
print("Database, Redis, NATS, VictoriaMetrics, and API remain bound to 127.0.0.1.")
PYEOF
}

if [[ -n "$LAN_IP" ]]; then
  apply_lan_ip
fi

echo "Validating docker-compose configuration..."
docker compose config --quiet

if [[ "$NO_START" -eq 1 ]]; then
  echo "Validation complete (--no-start specified)."
  exit 0
fi

echo "Building and starting NetGuard stack..."
docker compose up -d --build

echo "Waiting for API health check..."
API_PORT="$(grep -E '^API_PORT=' .env | head -n1 | cut -d= -f2 || true)"
API_PORT="${API_PORT:-8000}"
FRONTEND_PORT="$(grep -E '^FRONTEND_PORT=' .env | head -n1 | cut -d= -f2 || true)"
FRONTEND_PORT="${FRONTEND_PORT:-6001}"

for i in $(seq 1 30); do
  if curl -fsS "http://localhost:${API_PORT}/health" >/dev/null 2>&1; then
    echo "NetGuard is healthy!"
    break
  fi
  sleep 2
done

ACCESS_URL="http://localhost:${FRONTEND_PORT}"
if [[ -n "$LAN_IP" ]]; then
  ACCESS_URL="http://${LAN_IP}:${FRONTEND_PORT}"
fi

cat <<EOF

Deployment complete:
  Frontend : ${ACCESS_URL}
  API      : http://localhost:${API_PORT}/health (internal)
  Secrets  : stored securely in .env (permissions 0600 — never commit to git)

Next steps:
  - Put NetGuard behind a TLS reverse proxy (Nginx / Caddy / Traefik) for HTTPS.
  - Keep ntfy (:8090) internal or protected by auth/firewall rules.
  - Review generated credentials inside .env securely on the host.
EOF
