"""Device credential retrieval service.

Previously the deployment pipeline hardcoded `password=""` with a comment
that real credentials "come from a secret store, not stored in DB" -- but
nothing ever actually fetched them, so every real deployment would fail
Netmiko auth. This service is that missing lookup.

Interface is intentionally tiny (one function) so swapping the backing
store is a one-file change:

  - Prototype / dev: environment variables, one per `ssh_credential_ref`,
    named `NETGUARD_CRED_<REF>` (ref is upper-cased, non-alnum -> "_").
    This keeps real passwords out of the database and out of source control
    (they live in .env / the process environment) without standing up a
    real secrets backend for local development.
  - Production: swap `_fetch_from_env` for a call to Vault, AWS Secrets
    Manager, or Azure Key Vault, keyed by the same `ssh_credential_ref`.
    Callers (pipeline_service) don't need to change.

The DB-encrypted path (Device.ssh_password_encrypted / snmp_*_encrypted,
set via POST /devices/{id}/ssh-credentials and /snmp-credentials, Fernet
encryption via app.core.crypto) is always tried first and is the intended
storage for real deployments -- it's the only option here where the
secret at rest is actually encrypted. The env-var path is a legacy
fallback: env vars are visible to anything that can read the process
environment (docker inspect, /proc/<pid>/environ, a compose file checked
into a repo, CI logs that happen to dump env), so resolving a credential
that way in production is logged as a warning to surface devices that
still need migrating to the encrypted DB path.
"""
import logging
import os
import re
from collections import Counter
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.core import crypto
from app.core.config import settings
from app.models.device import Device, DeviceVendor

logger = logging.getLogger("netguard.credential_service")

# Below this many same-vendor devices sharing a ref, a suggestion is more
# likely coincidence (one device someone happened to name the same way)
# than an actual fleet-wide "profile" worth defaulting a brand-new,
# unauthenticated discovered host into. Two independent devices already
# agreeing is a low bar deliberately -- most sites don't have huge same-
# vendor fleets to begin with, and the suggestion is always a pre-fill an
# operator reviews before import, never an auto-apply.
MIN_SAMPLE_SIZE_FOR_SUGGESTION = 2

# Default rotation policy: credentials older than this are considered
# "overdue" and older than (policy - warning window) are "due soon".
# Overridable via settings.CREDENTIAL_ROTATION_POLICY_DAYS if defined,
# so ops can tighten/loosen this per environment without a code change.
DEFAULT_ROTATION_POLICY_DAYS = getattr(settings, "CREDENTIAL_ROTATION_POLICY_DAYS", 90)
DEFAULT_WARNING_WINDOW_DAYS = getattr(settings, "CREDENTIAL_ROTATION_WARNING_DAYS", 14)


class CredentialNotFoundError(Exception):
    """Raised when a device has no resolvable credential in the secret store."""


def _env_key(credential_ref: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9]", "_", credential_ref.strip()).upper()
    return f"NETGUARD_CRED_{slug}"


def _fetch_from_env(credential_ref: str) -> str | None:
    return os.environ.get(_env_key(credential_ref))


def _warn_env_fallback_in_production(*, device: Device, label: str) -> None:
    if settings.ENVIRONMENT == "production":
        logger.warning(
            "%s credential for device '%s' resolved via legacy env-var fallback "
            "(NETGUARD_CRED_*) instead of the encrypted DB path in production. "
            "Env vars are visible to anything with process/container access -- "
            "migrate this device to the encrypted credential (POST "
            "/devices/%s/%s-credentials) when convenient.",
            label, device.hostname, device.id, label.lower(),
        )


def _fetch_dev_default() -> str | None:
    """Dev-only fallback used when a device's specific ref has no matching
    NETGUARD_CRED_<REF> entry.

    GNS3 lab bootstrap (app.api.gns3._slug_cred_ref) mints a fresh
    ssh_credential_ref per node (e.g. "gns3-ciscoiosvl2-1"), so every newly
    bootstrapped lab device needs its own env var or it 404s/500s on
    config read until someone manually adds one. Lab images conventionally
    all share one login, so in development we fall back to a single
    NETGUARD_CRED_DEFAULT instead of forcing a per-node env entry.
    Never applied outside ENVIRONMENT=development, so production behavior
    (fail loudly on an unmapped credential) is unchanged.
    """
    if settings.ENVIRONMENT != "development":
        return None
    return os.environ.get("NETGUARD_CRED_DEFAULT")


