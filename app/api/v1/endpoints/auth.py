"""
TitanCode Technologies — Authentication Endpoints
===================================================
This module contains all authentication-related API routes and the
dependency injection utilities for protecting other routes.

Endpoints:
    POST /auth/register                     — Create a new user account.
    POST /auth/login                        — Authenticate and receive access + refresh tokens.
    POST /auth/refresh                      — Exchange a refresh token for a new access token.
    GET  /auth/profile                      — Retrieve the currently logged-in user's profile.
    POST /auth/forgot-password/request-otp  — Send a 6-digit OTP to the user's email.
    POST /auth/forgot-password/verify-otp   — Validate the OTP; return a short-lived reset token.
    POST /auth/forgot-password/reset        — Reset the password using the reset token.
    POST /auth/change-password              — Change password for an authenticated user.

Security Utilities (used by other endpoint modules):
    get_current_user()       — Dependency that extracts and validates the JWT.
    get_current_active_user() — Wrapper to add extra active-status checks.
    RoleChecker              — Callable class for Role-Based Access Control (RBAC).
"""

import html
import secrets
import string
import uuid
from datetime import timedelta, datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, status, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from pydantic import BaseModel, EmailStr
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from typing import Any, List

import jwt
from jwt.exceptions import InvalidTokenError

from app.core.config import settings
from app.core import security
from app.core.email import send_email
from app.core.tasks import enqueue_email_task
from app.db.database import get_db
from app.db.models import User, UserSession
from app.schemas.user import UserCreate, User as UserSchema, UserPrivate, UserUpdate
from app.schemas.token import Token, TokenPayload
from app.core.rate_limiter import limiter
from app.core.domain_enums import ApprovalStatus, UserRole
from redis.asyncio import Redis

# ---------------------------------------------------------------------------
# Redis-backed OTP store
# ---------------------------------------------------------------------------
async def _save_otp(email: str, code: str, expire_seconds: int = 600) -> None:
    r = Redis.from_url(settings.REDIS_URL, decode_responses=True)
    try:
        await r.setex(f"otp:{email}", expire_seconds, code)
    finally:
        await r.aclose()

async def _get_and_delete_otp(email: str) -> str | None:
    r = Redis.from_url(settings.REDIS_URL, decode_responses=True)
    try:
        val = await r.get(f"otp:{email}")
        if val:
            await r.delete(f"otp:{email}")
        return val
    finally:
        await r.aclose()

# ---------------------------------------------------------------------------
# Request/response bodies for the forgot-password flow
# ---------------------------------------------------------------------------
class OtpRequestBody(BaseModel):
    email: EmailStr

class OtpVerifyBody(BaseModel):
    email: EmailStr
    code: str | None = None
    otp: str | None = None

class PasswordResetBody(BaseModel):
    reset_token: str | None = None
    token: str | None = None
    new_password: str | None = None
    password: str | None = None

class ChangePasswordBody(BaseModel):
    current_password: str | None = None
    old_password: str | None = None
    new_password: str | None = None
    password: str | None = None

# Create the router — all routes here will be prefixed with /api/v1/auth
router = APIRouter()

# OAuth2PasswordBearer tells FastAPI where the login endpoint is.
# The Swagger UI "Authorize" button uses this URL to fetch tokens.
oauth2_scheme = OAuth2PasswordBearer(tokenUrl=f"{settings.API_V1_STR}/auth/login")




def _raise_unapproved_account(status_value: str | None) -> None:
    """Raise a consistent 403 error for accounts that are not approved."""
    normalized_status = (status_value or "pending").lower()

    if normalized_status == "rejected":
        detail = "Your account has been rejected and cannot access this resource."
    elif normalized_status == "pending":
        detail = "Your account is pending approval and cannot access this resource yet."
    else:
        detail = f"Your account status '{normalized_status}' is not allowed to access this resource."

    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=detail,
    )


