from datetime import datetime

from fastapi import APIRouter, Cookie, Depends, HTTPException, Request, Response, status
from jose import JWTError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.core.deps import get_current_user, require_roles
from app.core.security import (
    create_access_token,
    create_mfa_challenge_token,
    create_pin_step_up_token,
    decode_access_token,
    decode_mfa_challenge_token,
    generate_refresh_token,
    hash_password,
    hash_refresh_token,
    refresh_token_expiry,
    verify_password,
)
from app.models.refresh_token import RefreshToken
from app.models.user import User, UserRole
from app.schemas.auth import (
    ChangePasswordRequest,
    LoginRequest,
    MfaCodeRequest,
    MfaDisableRequest,
    MfaRequiredResponse,
    MfaSetupResponse,
    MfaVerifyRequest,
    RefreshRequest,
    RegisterResponse,
    SecurityPinDisableRequest,
    SecurityPinRequiredRequest,
    SecurityPinSetRequest,
    SecurityPinStatus,
    SecurityPinVerifyRequest,
    SecurityPinVerifyResponse,
    SessionRead,
    Token,
    UserCreate,
    UserRoleUpdate,
)
from app.services import (
    audit_service,
    mfa_service,
    rate_limiter,
    redis_cache,
    session_device,
    session_revocation_service,
)

router = APIRouter(prefix="/auth", tags=["auth"])

# The refresh token is never returned in a JSON body and never touches
# frontend JS/localStorage -- it's set as an httpOnly cookie so that an XSS
# bug anywhere else in the app (a compromised dependency, a future
# dangerouslySetInnerHTML, etc.) cannot read it and mint long-lived sessions.
# Scoped to the auth path prefix so it isn't sent on every other API call.
REFRESH_COOKIE_NAME = "netguard_refresh_token"
_REFRESH_COOKIE_PATH = settings.API_V1_PREFIX


def _should_use_secure_cookie(request: Request | None) -> bool:
    if settings.COOKIE_SECURE is not None:
        return bool(settings.COOKIE_SECURE)
    if request is None:
        return settings.ENVIRONMENT == "production"
    forwarded_proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    return forwarded_proto == "https" or request.url.scheme == "https"


def _set_refresh_cookie(response: Response, raw_refresh: str, request: Request | None = None) -> None:
    response.set_cookie(
        key=REFRESH_COOKIE_NAME,
        value=raw_refresh,
        httponly=True,
        secure=_should_use_secure_cookie(request),
        samesite="lax",
        path=_REFRESH_COOKIE_PATH,
        max_age=60 * 60 * 24 * settings.REFRESH_TOKEN_EXPIRE_DAYS,
    )


def _clear_refresh_cookie(response: Response, request: Request | None = None) -> None:
    response.delete_cookie(
        key=REFRESH_COOKIE_NAME,
        path=_REFRESH_COOKIE_PATH,
        httponly=True,
        secure=_should_use_secure_cookie(request),
        samesite="lax",
    )