def _try_openbao(credential_ref: str | None) -> str | None:
    """Attempts to resolve `credential_ref` via OpenBao (Section 4). Returns
    None (never raises) if OpenBao isn't configured in this process, the ref
    is unset, or the read fails for any reason -- callers fall through to
    the legacy DB-Fernet / env-var chain below. This is deliberately
    fail-open-to-the-next-method rather than fail-closed: during migration,
    a device that hasn't been moved into OpenBao yet must keep working via
    its existing DB-encrypted credential, not start failing outright.

    Only ever returns something in a process that actually has
    OPENBAO_ROLE_ID/OPENBAO_SECRET_ID configured -- see
    app.device_gateway.openbao_client.get_client(). In practice that's
    only the device-gateway container; calling this from the API process
    is a no-op because get_client() returns None there.
    """
    if not credential_ref:
        return None
    try:
        from app.device_gateway import openbao_client
    except ImportError:
        return None
    client = openbao_client.get_client()
    if client is None:
        return None
    try:
        secret = client.read_device_credential(credential_ref)
    except openbao_client.OpenBaoSecretNotFoundError:
        return None
    except openbao_client.OpenBaoError:
        logger.warning("credential_service: OpenBao read failed for ref '%s'; falling back", credential_ref, exc_info=True)
        return None
    return secret.get("password") or secret.get("value")


def _try_aws_secrets_manager(credential_ref: str | None, field_names: tuple[str, ...] = ("password", "value", "api_token")) -> str | None:
    """Resolve `credential_ref` from AWS Secrets Manager when enabled."""
    if not credential_ref or not getattr(settings, "AWS_SECRETS_MANAGER_ENABLED", False):
        return None
    from app.services import aws_service

    prefix = (getattr(settings, "AWS_SECRETS_MANAGER_PREFIX", "netguard/devices/") or "").rstrip("/")
    secret_id = f"{prefix}/{credential_ref}" if prefix and not credential_ref.startswith(prefix) else credential_ref
    secret = aws_service.get_secret_value(secret_id)
    if isinstance(secret, str):
        return secret
    if isinstance(secret, dict):
        for key in field_names:
            val = secret.get(key)
            if val:
                return str(val)
    return None


def get_ssh_password(device: Device) -> str:
    """Resolve the SSH password for a device.

    Priority: OpenBao (if this process is configured for it -- see
    _try_openbao), AWS Secrets Manager (if enabled), then the DB-encrypted
    password set via POST /devices/{id}/ssh-credentials, then the legacy
    ssh_credential_ref -> NETGUARD_CRED_<REF> env var, then (development
    only) NETGUARD_CRED_DEFAULT.

    Raises CredentialNotFoundError (rather than silently deploying with an
    empty/wrong password) if none of those resolve to anything -- a missing
    credential should fail loudly before we ever open a connection to a
    production network device.
    """
    openbao_password = _try_openbao(device.ssh_credential_ref)
    if openbao_password:
        return openbao_password

    aws_password = _try_aws_secrets_manager(device.ssh_credential_ref, ("password", "value"))
    if aws_password:
        return aws_password

    if device.ssh_password_encrypted:
        password = crypto.decrypt_device_credential(device.ssh_password_encrypted)
        if password:
            return password

    if device.ssh_credential_ref:
        password = _fetch_from_env(device.ssh_credential_ref)
        if password:
            _warn_env_fallback_in_production(device=device, label="SSH")
            return password

    password = _fetch_dev_default()
    if password:
        return password

    raise CredentialNotFoundError(
        f"Device '{device.hostname}' has no SSH credential configured. "
        "Set one via POST /devices/{id}/ssh-credentials."
    )


def set_ssh_password(device: Device, password: str) -> None:
    """Encrypts and stores the SSH password directly on the device row.
    Pass "" to explicitly clear it (falls back to ssh_credential_ref / the
    dev default again). Caller is responsible for db.commit().
    """
    device.ssh_password_encrypted = crypto.encrypt_device_credential(password) if password else None
    if password:
        device.credentials_rotated_at = datetime.now(timezone.utc)