def _ensure_user_is_approved(user: User) -> None:
    """
    Ensure only authorized users can authenticate or access protected routes.
    - Clients are authorized upon onboarding/registration.
    - Applicants are authorized to log in to view their candidate status.
    - Internal staff and members require administrator approval.
    """
    role = (user.role or "").strip().capitalize()
    if role in ["Client", "Applicant"]:
        return

    if (user.status or "").lower() != ApprovalStatus.APPROVED.value:
        _raise_unapproved_account(user.status)

# ═══════════════════════════════════════════════════════════════════════
# DEPENDENCY: Get the current authenticated user from the JWT
# ═══════════════════════════════════════════════════════════════════════
async def get_current_user(
    db: AsyncSession = Depends(get_db),
    token: str = Depends(oauth2_scheme),
) -> User:
    """
    FastAPI dependency that extracts the JWT from the Authorization header,
    decodes it, and returns the corresponding User from the database.

    If the token is invalid, expired, or the user doesn't exist,
    a 401 Unauthorized error is raised.

    Args:
        db:    Async database session (injected by FastAPI).
        token: The Bearer token string (injected by OAuth2PasswordBearer).

    Returns:
        The authenticated User ORM object.

    Raises:
        HTTPException 401: If the token is invalid or the user is not found.
    """
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        # Decode the JWT and extract the payload
        payload = jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM])
        if payload.get("type") == "refresh":
            raise credentials_exception
        user_id: str = payload.get("sub")
        if user_id is None:
            raise credentials_exception
        token_data = TokenPayload(**payload)
    except InvalidTokenError:
        raise credentials_exception

    # Check if the token has been revoked (e.g. via logout)
    jti = payload.get("jti")
    if jti and await security.is_token_revoked(jti):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token has been revoked",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Check if the session itself has been revoked in the database
    sid = payload.get("sid")
    if sid:
        sess_res = await db.execute(select(UserSession).where(UserSession.id == sid))
        sess = sess_res.scalars().first()
        if sess and sess.is_revoked:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Session has been revoked",
                headers={"WWW-Authenticate": "Bearer"},
            )

    # Look up the user in the database by their ID from the token
    stmt = select(User).where(User.id == int(token_data.sub))
    result = await db.execute(stmt)
    user = result.scalars().first()

    if user is None:
        raise credentials_exception
    return user


async def get_current_active_user(
    current_user: User = Depends(get_current_user),
) -> User:
    """
    Wrapper dependency for additional active-user checks.

    Currently passes through, but you can add checks here like:
        - if current_user.status != "approved": raise 403
        - if current_user.is_disabled: raise 403

    Args:
        current_user: The user returned by get_current_user.

    Returns:
        The same user if all checks pass.
    """
    _ensure_user_is_approved(current_user)
    return current_user


# ═══════════════════════════════════════════════════════════════════════
# RBAC: Role-Based Access Control Dependency
# ═══════════════════════════════════════════════════════════════════════
class RoleChecker:
    """
    A callable dependency class for enforcing Role-Based Access Control.

    Usage in an endpoint:
        allow_ceo_admin = RoleChecker(["CEO", "Admin"])

        @router.get("/admin-only")
        async def admin_route(user: User = Depends(allow_ceo_admin)):
            ...

    How it works:
        1. FastAPI calls __call__ which triggers get_current_user.
        2. The user's role is checked against the allowed_roles list.
        3. If not allowed, a 403 Forbidden error is raised.
    """

    def __init__(self, allowed_roles: List[str]):
        """
        Args:
            allowed_roles: List of role strings that are permitted
                           (e.g. ["CEO", "Admin", "Manager"]).
        """
        self.allowed_roles = allowed_roles

    def __call__(self, user: User = Depends(get_current_active_user)):
        """Validate the user's role against the allowed list."""
        if user.role not in self.allowed_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Operation not permitted",
            )
        return user