def _issue_token_pair(
    db: Session,
    user: User,
    response: Response,
    request: Request | None = None,
    rotate_record: RefreshToken | None = None,
) -> Token:
    """Issues a fresh access/refresh pair.

    `rotate_record`, when given, is the RefreshToken row being rotated by
    POST /auth/refresh: it's updated in place (new hash, new expiry) rather
    than being revoked with a brand-new row inserted alongside it. This
    keeps a session's identity (its row id, and therefore its position in
    Security > Active Sessions) stable across the silent refreshes every
    page load triggers -- previously each one minted a new "session" for
    the same browser/IP, so a handful of reloads made it look like several
    different devices had logged in. login()/mfa_verify() never pass this
    (a fresh login is legitimately a new session).

    The access token carries the session row's id as `sid` so a revoked
    session (DELETE /auth/sessions/{id}) stops authenticating immediately
    instead of only once the access token would have expired anyway -- see
    get_current_user's sid check.
    """
    raw_refresh = generate_refresh_token()
    user_agent = request.headers.get("user-agent") if request else None
    ip_address = session_device.client_ip(request) if request else None

    if rotate_record is not None:
        rotate_record.token_hash = hash_refresh_token(raw_refresh)
        rotate_record.expires_at = refresh_token_expiry()
        rotate_record.revoked = False
        # Refresh the device/IP fingerprint too -- a laptop that changed
        # networks between refreshes should show its current IP, not the
        # one it logged in from.
        rotate_record.user_agent = user_agent
        rotate_record.ip_address = ip_address
        session_record = rotate_record
    else:
        session_record = RefreshToken(
            user_id=user.id,
            token_hash=hash_refresh_token(raw_refresh),
            expires_at=refresh_token_expiry(),
            user_agent=user_agent,
            ip_address=ip_address,
        )
        db.add(session_record)

    # Shared choke point for both the plain-password and post-MFA login
    # paths (login() and mfa_verify() both end here), so this is the one
    # place that needs to stamp "last login" rather than duplicating it in
    # both -- backs the User Management page's Last Login column (see
    # app.api.user_management).
    from datetime import timezone
    user.last_login_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(session_record)
    redis_cache.mark_session_active(str(session_record.id), str(user.id))

    access_token = create_access_token(subject=user.email, role=user.role.value, session_id=str(session_record.id))

    _set_refresh_cookie(response, raw_refresh, request)
    return Token(access_token=access_token)


@router.post("/register", response_model=RegisterResponse, status_code=status.HTTP_201_CREATED)
def register(payload: UserCreate, db: Session = Depends(get_db)):
    if db.query(User).filter(User.email == payload.email).first():
        raise HTTPException(status_code=400, detail="Email already registered")

    # Resolve tenant: use the supplied tenant_id if provided and active,
    # otherwise fall back to the "Default" tenant (same backfill logic as
    # migration 0092_tenants). Leaves tenant_id NULL only if no Default
    # tenant exists yet (fresh install before first MSP setup).
    from app.models.tenant import Tenant

    resolved_tenant_id = None
    if payload.tenant_id is not None:
        tenant = db.get(Tenant, payload.tenant_id)
        if not tenant:
            raise HTTPException(status_code=400, detail="Specified tenant not found")
        if not tenant.is_active:
            raise HTTPException(status_code=400, detail="Specified tenant is inactive")
        resolved_tenant_id = tenant.id
    else:
        default_tenant = db.query(Tenant).filter(Tenant.slug == "default").first()
        if default_tenant:
            resolved_tenant_id = default_tenant.id

    # payload.role is client-controlled and this endpoint is unauthenticated
    # -- never trust it directly, or anyone can self-register as
    # network_admin. sanitized_role() downgrades NETWORK_ADMIN/SECURITY to
    # NETWORK_ENGINEER; those roles can only be granted afterward by an
    # existing admin via PATCH /auth/users/{user_id}/role.
    #
    # is_approved is always explicitly False here, regardless of the
    # column's server_default -- this is the one code path a self-service
    # sign-up goes through, and it must never be usable until a
    # NETWORK_ADMIN approves it from the Users page (POST
    # /users/{id}/approve). Every other place a User row is created
    # (app.api.user_management.create_user, SSO first-login) is an
    # authenticated admin action or an already-vetted identity provider,
    # so those leave is_approved at its True default.
    user = User(
        email=payload.email,
        full_name=payload.full_name,
        hashed_password=hash_password(payload.password),
        role=payload.sanitized_role(),
        tenant_id=resolved_tenant_id,
        is_approved=False,
    )
    db.add(user)
    db.commit()
    db.refresh(user)

    # No token issued -- registering no longer logs the user in. They
    # can't do anything with a token yet anyway, since /auth/login (and
    # every other authenticated route, via get_current_user) now rejects
    # an unapproved account. Returning a plain status instead lets the
    # frontend show "pending approval" immediately rather than the new
    # user discovering it's stuck the moment they try to load anything.
    return RegisterResponse(
        status="pending_approval",
        message="Your account has been created and is awaiting administrator approval.",
    )