def get_ssh_private_key(device: Device) -> tuple[str, str | None]:
    """Resolve the SSH private key (PEM) and optional passphrase for a
    device, set via POST /devices/{id}/ssh-credentials with
    auth_method="key". Same DB-encrypted-only pattern as
    get_gnmi_password -- no legacy env-var fallback for key material,
    since NETGUARD_CRED_<REF> was only ever designed for a single
    password string, not a PEM blob plus an optional passphrase.

    Raises CredentialNotFoundError if no key is configured -- callers
    (terminal_executor, ProtocolManager) should fail loudly rather than
    silently trying with no key at all.
    """
    if device.ssh_private_key_encrypted:
        key_pem = crypto.decrypt_device_credential(device.ssh_private_key_encrypted)
        if key_pem:
            passphrase = None
            if device.ssh_private_key_passphrase_encrypted:
                passphrase = crypto.decrypt_device_credential(device.ssh_private_key_passphrase_encrypted)
            return key_pem, passphrase
    raise CredentialNotFoundError(
        f"Device '{device.hostname}' has no SSH private key configured. "
        "Set one via POST /devices/{id}/ssh-credentials."
    )


def set_ssh_private_key(device: Device, private_key: str, passphrase: str | None = None) -> None:
    """Encrypts and stores the SSH private key (and optional passphrase
    protecting it) directly on the device row. Pass private_key="" to
    explicitly clear both fields (a cleared key with a leftover
    passphrase would be meaningless). Caller is responsible for
    db.commit()."""
    device.ssh_private_key_encrypted = crypto.encrypt_device_credential(private_key) if private_key else None
    if private_key and passphrase:
        device.ssh_private_key_passphrase_encrypted = crypto.encrypt_device_credential(passphrase)
    elif not private_key:
        device.ssh_private_key_passphrase_encrypted = None
    if private_key:
        device.credentials_rotated_at = datetime.now(timezone.utc)


def get_gnmi_password(device: Device) -> str:
    """Resolve the gNMI (username/password) auth secret for a device.
    Same DB-encrypted-first pattern as get_ssh_password; gNMI has no
    legacy env-ref column since it's a new integration, so this is just
    the encrypted-column lookup with a clear error when unset.
    """
    if device.gnmi_password_encrypted:
        password = crypto.decrypt_device_credential(device.gnmi_password_encrypted)
        if password:
            return password
    raise CredentialNotFoundError(
        f"Device '{device.hostname}' has no gNMI credential configured. "
        "Set one via POST /devices/{id}/gnmi-credentials."
    )


def set_gnmi_password(device: Device, password: str) -> None:
    """Encrypts and stores the gNMI password directly on the device row.
    Pass "" to explicitly clear it. Caller is responsible for db.commit()."""
    device.gnmi_password_encrypted = crypto.encrypt_device_credential(password) if password else None
    if password:
        device.credentials_rotated_at = datetime.now(timezone.utc)


def get_api_token(device: Device) -> str | None:
    """Resolve the cloud/controller API token for a device (Meraki, Mist, UniFi, etc.).

    Checks OpenBao -> AWS Secrets Manager -> Device.api_token_encrypted ->
    NETGUARD_CRED_<REF> env var. Returns None rather than raising so AWS IAM-role
    devices (which need no token) degrade cleanly.
    """
    ref = getattr(device, "ssh_credential_ref", None)
    if ref:
        ob = _try_openbao(ref)
        if ob:
            return ob
        aws_tok = _try_aws_secrets_manager(ref, ("api_token", "token", "value", "password"))
        if aws_tok:
            return aws_tok
    enc = getattr(device, "api_token_encrypted", None)
    if enc:
        tok = crypto.decrypt_device_credential(enc)
        if tok:
            return tok
    if ref:
        env_tok = _fetch_from_env(ref)
        if env_tok:
            return env_tok
    return None


def set_api_token(device: Device, api_token: str) -> None:
    """Encrypt and store a cloud/controller API token on the Device row."""
    device.api_token_encrypted = crypto.encrypt_device_credential(api_token) if api_token else None
    if api_token:
        device.credentials_rotated_at = datetime.now(timezone.utc)


def get_secret(credential_ref: str | None, *, device: Device, label: str) -> str:
    """Generic secret-store lookup for the non-SSH credential refs added
    for NETCONF/SNMP (SNMP community string, SNMP v3 auth/privacy
    passphrases). Same env-var-backed store as get_ssh_password, just not
    hardcoded to the ssh_credential_ref field so it can resolve any of the
    protocol-specific *_ref columns on Device.
    """
    if not credential_ref:
        raise CredentialNotFoundError(f"Device '{device.hostname}' has no {label} credential configured.")
    secret = _fetch_from_env(credential_ref)
    if not secret:
        raise CredentialNotFoundError(
            f"No {label} credential found in the secret store for ref '{credential_ref}' (device '{device.hostname}')."
        )
    _warn_env_fallback_in_production(device=device, label=label)
    return secret