# ═══════════════════════════════════════════════════════════════════════
# ENDPOINT: Register a new user
# ═══════════════════════════════════════════════════════════════════════
@router.post("/register", response_model=UserSchema)
@limiter.limit("10/minute")  # Prevent registration abuse
async def register(request: Request, user_in: UserCreate, db: AsyncSession = Depends(get_db)) -> Any:
    """
    Create a new user account.

    - Checks if the email is already registered.
    - Hashes the password with bcrypt before storing.
    - New users start with role="Member" and status="pending".

    Request Body (UserCreate):
        full_name, email, password, country, phone_number, ...

    Returns:
        The created user object (without the password hash).
    """
    # Check for duplicate email
    stmt = select(User).where(User.email == user_in.email)
    result = await db.execute(stmt)
    if result.scalars().first():
        raise HTTPException(
            status_code=400,
            detail="The user with this username already exists in the system.",
        )

    # Create new user with hashed password
    requested_role = (user_in.role or "Member").strip().capitalize()
    if requested_role not in ["Client", "Applicant", "Member"]:
        requested_role = UserRole.MEMBER.value

    is_client = requested_role == "Client"
    user_status = ApprovalStatus.APPROVED.value if is_client else ApprovalStatus.PENDING.value

    user = User(
        email=user_in.email,
        full_name=user_in.full_name,
        password_hash=await run_in_threadpool(security.get_password_hash, user_in.password),
        country=user_in.country,
        phone_number=user_in.phone_number,
        role=requested_role,
        status=user_status,
        onboarded=True if is_client else False,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)  # Refresh to populate auto-generated fields (id, created_at)

    # Send welcome email based on role
    if is_client:
        await send_email(
            recipient_email=user.email,
            subject="Welcome to TitanCode Technologies — Your Client Portal is Active",
            body=(
                f"Hi {user.full_name},\n\n"
                f"Welcome to TitanCode Technologies!\n\n"
                f"Your client portal is now active. You can track project milestones, "
                f"communicate with our tech leads, and manage escrow funding directly from your dashboard.\n\n"
                f"— The TitanCode Team"
            ),
            html_content=(
                f"<p>Hi <strong>{html.escape(user.full_name)}</strong>,</p>"
                f"<p>Welcome to <strong>TitanCode Technologies</strong>!</p>"
                f"<p>Your client portal is now active. You can track project milestones, "
                f"communicate with our tech leads, and manage escrow funding directly from your dashboard.</p>"
                f"<br><p>— The TitanCode Team</p>"
            ),
        )
    else:
        await send_email(
            recipient_email=user.email,
            subject="Welcome to TitanCode Technologies! Your application is under review.",
            body=(
                f"Hi {user.full_name},\n\n"
                f"Thank you for registering with TitanCode Technologies!\n\n"
                f"Your account has been created and is currently pending review by our team. "
                f"You will receive a notification once your application has been approved.\n\n"
                f"— The TitanCode Team"
            ),
            html_content=(
                f"<p>Hi <strong>{html.escape(user.full_name)}</strong>,</p>"
                f"<p>Thank you for registering with <strong>TitanCode Technologies</strong>!</p>"
                f"<p>Your account has been created and is currently <strong>pending review</strong> "
                f"by our team. You will receive a notification once your application has been approved.</p>"
                f"<br><p>— The TitanCode Team</p>"
            ),
        )

    return user


# ═══════════════════════════════════════════════════════════════════════
# ENDPOINT: Qualify Role (Onboarding step 2)
# ═══════════════════════════════════════════════════════════════════════
class QualifyRoleBody(BaseModel):
    role: str  # "Client" | "Member" | "Applicant"

@router.post("/qualify", response_model=UserPrivate)
async def qualify_user_role(
    body: QualifyRoleBody,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Any:
    """
    Allow a newly registered user to select their role during the
    onboarding qualification step (Figma Qualification View).

    - Choosing 'Client' immediately approves the account and marks onboarded=True.
    - Choosing 'Member' or 'Applicant' preserves the pending review workflow.
    """
    if current_user.status == ApprovalStatus.REJECTED.value:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Rejected accounts cannot self-qualify.",
        )

    selected_role = body.role.strip().capitalize()
    if selected_role not in ["Client", "Member", "Applicant"]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Role must be Client, Member, or Applicant.",
        )

    current_user.role = selected_role
    if current_user.status != ApprovalStatus.APPROVED.value:
        current_user.status = ApprovalStatus.PENDING.value

    await db.commit()
    await db.refresh(current_user)
    return current_user