@router.post("/login", response_model=Token | MfaRequiredResponse)
def login(payload: LoginRequest, request: Request, response: Response, db: Session = Depends(get_db)):
    locked_out, retry_after = rate_limiter.is_locked_out(payload.email)
    if locked_out:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Too many failed login attempts. Try again in {retry_after} seconds.",
        )

    user = db.query(User).filter(User.email == payload.email).first()
    if not user or not verify_password(payload.password, user.hashed_password):
        rate_limiter.record_failed_attempt(payload.email)
        raise HTTPException(status_code=401, detail="Invalid email or password")

    # Same is_active gate app.api.sso already applies for Google SSO login
    # -- previously only the SSO path actually enforced a disabled account,
    # so disabling a user via User Management (app.api.user_management)
    # would have silently done nothing for anyone still using a password.
    if user.is_active in (False, "false", "False"):
        raise HTTPException(status_code=403, detail="This account has been disabled")

    # Self-registered accounts (app.api.auth.register always sets
    # is_approved=False) can't log in until a NETWORK_ADMIN approves them
    # from the Users page. Checked after the password/is_active gates
    # above (so a wrong password still reports as wrong password, not as
    # "pending approval" -- that would leak account existence) but before
    # the rate limiter is reset, same ordering as the is_active check.
    if not user.is_approved:
        raise HTTPException(
            status_code=403,
            detail="Your account is pending administrator approval. You'll be able to sign in once an admin approves it.",
        )

    rate_limiter.reset_attempts(payload.email)

    if user.mfa_enabled == "true":
        mfa_token = create_mfa_challenge_token(subject=user.email)
        return MfaRequiredResponse(mfa_token=mfa_token)

    return _issue_token_pair(db, user, response, request)


@router.post("/mfa/verify", response_model=Token)
def mfa_verify(payload: MfaVerifyRequest, request: Request, response: Response, db: Session = Depends(get_db)):
    try:
        claims = decode_mfa_challenge_token(payload.mfa_token)
    except JWTError:
        raise HTTPException(status_code=401, detail="MFA challenge expired or invalid, please log in again")

    email = claims.get("sub")

    # A TOTP code is only 6 digits -- without a limiter here, an attacker
    # who already has a valid (short-lived) MFA challenge token could
    # brute-force the ~1M code space directly against this endpoint,
    # bypassing the point of MFA entirely. Shares the same
    # email-keyed Redis limiter as the password check above.
    locked_out, retry_after = rate_limiter.is_locked_out(f"mfa:{email}")
    if locked_out:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Too many failed MFA attempts. Try again in {retry_after} seconds.",
        )

    user = db.query(User).filter(User.email == email).first()
    if not user or not mfa_service.verify_code(user.mfa_secret, payload.code):
        rate_limiter.record_failed_attempt(f"mfa:{email}")
        raise HTTPException(status_code=401, detail="Invalid MFA code")

    rate_limiter.reset_attempts(f"mfa:{email}")
    return _issue_token_pair(db, user, response, request)


