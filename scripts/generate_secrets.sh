#!/usr/bin/env bash
# Generates real values for every secret placeholder in .env.example and
# .env.device-gateway.example.
#
# Usage:
#   ./scripts/generate_secrets.sh            # prints values to stdout
#   ./scripts/generate_secrets.sh --write    # writes .env + .env.device-gateway

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT_DIR"

fernet_key() {
  python3 -c "import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())"
}

urlsafe_secret() {
  python3 -c "import secrets; print(secrets.token_urlsafe(36))"
}

SECRET_KEY="$(urlsafe_secret)"
SECRET_ENCRYPTION_KEY="$(fernet_key)"
DEVICE_CREDENTIAL_ENCRYPTION_KEY="$(fernet_key)"
DEVICE_JOB_SIGNING_KEY="$(urlsafe_secret)"
POSTGRES_PASSWORD="$(urlsafe_secret)"
NETGUARD_APP_DB_PASSWORD="$(urlsafe_secret)"
NATS_SYS_PASSWORD="$(urlsafe_secret)"
NATS_API_PASSWORD="$(urlsafe_secret)"
NATS_GATEWAY_PASSWORD="$(urlsafe_secret)"
NATS_AUDIT_PASSWORD="$(urlsafe_secret)"
GRAFANA_ADMIN_PASSWORD="$(urlsafe_secret)"
KEYCLOAK_DB_PASSWORD="$(urlsafe_secret)"
KEYCLOAK_ADMIN_PASSWORD="$(urlsafe_secret)"
FABRIC_GATEWAY_API_KEY="$(urlsafe_secret)"

if [ "${1:-}" = "--write" ]; then
  if [ -f .env ] || [ -f .env.device-gateway ]; then
    echo "Refusing to overwrite an existing .env / .env.device-gateway." >&2
    echo "Delete them first if you really want fresh values." >&2
    exit 1
  fi

  sed \
    -e "s#^SECRET_KEY=.*#SECRET_KEY=${SECRET_KEY}#" \
    -e "s#^SECRET_ENCRYPTION_KEY=.*#SECRET_ENCRYPTION_KEY=${SECRET_ENCRYPTION_KEY}#" \
    -e "s#^DEVICE_JOB_SIGNING_KEY=.*#DEVICE_JOB_SIGNING_KEY=${DEVICE_JOB_SIGNING_KEY}#" \
    -e "s#^POSTGRES_PASSWORD=.*#POSTGRES_PASSWORD=${POSTGRES_PASSWORD}#" \
    -e "s#^NETGUARD_APP_DB_PASSWORD=.*#NETGUARD_APP_DB_PASSWORD=${NETGUARD_APP_DB_PASSWORD}#" \
    -e "s#^NATS_SYS_PASSWORD=.*#NATS_SYS_PASSWORD=${NATS_SYS_PASSWORD}#" \
    -e "s#^NATS_API_PASSWORD=.*#NATS_API_PASSWORD=${NATS_API_PASSWORD}#" \
    -e "s#^NATS_GATEWAY_PASSWORD=.*#NATS_GATEWAY_PASSWORD=${NATS_GATEWAY_PASSWORD}#" \
    -e "s#^NATS_AUDIT_PASSWORD=.*#NATS_AUDIT_PASSWORD=${NATS_AUDIT_PASSWORD}#" \
    -e "s#^GRAFANA_ADMIN_PASSWORD=.*#GRAFANA_ADMIN_PASSWORD=${GRAFANA_ADMIN_PASSWORD}#" \
    -e "s#^KEYCLOAK_DB_PASSWORD=.*#KEYCLOAK_DB_PASSWORD=${KEYCLOAK_DB_PASSWORD}#" \
    -e "s#^KEYCLOAK_ADMIN_PASSWORD=.*#KEYCLOAK_ADMIN_PASSWORD=${KEYCLOAK_ADMIN_PASSWORD}#" \
    -e "s#^FABRIC_GATEWAY_API_KEY=.*#FABRIC_GATEWAY_API_KEY=${FABRIC_GATEWAY_API_KEY}#" \
    .env.example > .env

  sed \
    -e "s#^DEVICE_CREDENTIAL_ENCRYPTION_KEY=.*#DEVICE_CREDENTIAL_ENCRYPTION_KEY=${DEVICE_CREDENTIAL_ENCRYPTION_KEY}#" \
    .env.device-gateway.example > .env.device-gateway

  chmod 600 .env .env.device-gateway
  echo "Wrote .env and .env.device-gateway with real generated secrets (mode 600)."
else
  cat <<EOF
# --- Put these in .env ---
SECRET_KEY=${SECRET_KEY}
SECRET_ENCRYPTION_KEY=${SECRET_ENCRYPTION_KEY}
DEVICE_JOB_SIGNING_KEY=${DEVICE_JOB_SIGNING_KEY}
POSTGRES_PASSWORD=${POSTGRES_PASSWORD}
NETGUARD_APP_DB_PASSWORD=${NETGUARD_APP_DB_PASSWORD}
NATS_SYS_PASSWORD=${NATS_SYS_PASSWORD}
NATS_API_PASSWORD=${NATS_API_PASSWORD}
NATS_GATEWAY_PASSWORD=${NATS_GATEWAY_PASSWORD}
NATS_AUDIT_PASSWORD=${NATS_AUDIT_PASSWORD}
GRAFANA_ADMIN_PASSWORD=${GRAFANA_ADMIN_PASSWORD}
KEYCLOAK_DB_PASSWORD=${KEYCLOAK_DB_PASSWORD}
KEYCLOAK_ADMIN_PASSWORD=${KEYCLOAK_ADMIN_PASSWORD}
FABRIC_GATEWAY_API_KEY=${FABRIC_GATEWAY_API_KEY}

# --- Put this in .env.device-gateway ---
DEVICE_CREDENTIAL_ENCRYPTION_KEY=${DEVICE_CREDENTIAL_ENCRYPTION_KEY}
EOF
fi