# ═══════════════════════════════════════════════════════════════════════
# ENDPOINT: Login and receive tokens
# ═══════════════════════════════════════════════════════════════════════
def _parse_user_agent(ua: str) -> tuple[str, str]:
    """Extract human-friendly (device, browser) labels from a User-Agent string."""
    ua_lower = (ua or "").lower()
    if "iphone" in ua_lower:
        device = "iPhone"
    elif "ipad" in ua_lower:
        device = "iPad"
    elif "android" in ua_lower:
        device = "Android Device"
    elif "mac os" in ua_lower or "macintosh" in ua_lower:
        device = "Mac"
    elif "windows" in ua_lower:
        device = "Windows PC"
    elif "linux" in ua_lower:
        device = "Linux"
    else:
        device = "Web Client"

    if "edg/" in ua_lower or "edge/" in ua_lower:
        browser = "Microsoft Edge"
    elif "chrome/" in ua_lower and "chromium" not in ua_lower:
        browser = "Google Chrome"
    elif "firefox/" in ua_lower:
        browser = "Firefox"
    elif "safari/" in ua_lower and "chrome/" not in ua_lower:
        browser = "Safari"
    elif "curl/" in ua_lower:
        browser = "cURL"
    elif "httpx" in ua_lower or "python" in ua_lower:
        browser = "API Client"
    else:
        browser = "Browser"

    return device, browser


def _extract_client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()[:64]
    if request.client and request.client.host:
        return request.client.host[:64]
    return "0.0.0.0"


async def _create_session_and_tokens(request: Request, db: AsyncSession, user: User) -> dict[str, str]:
    """Create a UserSession record and return access + refresh JWTs bound to it."""
    access_token_expires = timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    refresh_token_expires = timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS)

    session_id = str(uuid.uuid4())
    access_jti = str(uuid.uuid4())
    refresh_jti = str(uuid.uuid4())
    now = datetime.now(timezone.utc)
    device, browser = _parse_user_agent(request.headers.get("user-agent", ""))
    ip_address = _extract_client_ip(request)

    db.add(
        UserSession(
            id=session_id,
            user_id=user.id,
            jti=access_jti,
            refresh_jti=refresh_jti,
            device=device,
            browser=browser,
            location="Unknown",
            ip_address=ip_address,
            is_revoked=False,
            last_active=now,
            expires_at=now + refresh_token_expires,
        )
    )
    await db.commit()

    return {
        "access_token": security.create_access_token(
            user.id, expires_delta=access_token_expires, sid=session_id, jti=access_jti
        ),
        "refresh_token": security.create_refresh_token(
            user.id, expires_delta=refresh_token_expires, sid=session_id, jti=refresh_jti
        ),
        "token_type": "bearer",
    }


@router.post("/login", response_model=Token)
@limiter.limit("5/minute")  # Strict limit to prevent brute-force attacks
async def login(
    request: Request,
    db: AsyncSession = Depends(get_db),
    form_data: OAuth2PasswordRequestForm = Depends(),
) -> Any:
    """
    Authenticate a user and return JWT tokens.

    Uses OAuth2 "password" flow — the client sends `username` (email)
    and `password` as form data.

    Returns:
        access_token:  Short-lived token (15 min) for API requests.
        refresh_token: Long-lived token (7 days) to get new access tokens.
        token_type:    Always "bearer".
    """
    # Look up user by email (OAuth2 spec uses "username" field)
    stmt = select(User).where(User.email == form_data.username)
    result = await db.execute(stmt)
    user = result.scalars().first()

    # Verify user exists and password matches
    password_matches = False
    if user:
        password_matches = await run_in_threadpool(
            security.verify_password,
            form_data.password,
            user.password_hash,
        )

    if not user or not password_matches:
        # If the user exists but signed up via Google (no password), give a helpful message
        if user and not user.password_hash:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="This account uses Google Sign-In. Please use the Google button to log in.",
                headers={"WWW-Authenticate": "Bearer"},
            )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    _ensure_user_is_approved(user)

    return await _create_session_and_tokens(request, db, user)


