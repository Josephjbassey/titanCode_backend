"""
TitanCode Technologies — KYC Endpoints
========================================
Proxy layer between the frontend and Didit identity verification.
The frontend never learns which KYC provider is in use — it only
calls our own API and receives a session URL it can redirect to.

Routes (all prefixed with /api/v1/kyc):
    POST /session   — Create a Didit verification session, return redirect URL
    GET  /status    — Return the current user's KYC status
"""

import logging
import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

from app.core.config import settings
from app.db.database import get_db
from app.db.models import User
from app.api.v1.endpoints.auth import get_current_user

router = APIRouter()
logger = logging.getLogger(__name__)

# ── Didit API base ──────────────────────────────────────────────────────
_DIDIT_API_BASE = "https://apx.didit.me/v2"
_DIDIT_AUTH_URL = "https://apx.didit.me/auth/v2/token/"


# ═══════════════════════════════════════════════════════════════════════
# INTERNAL HELPERS
# ═══════════════════════════════════════════════════════════════════════

async def _get_didit_access_token() -> str:
    """Exchange client credentials for a short-lived Didit access token."""
    client_id = settings.DIDIT_CLIENT_ID
    client_secret = settings.DIDIT_CLIENT_SECRET
    if not client_id or not client_secret:
        raise HTTPException(status_code=503, detail="Identity verification is not configured")

    async with httpx.AsyncClient(timeout=10) as client:
        response = await client.post(
            _DIDIT_AUTH_URL,
            data={"grant_type": "client_credentials"},
            auth=(client_id, client_secret),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )

    if response.status_code != 200:
        logger.error("Didit token request failed: status=%s body=%s", response.status_code, response.text)
        raise HTTPException(status_code=503, detail="Identity verification service unavailable")

    return response.json().get("access_token", "")


# ═══════════════════════════════════════════════════════════════════════
# SCHEMAS
# ═══════════════════════════════════════════════════════════════════════

class KYCSessionResponse(BaseModel):
    redirect_url: str       # Where the frontend should redirect the user


class KYCStatusResponse(BaseModel):
    kyc_status: str         # not_started | pending | approved | declined
    kyc_verified_at: str | None = None


# ═══════════════════════════════════════════════════════════════════════
# POST /kyc/session — Create a Didit verification session
# ═══════════════════════════════════════════════════════════════════════

@router.post("/session", response_model=KYCSessionResponse)
async def create_kyc_session(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Creates a Didit identity verification session for the authenticated user.
    Returns a redirect URL the frontend can use — provider name is never exposed.
    """
    if current_user.kyc_status == "approved":
        raise HTTPException(status_code=400, detail="Identity already verified")

    access_token = await _get_didit_access_token()

    async with httpx.AsyncClient(timeout=10) as client:
        response = await client.post(
            f"{_DIDIT_API_BASE}/session/",
            json={
                "vendor_data": str(current_user.id),   # Our user ID — comes back in webhook
                "callback": f"{settings.FRONTEND_URL}/verify/complete",
            },
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
            },
        )

    if response.status_code not in (200, 201):
        logger.error("Didit session creation failed: status=%s body=%s", response.status_code, response.text)
        raise HTTPException(status_code=503, detail="Could not start identity verification")

    data = response.json()
    session_id = data.get("session_id") or data.get("id")
    redirect_url = data.get("url") or data.get("redirect_url") or data.get("verification_url")

    if not redirect_url:
        logger.error("Didit session response missing URL: %s", data)
        raise HTTPException(status_code=503, detail="Could not start identity verification")

    # Persist the session reference so the webhook can match it
    current_user.kyc_session_id = session_id
    current_user.kyc_status = "pending"
    await db.commit()

    return KYCSessionResponse(redirect_url=redirect_url)


# ═══════════════════════════════════════════════════════════════════════
# GET /kyc/status — Return the current user's KYC status
# ═══════════════════════════════════════════════════════════════════════

@router.get("/status", response_model=KYCStatusResponse)
async def get_kyc_status(
    current_user: User = Depends(get_current_user),
):
    """Returns the authenticated user's KYC verification status."""
    return KYCStatusResponse(
        kyc_status=current_user.kyc_status,
        kyc_verified_at=(
            current_user.kyc_verified_at.isoformat()
            if current_user.kyc_verified_at
            else None
        ),
    )
