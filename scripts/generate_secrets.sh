#!/usr/bin/env bash
# Generates real values for every secret placeholder in .env.example and
# .env.device-gateway.example (including WIRESHARK_PASSWORD).
#
# Note: OPENBAO_ROLE_ID and OPENBAO_SECRET_ID are NOT fabricated here because
# OpenBao itself must issue them. After starting OpenBao, run:
#   ./openbao/bootstrap/bootstrap.sh
#
# Usage:
#   ./scripts/generate_secrets.sh            # prints generated secrets to stdout
#   ./scripts/generate_secrets.sh --write    # creates fresh .env + .env.device-gateway (refuses if present)
#   ./scripts/generate_secrets.sh --sync     # appends missing keys & fills empty/placeholder secrets safely

set -euo pipefail
umask 077

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
MODE="${1:-stdout}"

case "$MODE" in
  stdout|--write|--sync) ;;
  *)
    echo "Usage: $0 [--write|--sync]" >&2
    exit 2
    ;;
esac

python3 - "$ROOT_DIR" "$MODE" <<'PY'
import base64
import os
import pathlib
import re
import secrets
import sys

root = pathlib.Path(sys.argv[1])
mode = sys.argv[2]

env_example = root / ".env.example"
gw_example = root / ".env.device-gateway.example"
env_file = root / ".env"
gw_file = root / ".env.device-gateway"

def fernet_key() -> str:
    return base64.urlsafe_b64encode(os.urandom(32)).decode()

def urlsafe_secret() -> str:
    return secrets.token_urlsafe(36)

ENV_SECRETS = {
    "SECRET_KEY": urlsafe_secret,
    "SECRET_ENCRYPTION_KEY": fernet_key,
    "DEVICE_JOB_SIGNING_KEY": urlsafe_secret,
    "POSTGRES_PASSWORD": urlsafe_secret,
    "NETGUARD_APP_DB_PASSWORD": urlsafe_secret,
    "NATS_SYS_PASSWORD": urlsafe_secret,
    "NATS_API_PASSWORD": urlsafe_secret,
    "NATS_GATEWAY_PASSWORD": urlsafe_secret,
    "NATS_AUDIT_PASSWORD": urlsafe_secret,
    "GRAFANA_ADMIN_PASSWORD": urlsafe_secret,
    "KEYCLOAK_DB_PASSWORD": urlsafe_secret,
    "KEYCLOAK_ADMIN_PASSWORD": urlsafe_secret,
    "FABRIC_GATEWAY_API_KEY": urlsafe_secret,
    "WIRESHARK_PASSWORD": urlsafe_secret,
}

GW_SECRETS = {
    "DEVICE_CREDENTIAL_ENCRYPTION_KEY": fernet_key,
}

KV_RE = re.compile(r"^([A-Z0-9_]+)=(.*)$")