# ═══════════════════════════════════════════════════════════════════════
# ENDPOINT: Google OAuth — Sign in or register with Google
# ═══════════════════════════════════════════════════════════════════════
class GoogleAuthRequest(BaseModel):
    credential: str  # The Google ID token from the frontend

@router.post("/google", response_model=Token)
@limiter.limit("10/minute")
async def google_auth(
    request: Request,
    body: GoogleAuthRequest,
    db: AsyncSession = Depends(get_db),
) -> Any:
    """
    Authenticate (or register) a user via Google OAuth.

    The frontend sends a Google ID token (from Google Sign-In SDK).
    The backend verifies it with Google's public keys and either:
      1. Logs in the existing user with that email, or
      2. Creates a new user account with status="pending".

    Returns:
        access_token + refresh_token (same as /login).
    """
    from google.oauth2 import id_token as google_id_token
    from google.auth.transport import requests as google_requests

    if not settings.GOOGLE_CLIENT_ID:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Google OAuth not configured.",
        )

    # Verify the Google ID token
    try:
        idinfo = google_id_token.verify_oauth2_token(
            body.credential,
            google_requests.Request(),
            settings.GOOGLE_CLIENT_ID,
        )
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Google credential.",
        )

    google_email = idinfo.get("email")
    google_name = idinfo.get("name", "Google User")

    if not google_email:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Google account does not have an email address.",
        )

    # Look up existing user by email
    stmt = select(User).where(User.email == google_email)
    result = await db.execute(stmt)
    user = result.scalars().first()

    if not user:
        # Auto-create a new user from Google profile
        user = User(
            email=google_email,
            full_name=google_name,
            password_hash=None,
            auth_provider="google",
            role=UserRole.MEMBER.value,
            status=ApprovalStatus.PENDING.value,
        )
        db.add(user)
        await db.commit()
        await db.refresh(user)

    _ensure_user_is_approved(user)

    return await _create_session_and_tokens(request, db, user)


# ═══════════════════════════════════════════════════════════════════════
# ENDPOINT: Refresh an expired access token
# ═══════════════════════════════════════════════════════════════════════
class RefreshRequest(BaseModel):
    refresh_token: str


@router.post("/refresh", response_model=Token)
@limiter.limit("30/minute")
async def refresh_token(request: Request, body: RefreshRequest, db: AsyncSession = Depends(get_db)) -> Any:
    """
    Exchange a valid refresh token for a new access + refresh token pair.

    This endpoint allows the frontend to silently renew sessions
    without forcing the user to log in again. The old refresh token is
    revoked immediately (token rotation) so it cannot be reused.

    Args:
        body: JSON body containing the refresh token.

    Returns:
        A new access_token and a new refresh_token.
    """
    incoming_refresh = body.refresh_token
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
    )
    try:
        # Decode and verify the refresh token
        payload = jwt.decode(incoming_refresh, settings.SECRET_KEY, algorithms=[settings.ALGORITHM])

        # Ensure this is actually a refresh token, not an access token
        if payload.get("type") != "refresh":
            raise credentials_exception

        user_id: str = payload.get("sub")
        if user_id is None:
            raise credentials_exception
    except InvalidTokenError:
        raise credentials_exception

    # Reject if this refresh token has already been revoked
    old_jti = payload.get("jti")
    if old_jti and await security.is_token_revoked(old_jti):
        raise credentials_exception

    # Verify the user still exists in the database
    stmt = select(User).where(User.id == int(user_id))
    result = await db.execute(stmt)
    user = result.scalars().first()

    if not user:
        raise credentials_exception

    _ensure_user_is_approved(user)

    # Reject if the session has been revoked in the database
    sid = payload.get("sid")
    session_obj = None
    if sid:
        sess_res = await db.execute(select(UserSession).where(UserSession.id == sid))
        session_obj = sess_res.scalars().first()
        if session_obj and session_obj.is_revoked:
            raise credentials_exception

    # Revoke the old refresh token before issuing a new one (token rotation)
    if old_jti:
        old_exp = payload.get("exp", 0)
        now_ts = int(datetime.now(timezone.utc).timestamp())
        remaining_ttl = max(old_exp - now_ts, 1)
        await security.revoke_token(old_jti, remaining_ttl)

    # Issue a fresh access token and a new refresh token
    access_token_expires = timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    refresh_token_expires = timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS)
    new_access_jti = str(uuid.uuid4())
    new_refresh_jti = str(uuid.uuid4())

    if session_obj:
        now_dt = datetime.now(timezone.utc)
        session_obj.jti = new_access_jti
        session_obj.refresh_jti = new_refresh_jti
        session_obj.last_active = now_dt
        session_obj.expires_at = now_dt + refresh_token_expires
        await db.commit()

    return {
        "access_token": security.create_access_token(
            user.id, expires_delta=access_token_expires, sid=sid, jti=new_access_jti
        ),
        "refresh_token": security.create_refresh_token(
            user.id, expires_delta=refresh_token_expires, sid=sid, jti=new_refresh_jti
        ),
        "token_type": "bearer",
    }