# ---------------------------------------------------------------------
# SNMP credentials -- DB-encrypted storage (app.core.crypto), entered via
# POST /devices/{id}/snmp-credentials rather than an env-var ref. This is
# a deliberate departure from the SSH pattern above: the user explicitly
# wants SNMP credentials configurable per-device and persisted for reuse,
# not hand-added to .env one device at a time. The legacy snmp_*_ref /
# env-var path is kept as a fallback for any device that still only has
# that set (or for anyone who prefers the env-var workflow), but the
# DB-encrypted columns take priority whenever present.
# ---------------------------------------------------------------------

def set_snmp_credentials(
    device: Device,
    *,
    community: str | None = None,
    v3_auth_key: str | None = None,
    v3_priv_key: str | None = None,
) -> None:
    """Encrypts and stores SNMP secrets directly on the device row. Only
    touches fields actually passed (None = leave untouched); pass "" to
    explicitly clear a field. Caller is responsible for db.commit().
    """
    if community is not None:
        device.snmp_community_encrypted = crypto.encrypt_device_credential(community) if community else None
    if v3_auth_key is not None:
        device.snmp_auth_key_encrypted = crypto.encrypt_device_credential(v3_auth_key) if v3_auth_key else None
    if v3_priv_key is not None:
        device.snmp_priv_key_encrypted = crypto.encrypt_device_credential(v3_priv_key) if v3_priv_key else None
    if community or v3_auth_key or v3_priv_key:
        device.credentials_rotated_at = datetime.now(timezone.utc)


def get_snmp_community(device: Device) -> str:
    """v1/v2c community string. DB-encrypted value (set via
    POST /devices/{id}/snmp-credentials) takes priority; falls back to
    the legacy env-var ref (snmp_community_ref), then the dev-only
    NETGUARD_CRED_DEFAULT, before failing loudly.
    """
    if device.snmp_community_encrypted:
        secret = crypto.decrypt_device_credential(device.snmp_community_encrypted)
        if secret:
            return secret
    if device.snmp_community_ref:
        secret = _fetch_from_env(device.snmp_community_ref)
        if secret:
            _warn_env_fallback_in_production(device=device, label="SNMP")
            return secret
    fallback = _fetch_dev_default()
    if fallback:
        return fallback
    raise CredentialNotFoundError(
        f"Device '{device.hostname}' has no SNMP community configured. "
        "Set one via POST /devices/{id}/snmp-credentials."
    )


def get_snmp_v3_auth_key(device: Device) -> str | None:
    """SNMPv3 auth passphrase, or None if not configured (valid for
    noAuthNoPriv). DB-encrypted value takes priority over the legacy
    env-var ref."""
    if device.snmp_auth_key_encrypted:
        secret = crypto.decrypt_device_credential(device.snmp_auth_key_encrypted)
        if secret:
            return secret
    if device.snmp_auth_credential_ref:
        secret = _fetch_from_env(device.snmp_auth_credential_ref)
        if secret:
            _warn_env_fallback_in_production(device=device, label="SNMP")
        return secret
    return None


def get_snmp_v3_priv_key(device: Device) -> str | None:
    """SNMPv3 privacy passphrase, or None if not configured (valid for
    noAuthNoPriv/authNoPriv). DB-encrypted value takes priority over the
    legacy env-var ref."""
    if device.snmp_priv_key_encrypted:
        secret = crypto.decrypt_device_credential(device.snmp_priv_key_encrypted)
        if secret:
            return secret
    if device.snmp_privacy_credential_ref:
        secret = _fetch_from_env(device.snmp_privacy_credential_ref)
        if secret:
            _warn_env_fallback_in_production(device=device, label="SNMP")
        return secret
    return None


# ---------------------------------------------------------------------
# Credential expiry countdown -- powers the badge on the device list/
# detail views so rotation happens proactively (ahead of a policy
# deadline) instead of reactively (after a device locks an account out
# or a security scan flags a stale password).
# ---------------------------------------------------------------------

class CredentialExpiryStatus:
    OK = "ok"                # comfortably within policy
    DUE_SOON = "due_soon"    # inside the warning window, not yet overdue
    OVERDUE = "overdue"      # past the rotation policy deadline
    UNKNOWN = "unknown"      # never rotated through NetGuard -- no baseline to measure from