@router.post("/mfa/setup", response_model=MfaSetupResponse)
def mfa_setup(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """Generates a new TOTP secret. MFA is NOT enabled yet -- the user must
    confirm possession of the authenticator app via POST /mfa/enable first.
    """
    secret = mfa_service.generate_secret()
    current_user.mfa_secret = secret
    db.commit()
    return MfaSetupResponse(secret=secret, otpauth_uri=mfa_service.provisioning_uri(secret, current_user.email))


@router.post("/mfa/enable")
def mfa_enable(payload: MfaCodeRequest, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    if not current_user.mfa_secret:
        raise HTTPException(status_code=400, detail="Call /auth/mfa/setup first")
    if not mfa_service.verify_code(current_user.mfa_secret, payload.code):
        raise HTTPException(status_code=401, detail="Invalid MFA code")

    current_user.mfa_enabled = "true"
    db.commit()
    return {"mfa_enabled": True}


@router.post("/mfa/disable")
def mfa_disable(payload: MfaDisableRequest, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    if not verify_password(payload.password, current_user.hashed_password):
        raise HTTPException(status_code=401, detail="Incorrect password")

    current_user.mfa_secret = None
    current_user.mfa_enabled = "false"
    db.commit()
    return {"mfa_enabled": False}


_PASSWORD_MIN_LENGTH = 8


@router.post("/change-password", status_code=204)
def change_password(
    payload: ChangePasswordRequest,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Self-service password change -- the one gap in Security & Access
    this app otherwise had no path for: MFA, the security PIN, and
    secrets rotation could all be managed from the Security page, but a
    user whose password was set at account creation (or who just wants
    to rotate it) had no way to change it themselves without going
    through an admin. Requires the current password (same "prove it's
    really you" bar as disabling MFA or the PIN above) and revokes every
    *other* session on success, since a changed password is commonly a
    response to suspected compromise and the whole point is invalidated
    if old sessions are left standing.
    """
    if current_user.sso_provider:
        raise HTTPException(
            status_code=400,
            detail="This account signs in via SSO and has no local password to change.",
        )
    if not verify_password(payload.current_password, current_user.hashed_password):
        raise HTTPException(status_code=401, detail="Current password is incorrect")
    if len(payload.new_password) < _PASSWORD_MIN_LENGTH:
        raise HTTPException(status_code=422, detail=f"New password must be at least {_PASSWORD_MIN_LENGTH} characters")
    if verify_password(payload.new_password, current_user.hashed_password):
        raise HTTPException(status_code=422, detail="New password must be different from your current password")

    current_user.hashed_password = hash_password(payload.new_password)
    db.commit()

    current_session_id = None
    auth_header = request.headers.get("authorization", "")
    # Best-effort: keep the session that made this request alive so the
    # user isn't immediately signed out of the tab they just used to
    # change their password; every other session gets revoked below.
    if auth_header.lower().startswith("bearer "):
        try:
            claims = decode_access_token(auth_header.split(" ", 1)[1])
            current_session_id = claims.get("sid")
        except JWTError:
            pass

    revoked = session_revocation_service.revoke_all_sessions(
        db, current_user, actor_email=current_user.email, reason="password changed",
        keep_session_id=current_session_id,
    )
    audit_service.record_event(
        db, actor=current_user.email, action="Password Changed", result="Success",
        detail=f"{revoked} other session(s) signed out.",
        tenant_id=current_user.tenant_id,
    )


# --- Security PIN (step-up auth for terminal access + critical actions) ---
#
# A separate, short numeric PIN from the login password -- see
# app.models.user.User.security_pin_hash/pin_required and
# app.core.deps.require_pin_step_up/check_pin_step_up_ws for where it's
# actually enforced. This block only covers setting it up and exchanging
# it for a short-lived step-up token; opt-in the whole way through, same
# posture as MFA above.

_PIN_MIN_LENGTH = 4
_PIN_MAX_LENGTH = 8


def _validate_pin_format(pin: str) -> None:
    if not pin.isdigit() or not (_PIN_MIN_LENGTH <= len(pin) <= _PIN_MAX_LENGTH):
        raise HTTPException(
            status_code=422, detail=f"PIN must be {_PIN_MIN_LENGTH}-{_PIN_MAX_LENGTH} digits"
        )


@router.get("/security-pin", response_model=SecurityPinStatus)
def security_pin_status(current_user: User = Depends(get_current_user)):
    return SecurityPinStatus(
        pin_set=bool(current_user.security_pin_hash),
        pin_required=current_user.pin_required,
    )


@router.post("/security-pin", response_model=SecurityPinStatus)
def security_pin_set(
    payload: SecurityPinSetRequest, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)
):
    """Sets or replaces the caller's Security PIN. Requires the current
    login password (not the old PIN, if any) -- same "prove it's really
    you" bar as changing a password, and simpler than requiring the old
    PIN too when the whole point is often "I forgot it, let me reset it".
    Does NOT turn enforcement on by itself -- see POST
    .../security-pin/require for that, kept as a separate explicit step
    so setting a PIN in advance can never surprise-lock a fresh terminal
    open before the user meant to turn it on.
    """
    if not verify_password(payload.password, current_user.hashed_password):
        raise HTTPException(status_code=401, detail="Incorrect password")
    _validate_pin_format(payload.pin)

    current_user.security_pin_hash = hash_password(payload.pin)
    current_user.security_pin_set_at = datetime.utcnow()
    db.commit()
    return SecurityPinStatus(pin_set=True, pin_required=current_user.pin_required)


@router.post("/security-pin/require", response_model=SecurityPinStatus)
def security_pin_set_required(
    payload: SecurityPinRequiredRequest, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)
):
    """Toggles whether the PIN is actually enforced (terminal open /
    critical actions) once it's been set. Turning this on with no PIN set
    yet is rejected -- otherwise a user could end up "required" with
    nothing to verify against, unable to ever pass the check.
    """
    if payload.pin_required and not current_user.security_pin_hash:
        raise HTTPException(status_code=400, detail="Set a PIN via POST /auth/security-pin before requiring it")
    current_user.pin_required = payload.pin_required
    db.commit()
    return SecurityPinStatus(pin_set=bool(current_user.security_pin_hash), pin_required=current_user.pin_required)


@router.delete("/security-pin", response_model=SecurityPinStatus)
def security_pin_disable(
    payload: SecurityPinDisableRequest, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)
):
    """Removes the PIN entirely and turns off enforcement -- same
    password-confirmation bar as setting one, so a captured, still-logged-
    -in session can't unilaterally strip step-up protection without the
    account password.
    """
    if not verify_password(payload.password, current_user.hashed_password):
        raise HTTPException(status_code=401, detail="Incorrect password")

    current_user.security_pin_hash = None
    current_user.security_pin_set_at = None
    current_user.pin_required = False
    db.commit()
    return SecurityPinStatus(pin_set=False, pin_required=False)


@router.post("/security-pin/verify", response_model=SecurityPinVerifyResponse)
def security_pin_verify(
    payload: SecurityPinVerifyRequest, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)
):
    """Exchanges a correct PIN for a short-lived step-up token (see
    create_pin_step_up_token) -- sent back as the `X-Pin-Token` header on
    a critical HTTP action, or the `pin_token` query param when opening a
    device terminal WebSocket. Rate-limited the same way as MFA codes
    (same lockout window/threshold, separate counter namespace) since
    this is exactly the kind of short numeric secret brute-forcing
    targets.
    """
    if not current_user.security_pin_hash:
        raise HTTPException(status_code=400, detail="No Security PIN set for this account")

    limiter_key = f"pin:{current_user.email}"
    locked_out, retry_after = rate_limiter.is_locked_out(limiter_key)
    if locked_out:
        raise HTTPException(status_code=429, detail=f"Too many attempts. Try again in {retry_after}s")

    if not verify_password(payload.pin, current_user.security_pin_hash):
        rate_limiter.record_failed_attempt(limiter_key)
        raise HTTPException(status_code=401, detail="Incorrect PIN")

    rate_limiter.reset_attempts(limiter_key)
    token = create_pin_step_up_token(subject=current_user.email)
    return SecurityPinVerifyResponse(pin_token=token, expires_in_minutes=settings.PIN_STEP_UP_EXPIRE_MINUTES)


@router.post("/refresh", response_model=Token)
def refresh(
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    refresh_token_cookie: str | None = Cookie(default=None, alias=REFRESH_COOKIE_NAME),
    payload: RefreshRequest | None = None,
):
    """Rotates a refresh token: the presented token is revoked and a new
    access/refresh pair is issued. Rotation limits the blast radius if a
    refresh token is ever leaked (it can only be used once).

    Reads the refresh token from the httpOnly cookie set at login. The
    request-body form (`payload.refresh_token`) is accepted only as a
    fallback for non-browser API clients that can't hold cookies -- the
    browser frontend never sends a body here.
    """
    from datetime import datetime, timezone

    raw_refresh = refresh_token_cookie or (payload.refresh_token if payload else None)
    if not raw_refresh:
        raise HTTPException(status_code=401, detail="No refresh token presented")

    token_hash = hash_refresh_token(raw_refresh)
    record = db.query(RefreshToken).filter(RefreshToken.token_hash == token_hash).first()

    if record and record.expires_at.tzinfo is None:
        expires_at = record.expires_at.replace(tzinfo=timezone.utc)
    else:
        expires_at = record.expires_at if record else None

    if not record or record.revoked or expires_at < datetime.now(timezone.utc):
        _clear_refresh_cookie(response, request)
        raise HTTPException(status_code=401, detail="Refresh token invalid or expired, please log in again")

    user = db.get(User, record.user_id)
    if not user:
        raise HTTPException(status_code=401, detail="User no longer exists")

    return _issue_token_pair(db, user, response, request, rotate_record=record)


@router.post("/logout", status_code=204)
def logout(
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    refresh_token_cookie: str | None = Cookie(default=None, alias=REFRESH_COOKIE_NAME),
    payload: RefreshRequest | None = None,
):
    raw_refresh = refresh_token_cookie or (payload.refresh_token if payload else None)
    if raw_refresh:
        token_hash = hash_refresh_token(raw_refresh)
        record = db.query(RefreshToken).filter(RefreshToken.token_hash == token_hash).first()
        if record:
            record.revoked = True
            db.commit()
            redis_cache.mark_session_revoked(str(record.id))
    _clear_refresh_cookie(response, request)


@router.patch("/users/{user_id}/role")
def update_user_role(
    user_id: str,
    payload: UserRoleUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(UserRole.NETWORK_ADMIN)),
):
    """The only path to granting NETWORK_ADMIN or SECURITY -- public
    /auth/register can never self-assign either (see UserCreate.sanitized_role).
    Restricted to existing network_admins.
    """
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    user.role = payload.role
    db.commit()
    return {"id": str(user.id), "email": user.email, "role": user.role.value}


@router.get("/sessions", response_model=list[SessionRead])
def list_sessions(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    refresh_token_cookie: str | None = Cookie(default=None, alias=REFRESH_COOKIE_NAME),
):
    """Lists this user's active (non-revoked, non-expired) refresh-token
    sessions -- i.e. everywhere they're currently logged in. Backs the
    Security page's session-management UI. A device/browser only shows up
    here between login and its refresh token being rotated/revoked/expired;
    the access token used to reach this endpoint has no session identity of
    its own (see RefreshToken model), so there's nothing to list once every
    refresh token for the account has lapsed.

    "Current" session is determined from the httpOnly refresh cookie on
    this request, never from a value the frontend supplies -- the raw
    refresh token isn't available to frontend JS at all (see the cookie
    helpers above), and accepting it as a query param would also have put
    it in server/proxy access logs.
    """
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    current_hash = hash_refresh_token(refresh_token_cookie) if refresh_token_cookie else None

    records = (
        db.query(RefreshToken)
        .filter(RefreshToken.user_id == current_user.id, RefreshToken.revoked.is_(False))
        .order_by(RefreshToken.created_at.desc())
        .all()
    )

    sessions = []
    for r in records:
        expires_at = r.expires_at if r.expires_at.tzinfo else r.expires_at.replace(tzinfo=timezone.utc)
        if expires_at < now:
            continue
        sessions.append(
            SessionRead(
                id=str(r.id),
                created_at=r.created_at,
                expires_at=expires_at,
                current=bool(current_hash and r.token_hash == current_hash),
                device=session_device.device_label(r.user_agent),
                ip_address=r.ip_address,
                location=session_device.location_label(r.ip_address),
            )
        )
    return sessions


@router.delete("/sessions/{session_id}", status_code=204)
def revoke_session(
    session_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Revokes one of the current user's own sessions (refresh tokens),
    e.g. to sign out a lost/stolen device remotely. Scoped to
    `user_id == current_user.id` so a user can never revoke someone else's
    session by guessing an id. Immediately effective: the associated
    refresh token can no longer be exchanged via POST /auth/refresh; any
    still-live access token for that session keeps working until it
    naturally expires (ACCESS_TOKEN_EXPIRE_MINUTES), same as /auth/logout.
    """
    record = (
        db.query(RefreshToken)
        .filter(RefreshToken.id == session_id, RefreshToken.user_id == current_user.id)
        .first()
    )
    if not record:
        raise HTTPException(status_code=404, detail="Session not found")

    record.revoked = True
    db.commit()
    redis_cache.mark_session_revoked(str(record.id))


@router.get("/sessions/all", response_model=list[SessionRead])
def list_all_sessions(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(UserRole.NETWORK_ADMIN)),
    refresh_token_cookie: str | None = Cookie(default=None, alias=REFRESH_COOKIE_NAME),
):
    """Fleet-wide session visibility for admins -- every active
    (non-revoked, non-expired) refresh-token session across every user,
    not just the caller's own. NETWORK_ADMIN-only, same bar as user role
    management: seeing who's logged in where across the whole org is a
    security-relevant capability, not something every user gets on their
    own Security page (that one stays self-scoped, see list_sessions
    above).
    """
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    current_hash = hash_refresh_token(refresh_token_cookie) if refresh_token_cookie else None

    records = (
        db.query(RefreshToken, User)
        .join(User, User.id == RefreshToken.user_id)
        .filter(RefreshToken.revoked.is_(False))
        .order_by(RefreshToken.created_at.desc())
        .all()
    )

    sessions = []
    for r, u in records:
        expires_at = r.expires_at if r.expires_at.tzinfo else r.expires_at.replace(tzinfo=timezone.utc)
        if expires_at < now:
            continue
        sessions.append(
            SessionRead(
                id=str(r.id),
                created_at=r.created_at,
                expires_at=expires_at,
                current=bool(current_hash and r.token_hash == current_hash),
                device=session_device.device_label(r.user_agent),
                ip_address=r.ip_address,
                location=session_device.location_label(r.ip_address),
                user_id=str(u.id),
                user_email=u.email,
            )
        )
    return sessions


@router.delete("/sessions/all/{session_id}", status_code=204)
def revoke_any_session(
    session_id: str,
    db: Session = Depends(get_db),
    _: User = Depends(require_roles(UserRole.NETWORK_ADMIN)),
):
    """Admin revoke of any user's session by id -- the fleet-wide
    complement to DELETE /auth/sessions/{id}, which only ever lets a
    user revoke their own. Not scoped to current_user.id on purpose:
    that's the whole point of an admin being able to sign someone else
    out remotely (lost device, offboarding, suspected compromise).
    """
    record = db.query(RefreshToken).filter(RefreshToken.id == session_id).first()
    if not record:
        raise HTTPException(status_code=404, detail="Session not found")

    record.revoked = True
    db.commit()
    redis_cache.mark_session_revoked(str(record.id))


@router.get("/me")
def get_me(current_user: User = Depends(get_current_user)):
    # extra_roles/extra_permissions were previously omitted here entirely
    # -- the frontend's isAdmin()/hasPermission() (lib/auth.tsx) both read
    # off CurrentUser.extra_roles/extra_permissions, so any admin-granted
    # extra_roles or extra_permissions grant was silently invisible client
    # side even though app.core.deps.require_roles honored it on every
    # actual API call: the user could reach a page's endpoints directly
    # but the nav/UI gating (which only has this response to go on) kept
    # hiding the page and 403-styled buttons as if nothing had been
    # granted.
    return {
        "id": str(current_user.id),
        "email": current_user.email,
        "full_name": current_user.full_name,
        "role": current_user.role.value,
        "mfa_enabled": current_user.mfa_enabled == "true",
        "pin_set": bool(current_user.security_pin_hash),
        "pin_required": current_user.pin_required,
        "extra_roles": [r.strip() for r in (current_user.extra_roles or "").split(",") if r.strip()],
        "extra_permissions": [p.strip() for p in (current_user.extra_permissions or "").split(",") if p.strip()],
        # Drives the cross-tenant NOC board's nav visibility client-side
        # (app.api.tenant_board is the real, independent enforcement
        # point server-side -- see require_msp_staff).
        "is_msp_staff": current_user.is_msp_staff,
        "tenant_id": str(current_user.tenant_id) if current_user.tenant_id else None,
        "tenant_name": current_user.tenant.name if current_user.tenant else None,
        # Lets the Security page hide the "change password" card for an
        # SSO-only account (no local password to change -- see
        # app.api.auth.change_password's matching check).
        "sso_provider": current_user.sso_provider,
    }