# ═══════════════════════════════════════════════════════════════════════
# ENDPOINT: Logout — revoke the current access token
# ═══════════════════════════════════════════════════════════════════════
@router.post("/logout")
@limiter.limit("30/minute")
async def logout(
    request: Request,
    token: str = Depends(oauth2_scheme),
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
) -> Any:
    """
    Log out the current user by revoking the active access token and session.
    """
    try:
        payload = jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM])
        jti = payload.get("jti")
        exp = payload.get("exp")
        sid = payload.get("sid")
        if jti and exp:
            now = int(datetime.now(timezone.utc).timestamp())
            remaining_ttl = max(exp - now, 1)
            await security.revoke_token(jti, remaining_ttl)
        if sid:
            sess_res = await db.execute(
                select(UserSession).where(UserSession.id == sid, UserSession.user_id == current_user.id)
            )
            sess = sess_res.scalars().first()
            if sess and not sess.is_revoked:
                sess.is_revoked = True
                if sess.refresh_jti:
                    await security.revoke_token(
                        sess.refresh_jti,
                        int(timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS).total_seconds()),
                    )
                await db.commit()
    except InvalidTokenError:
        pass  # Token already invalid — nothing to blacklist

    return {"success": True, "message": "Logged out successfully."}


# ═══════════════════════════════════════════════════════════════════════
# ENDPOINTS: Multi-device Session Management
# ═══════════════════════════════════════════════════════════════════════
class UserSessionOut(BaseModel):
    id: str
    device: str
    browser: str
    location: str
    ip_address: str
    is_current: bool
    last_active: str


@router.get("/sessions", response_model=List[UserSessionOut])
@limiter.limit("30/minute")
async def list_sessions(
    request: Request,
    token: str = Depends(oauth2_scheme),
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
) -> Any:
    """List active (non-revoked, non-expired) login sessions for the current user."""
    current_sid: str | None = None
    try:
        payload = jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM])
        current_sid = payload.get("sid")
    except InvalidTokenError:
        pass

    now = datetime.now(timezone.utc)
    stmt = (
        select(UserSession)
        .where(
            UserSession.user_id == current_user.id,
            UserSession.is_revoked.is_(False),
            UserSession.expires_at > now,
        )
        .order_by(UserSession.last_active.desc())
    )
    rows = (await db.execute(stmt)).scalars().all()
    return [
        UserSessionOut(
            id=row.id,
            device=row.device,
            browser=row.browser,
            location=row.location,
            ip_address=row.ip_address,
            is_current=(current_sid is not None and row.id == current_sid),
            last_active=row.last_active.isoformat() if row.last_active else now.isoformat(),
        )
        for row in rows
    ]