def parse_kv_lines(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in text.splitlines():
        m = KV_RE.match(line)
        if m:
            values[m.group(1)] = m.group(2)
    return values

def is_placeholder(val: str) -> bool:
    s = val.strip().strip('"').strip("'")
    return s == "" or s.startswith("change-me-")

def write_secure(path: pathlib.Path, content: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(content)
    os.replace(tmp, path)
    os.chmod(path, 0o600)

def render_from_example(example_text: str, secret_gens: dict[str, object]) -> tuple[str, list[str]]:
    out_lines: list[str] = []
    filled: list[str] = []
    for line in example_text.splitlines():
        m = KV_RE.match(line)
        if m and m.group(1) in secret_gens:
            key = m.group(1)
            out_lines.append(f"{key}={secret_gens[key]()}")
            filled.append(key)
        else:
            out_lines.append(line)
    return "\n".join(out_lines) + "\n", filled

def sync_file(example_path: pathlib.Path, target_path: pathlib.Path, secret_gens: dict[str, object]) -> tuple[list[str], list[str]]:
    example_text = example_path.read_text(encoding="utf-8")
    if not target_path.exists():
        rendered, filled = render_from_example(example_text, secret_gens)
        write_secure(target_path, rendered)
        return list(parse_kv_lines(example_text).keys()), filled

    existing_text = target_path.read_text(encoding="utf-8")
    existing_kv = parse_kv_lines(existing_text)
    example_kv = parse_kv_lines(example_text)

    out_lines: list[str] = []
    filled: list[str] = []
    for line in existing_text.splitlines():
        m = KV_RE.match(line)
        if m and m.group(1) in secret_gens and is_placeholder(m.group(2)):
            key = m.group(1)
            out_lines.append(f"{key}={secret_gens[key]()}")
            filled.append(key)
        else:
            out_lines.append(line)

    added: list[str] = []
    missing_lines: list[str] = []
    for key, default_val in example_kv.items():
        if key not in existing_kv:
            if key in secret_gens:
                missing_lines.append(f"{key}={secret_gens[key]()}")
                filled.append(key)
            else:
                missing_lines.append(f"{key}={default_val}")
            added.append(key)

    if missing_lines:
        if out_lines and out_lines[-1] != "":
            out_lines.append("")
        out_lines.append(f"# --- Synced from {example_path.name} ---")
        out_lines.extend(missing_lines)

    write_secure(target_path, "\n".join(out_lines) + "\n")
    return added, filled

if mode == "stdout":
    print("# --- Put these in .env ---")
    for k, gen in ENV_SECRETS.items():
        print(f"{k}={gen()}")
    print()
    print("# --- Put this in .env.device-gateway ---")
    for k, gen in GW_SECRETS.items():
        print(f"{k}={gen()}")
    print()
    print("# Note: OPENBAO_ROLE_ID and OPENBAO_SECRET_ID are issued by OpenBao via ./openbao/bootstrap/bootstrap.sh")
elif mode == "--write":
    if env_file.exists() or gw_file.exists():
        print("Refusing to overwrite an existing .env / .env.device-gateway.", file=sys.stderr)
        print("Use --sync to add missing keys & fill placeholders without overwriting existing values.", file=sys.stderr)
        sys.exit(1)
    env_rendered, env_filled = render_from_example(env_example.read_text(encoding="utf-8"), ENV_SECRETS)
    gw_rendered, gw_filled = render_from_example(gw_example.read_text(encoding="utf-8"), GW_SECRETS)
    write_secure(env_file, env_rendered)
    write_secure(gw_file, gw_rendered)
    print(f"Wrote .env ({len(env_filled)} secrets generated) and .env.device-gateway ({len(gw_filled)} secret generated) with mode 600.")
    print("Note: OPENBAO_ROLE_ID and OPENBAO_SECRET_ID remain empty until you run ./openbao/bootstrap/bootstrap.sh against a running OpenBao container.")
elif mode == "--sync":
    env_added, env_filled = sync_file(env_example, env_file, ENV_SECRETS)
    gw_added, gw_filled = sync_file(gw_example, gw_file, GW_SECRETS)
    print(f".env: added {len(env_added)} missing key(s), generated {len(env_filled)} secret(s) (mode 600).")
    if env_added:
        print(f"  added: {', '.join(env_added)}")
    if env_filled:
        print(f"  generated: {', '.join(env_filled)}")
    print(f".env.device-gateway: added {len(gw_added)} missing key(s), generated {len(gw_filled)} secret(s) (mode 600).")
    if gw_added:
        print(f"  added: {', '.join(gw_added)}")
    if gw_filled:
        print(f"  generated: {', '.join(gw_filled)}")
    gw_kv = parse_kv_lines(gw_file.read_text(encoding="utf-8"))
    if not gw_kv.get("OPENBAO_ROLE_ID", "").strip() or not gw_kv.get("OPENBAO_SECRET_ID", "").strip():
        print("Note: OPENBAO_ROLE_ID / OPENBAO_SECRET_ID are still empty. Start OpenBao and run ./openbao/bootstrap/bootstrap.sh to populate them.")
PY