def credential_expiry(
    device: Device,
    *,
    policy_days: int = DEFAULT_ROTATION_POLICY_DAYS,
    warning_days: int = DEFAULT_WARNING_WINDOW_DAYS,
) -> dict:
    """Returns the countdown badge payload for one device:

        {
          "status": "ok" | "due_soon" | "overdue" | "unknown",
          "rotated_at": datetime | None,
          "days_since_rotation": int | None,
          "days_until_due": int | None,   # negative once overdue
          "policy_days": int,
        }

    Only reflects credentials actually managed by NetGuard
    (Device.credentials_rotated_at, stamped by set_ssh_password /
    set_snmp_credentials / the bulk ROTATE_CREDENTIALS action). A device
    still on the legacy env-var-ref path with no DB-encrypted credential
    ever set reports "unknown", not "overdue" -- there's no rotation
    event to measure the countdown from, and flagging every such device
    red would just teach operators to ignore the badge.
    """
    rotated_at = device.credentials_rotated_at
    if rotated_at is None:
        return {
            "status": CredentialExpiryStatus.UNKNOWN,
            "rotated_at": None,
            "days_since_rotation": None,
            "days_until_due": None,
            "policy_days": policy_days,
        }

    now = datetime.now(timezone.utc)
    if rotated_at.tzinfo is None:
        rotated_at = rotated_at.replace(tzinfo=timezone.utc)

    days_since = (now - rotated_at).days
    days_until_due = policy_days - days_since

    if days_until_due < 0:
        status = CredentialExpiryStatus.OVERDUE
    elif days_until_due <= warning_days:
        status = CredentialExpiryStatus.DUE_SOON
    else:
        status = CredentialExpiryStatus.OK

    return {
        "status": status,
        "rotated_at": rotated_at,
        "days_since_rotation": days_since,
        "days_until_due": days_until_due,
        "policy_days": policy_days,
    }


# ---------------------------------------------------------------------
# Discovery credential suggestion -- "this vendor's existing devices
# mostly use this credential profile" for app.api.network_discovery's
# import flow. See MIN_SAMPLE_SIZE_FOR_SUGGESTION above.
#
# Deliberately never touches ssh_password_encrypted / snmp_*_encrypted:
# those are per-device DB-encrypted secrets (app.core.crypto), and
# decrypting one just to echo it back through an API response so a
# discovery import form can pre-fill it would be a real secret-handling
# regression -- it would let anyone who can run a discovery scan (any
# NETWORK_ADMIN) recover another device's live password by fingerprinting
# its vendor and importing a look-alike host, and it would leak the
# secret into browser memory/devtools/network logs for a device that
# doesn't even exist yet. What's suggested here is metadata only: which
# *named* legacy credential ref / username / SNMP dialect this vendor's
# fleet already agrees on -- the same class of information already
# visible on every existing Device's detail page, not a secret.
# ---------------------------------------------------------------------


def suggest_credentials_for_vendor(db: Session, vendor: DeviceVendor) -> dict | None:
    """Looks at existing devices of `vendor` and, when enough of them
    agree, suggests the SSH/SNMP credential *profile* (ref pointers and
    protocol metadata, never decrypted secret material -- see module
    note above) a newly discovered host of the same vendor most likely
    belongs to.

    Returns None when there's no non-empty ref to suggest at all (e.g. a
    fleet that only uses DB-encrypted per-device secrets with no shared
    ref, or no devices of this vendor yet) -- callers should treat that
    as "nothing to pre-fill", not an error.
    """
    devices = db.query(Device).filter(Device.vendor == vendor).all()
    if not devices:
        return None

    def _mode(values: list[str]) -> tuple[str | None, int]:
        values = [v for v in values if v]
        if not values:
            return None, 0
        ref, count = Counter(values).most_common(1)[0]
        return ref, count

    ssh_ref, ssh_count = _mode([d.ssh_credential_ref for d in devices])
    ssh_user, _ = _mode([d.ssh_username for d in devices])
    snmp_ref, snmp_count = _mode([d.snmp_community_ref for d in devices])
    snmp_user, _ = _mode([d.snmp_username for d in devices])
    snmp_version, _ = _mode([d.snmp_version.value if d.snmp_version else None for d in devices])
    snmp_security_level, _ = _mode(
        [d.snmp_security_level.value if d.snmp_security_level else None for d in devices]
    )

    sample_size = max(ssh_count, snmp_count)
    if sample_size < MIN_SAMPLE_SIZE_FOR_SUGGESTION:
        return None

    return {
        "vendor": vendor.value,
        "sample_size": sample_size,
        "total_vendor_devices": len(devices),
        "ssh_credential_ref": ssh_ref,
        "ssh_username": ssh_user,
        "snmp_community_ref": snmp_ref,
        "snmp_username": snmp_user,
        "snmp_version": snmp_version,
        "snmp_security_level": snmp_security_level,
    }