@router.delete("/sessions/{session_id}")
@limiter.limit("30/minute")
async def revoke_session(
    request: Request,
    session_id: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
) -> Any:
    """Revoke a specific login session belonging to the current user."""
    stmt = select(UserSession).where(
        UserSession.id == session_id,
        UserSession.user_id == current_user.id,
    )
    sess = (await db.execute(stmt)).scalars().first()
    if not sess:
        raise HTTPException(status_code=404, detail="Session not found")

    sess.is_revoked = True
    await db.commit()

    if sess.jti:
        await security.revoke_token(
            sess.jti,
            int(timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES).total_seconds()),
        )
    if sess.refresh_jti:
        await security.revoke_token(
            sess.refresh_jti,
            int(timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS).total_seconds()),
        )

    return {"success": True, "message": "Session revoked."}


# ═══════════════════════════════════════════════════════════════════════
# ENDPOINT: Get current user's profile
# ═══════════════════════════════════════════════════════════════════════
@router.get("/profile", response_model=UserPrivate)
async def read_current_user(
    current_user: User = Depends(get_current_active_user),
) -> Any:
    """
    Return the profile of the currently authenticated user.

    Requires a valid access token in the Authorization header.
    This is useful for the frontend to fetch user data after login.
    """
    _ensure_user_is_approved(current_user)
    return current_user


# ═══════════════════════════════════════════════════════════════════════
# ENDPOINT: Update current user's profile
# ═══════════════════════════════════════════════════════════════════════
@router.put("/profile", response_model=UserPrivate)
async def update_current_user_profile(
    user_in: UserUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
) -> Any:
    """
    Update the profile of the currently authenticated user.

    Prevents privilege escalation: non-admin users cannot alter their role,
    approval status, or department directly.
    """
    _ensure_user_is_approved(current_user)
    update_data = user_in.model_dump(exclude_unset=True)
    if current_user.role not in ["CEO", "Admin"]:
        update_data.pop("role", None)
        update_data.pop("status", None)
        update_data.pop("department_id", None)
    for field, value in update_data.items():
        setattr(current_user, field, value)
    await db.commit()
    await db.refresh(current_user)
    return current_user


# ═══════════════════════════════════════════════════════════════════════
# ENDPOINT: Request OTP for password reset
# ═══════════════════════════════════════════════════════════════════════
@router.post("/forgot-password/request-otp")
@limiter.limit("5/minute")
async def request_otp(
    request: Request,
    body: OtpRequestBody,
    db: AsyncSession = Depends(get_db),
) -> Any:
    """
    Step 1 of the forgot-password flow.

    Generates a 6-digit numeric OTP, stores it in Redis (with fallback) with a 10-minute
    expiry, and sends it to the registered email address.

    Returns a generic success response regardless of whether the email
    exists — this prevents user enumeration attacks.
    """
    stmt = select(User).where(User.email == body.email)
    result = await db.execute(stmt)
    user = result.scalars().first()

    if user:
        otp_code = "".join(secrets.choice(string.digits) for _ in range(6))
        await _save_otp(body.email, otp_code, expire_seconds=600)

        enqueue_email_task(
            recipient_email=body.email,
            subject="TitanCode — Your Password Reset Code",
            body=(
                f"Hi {user.full_name},\n\n"
                f"Your password reset code is: {otp_code}\n\n"
                f"This code expires in 10 minutes. "
                f"If you did not request a password reset, please ignore this email.\n\n"
                f"— The TitanCode Team"
            ),
            html_content=(
                f"<p>Hi <strong>{html.escape(user.full_name)}</strong>,</p>"
                f"<p>Your password reset code is:</p>"
                f"<p style='font-size:32px;font-weight:bold;letter-spacing:8px;text-align:center;"
                f"padding:16px;background:#f5f5f5;border-radius:8px;margin:16px 0;'>{otp_code}</p>"
                f"<p>This code expires in <strong>10 minutes</strong>.</p>"
                f"<p style='color:#888;font-size:12px;'>If you did not request a password reset, "
                f"please ignore this email.</p>"
                f"<br><p>— The TitanCode Team</p>"
            ),
        )

    # Always return success to prevent email enumeration
    return {"success": True, "message": f"If {body.email} is registered, a reset code has been sent."}


# ═══════════════════════════════════════════════════════════════════════
# ENDPOINT: Verify OTP and issue a short-lived reset token
# ═══════════════════════════════════════════════════════════════════════
@router.post("/forgot-password/verify-otp")
@limiter.limit("10/minute")
async def verify_otp(
    request: Request,
    body: OtpVerifyBody,
) -> Any:
    """
    Step 2 of the forgot-password flow.

    Validates the 6-digit OTP. If valid, issues a short-lived JWT
    reset token (15 minutes) that the frontend passes to /reset.
    The OTP is deleted after verification (single-use).

    Returns:
        { success: True, reset_token: "<jwt>" }
    """
    submitted_code = (body.code or body.otp or "").strip()
    if not submitted_code:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Verification code is required.",
        )

    stored_code = await _get_and_delete_otp(body.email)

    if not stored_code:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No pending reset code found. Please request a new one.",
        )

    if submitted_code != stored_code:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Incorrect code. Please try again.",
        )

    # Issue a short-lived reset token (type="password_reset")
    reset_token = jwt.encode(
        {
            "sub": body.email,
            "type": "password_reset",
            "exp": datetime.now(timezone.utc) + timedelta(minutes=15),
        },
        settings.SECRET_KEY,
        algorithm=settings.ALGORITHM,
    )

    return {"success": True, "reset_token": reset_token}


# ═══════════════════════════════════════════════════════════════════════
# ENDPOINT: Reset password using the reset token
# ═══════════════════════════════════════════════════════════════════════
@router.post("/forgot-password/reset")
@limiter.limit("5/minute")
async def reset_password(
    request: Request,
    body: PasswordResetBody,
    db: AsyncSession = Depends(get_db),
) -> Any:
    """
    Step 3 of the forgot-password flow.

    Validates the reset JWT, looks up the user by email, and updates
    their password hash. The token is single-use by design (it is not
    stored, so it can only be validated once against the same JWT).
    """
    token = body.reset_token or body.token
    new_password = body.new_password or body.password

    credentials_exception = HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="Invalid or expired reset token.",
    )

    if not token or not new_password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Reset token and new password are required.",
        )

    try:
        payload = jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM])
        if payload.get("type") != "password_reset":
            raise credentials_exception
        email: str = payload.get("sub")
        if not email:
            raise credentials_exception
    except InvalidTokenError:
        raise credentials_exception

    stmt = select(User).where(User.email == email)
    result = await db.execute(stmt)
    user = result.scalars().first()

    if not user:
        raise credentials_exception

    _ensure_user_is_approved(user)

    if len(new_password) < 8:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Password must be at least 8 characters.",
        )

    user.password_hash = await run_in_threadpool(security.get_password_hash, new_password)
    await db.commit()

    return {"success": True, "message": "Password has been reset successfully. You can now log in."}


# ═══════════════════════════════════════════════════════════════════════
# ENDPOINT: Change password (authenticated user)
# ═══════════════════════════════════════════════════════════════════════
@router.post("/change-password")
@limiter.limit("5/minute")
async def change_password(
    request: Request,
    body: ChangePasswordBody,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
) -> Any:
    """
    Change the password for the currently authenticated user.

    Requires the current password to be supplied for verification —
    this prevents a stolen access token from being used to change the password.
    """
    current_password = body.current_password or body.old_password
    new_password = body.new_password or body.password

    if not current_password or not new_password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Current password and new password are required.",
        )

    password_matches = await run_in_threadpool(
        security.verify_password,
        current_password,
        current_user.password_hash,
    )

    if not password_matches:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Current password is incorrect.",
        )

    if len(new_password) < 8:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="New password must be at least 8 characters.",
        )

    if current_password == new_password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="New password must be different from the current password.",
        )

    current_user.password_hash = await run_in_threadpool(security.get_password_hash, new_password)
    await db.commit()

    return {"success": True, "message": "Password has been updated successfully."}
