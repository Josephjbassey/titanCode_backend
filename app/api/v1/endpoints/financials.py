"""
TitanCode Technologies — Financials & Withdrawals
=====================================================
This module manages the corporate treasury (Company Wallet) and user payouts.
It implements a secure withdrawal workflow with status tracking.
"""

import copy
import json
import time
import uuid
import logging
import httpx
from decimal import Decimal
from contextlib import nullcontext
from typing import Any, List
from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, update

from app.core.config import settings
from app.db.database import get_db
from app.db.models import CompanyWallet, Withdrawal, User, Wallet, PayoutInvoice, Transaction, Project, AuditLog, utcnow
from app.schemas.financials import (
    CompanyWallet as WalletSchema, 
    Withdrawal as WithdrawalSchema, 
    WithdrawalCreate, 
    WithdrawalAction,
    PayoutInvoice as PayoutInvoiceSchema,
    WithdrawalListResponse,
)
from app.api.v1.endpoints.auth import get_current_user, RoleChecker
from app.core.tasks import enqueue_email_task, enqueue_websocket_task
from app.core.rate_limiter import limiter
from app.core.currency import (
    to_subunits,
    from_subunits,
    distribute_subunits_equally,
    split_subunits_by_percentages,
)
from starlette.requests import Request
from sqlalchemy import func

logger = logging.getLogger(__name__)

# Backward-compatibility alias for test patchers
send_email = enqueue_email_task
from app.core.notifications import manager as notification_manager

# Create the router
router = APIRouter()

# ── RBAC Dependencies ──────────────────────────────────────────────────
allow_admins = RoleChecker(["CEO", "Admin"])

WITHDRAWAL_ALLOWED_TRANSITIONS = {
    "pending": {"approved", "rejected"},
    "approved": {"paid"},
    "rejected": set(),
    "paid": set(),
}


@router.get("/dashboard/operations")
async def operations_dashboard(
    db: AsyncSession = Depends(get_db),
    _current_user: User = Depends(allow_admins),
) -> Any:
    pending_withdrawals = (
        await db.execute(select(func.count(Withdrawal.id)).where(Withdrawal.status == "pending"))
    ).scalar_one()
    approved_withdrawals = (
        await db.execute(select(func.count(Withdrawal.id)).where(Withdrawal.status == "approved"))
    ).scalar_one()
    paid_withdrawals = (
        await db.execute(select(func.count(Withdrawal.id)).where(Withdrawal.status == "paid"))
    ).scalar_one()
    completed_projects = (
        await db.execute(select(func.count(Project.id)).where(Project.status == "completed"))
    ).scalar_one()
    pending_projects = (
        await db.execute(select(func.count(Project.id)).where(Project.status == "pending"))
    ).scalar_one()
    active_projects = (
        await db.execute(select(func.count(Project.id)).where(Project.status == "active"))
    ).scalar_one()
    return {
        "projects": {"pending": pending_projects, "active": active_projects, "completed": completed_projects},
        "withdrawals": {
            "pending": pending_withdrawals,
            "approved": approved_withdrawals,
            "paid": paid_withdrawals,
        },
    }


# ═══════════════════════════════════════════════════════════════════════
# GET /financials/company-wallet — View Corporate Treasury
# ═══════════════════════════════════════════════════════════════════════
@router.get("/company-wallet", response_model=WalletSchema)
async def get_company_wallet(
    db: AsyncSession = Depends(get_db),
    _current_user: User = Depends(allow_admins),
) -> Any:
    """
    Retrieve the current balance of the global company treasury.
    Accessible only to CEO and Admin roles.
    """
    result = await db.execute(select(CompanyWallet))
    wallet = result.scalars().first()
    if not wallet:
        # Bootstrap the wallet if it doesn't exist yet
        wallet = CompanyWallet(balance=Decimal("0.00"))
        db.add(wallet)
        await db.commit()
        await db.refresh(wallet)
    return wallet


# ═══════════════════════════════════════════════════════════════════════
# POST /financials/withdrawals/request — Request Payout
# ═══════════════════════════════════════════════════════════════════════
@router.post("/withdrawals/request", response_model=WithdrawalSchema, status_code=status.HTTP_201_CREATED)
async def request_withdrawal(
    withdrawal_in: WithdrawalCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Any:
    """
    Request a payout of earned funds to an external bank account.

    Workflow Logic:
    1. Verify user has enough balance in their personal wallet.
    2. Immediately deduct the requested amount (escrow/hold).
    3. Create a `pending` withdrawal record for admin review.

    Args:
        withdrawal_in: Amount and optional custom bank info.

    Returns:
        WithdrawalSchema: The created request.
    """
    bank_info = withdrawal_in.bank_info or current_user.bank_account_number
    if not bank_info:
        raise HTTPException(status_code=400, detail="Bank info is required before requesting withdrawal")
    if withdrawal_in.amount <= 0:
        raise HTTPException(status_code=400, detail="Withdrawal amount must be greater than zero")
    # Enforce min/max withdrawal limits from settings
    withdrawal_settings = await _get_active_settings()
    min_withdrawal = withdrawal_settings.get("min_withdrawal_amount", 50.0)
    max_withdrawal = withdrawal_settings.get("max_withdrawal_amount")
    if withdrawal_in.amount < min_withdrawal:
        raise HTTPException(
            status_code=400,
            detail=f"Minimum withdrawal amount is {min_withdrawal:.2f}"
        )
    if max_withdrawal and withdrawal_in.amount > max_withdrawal:
        raise HTTPException(
            status_code=400,
            detail=f"Maximum withdrawal amount is {max_withdrawal:.2f}"
        )

    tx_ctx = nullcontext() if db.in_transaction() else db.begin()
    async with tx_ctx:
        result = await db.execute(
            select(Wallet).where(Wallet.user_id == current_user.id).with_for_update()
        )
        user_wallet = result.scalars().first()
        currency = getattr(user_wallet, "currency", "USD") if user_wallet else "USD"
        
        amount_subunits = to_subunits(withdrawal_in.amount, currency=currency)
        if amount_subunits <= 0:
            raise HTTPException(status_code=400, detail="Withdrawal amount must be greater than zero")

        clean_amount = from_subunits(amount_subunits, currency=currency)
        wallet_subunits = to_subunits(user_wallet.balance, currency=currency) if user_wallet else 0
        if not user_wallet or wallet_subunits < amount_subunits:
            raise HTTPException(status_code=400, detail="Insufficient funds in your personal wallet")

        withdrawal = Withdrawal(
            user_id=current_user.id,
            amount=clean_amount,
            bank_info=bank_info,
            status="pending"
        )
        db.add(withdrawal)
        user_wallet.balance = from_subunits(wallet_subunits - amount_subunits, currency=currency)
        db.add(
            Transaction(
                wallet_id=user_wallet.id,
                amount=clean_amount,
                transaction_type="debit",
                description=f"Withdrawal request #{current_user.id} (pending)",
                reference_id=f"withdrawal:pending:user:{current_user.id}:{utcnow().isoformat()}",
            )
        )
    if db.in_transaction():
        await db.commit()

    await db.refresh(withdrawal)
    return withdrawal


# ═══════════════════════════════════════════════════════════════════════
# GET /financials/withdrawals — View Requests
# ═══════════════════════════════════════════════════════════════════════
@router.get("/withdrawals", response_model=WithdrawalListResponse)
async def list_withdrawals(
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    status_filter: str | None = Query(None, alias="status"),
    user_id: int | None = Query(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Any:
    """
    List withdrawal requests.
    - Admins see all requests across the platform.
    - Users see only their own requests.
    """
    filters = []
    if status_filter:
        filters.append(Withdrawal.status == status_filter)
    if current_user.role in ["CEO", "Admin"]:
        if user_id is not None:
            filters.append(Withdrawal.user_id == user_id)
    else:
        filters.append(Withdrawal.user_id == current_user.id)

    total = (await db.execute(select(func.count(Withdrawal.id)).where(*filters))).scalar_one()
    result = await db.execute(
        select(Withdrawal)
        .where(*filters)
        .order_by(Withdrawal.created_at.desc())
        .offset(offset)
        .limit(limit)
    )
    items = result.scalars().all()
    next_offset = offset + limit if offset + limit < total else None
    return {"items": items, "total": total, "limit": limit, "offset": offset, "next_offset": next_offset}


# ═══════════════════════════════════════════════════════════════════════
# POST /financials/withdrawals/{id}/action — Approve/Reject (Admin)
# ═══════════════════════════════════════════════════════════════════════
@router.post("/withdrawals/{withdrawal_id}/action", response_model=WithdrawalSchema)
async def process_withdrawal(
    withdrawal_id: int,
    action: WithdrawalAction,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(allow_admins),
) -> Any:
    """
    Change the status of a withdrawal request (Admin only).

    If the request is `rejected`, the system automatically returns the 
    escrowed funds to the user's personal wallet.

    Args:
        withdrawal_id: ID of the payout request.
        action: New status (approved | rejected | paid).

    Returns:
        WithdrawalSchema: The updated request record.
    """
    result = await db.execute(
        select(Withdrawal).where(Withdrawal.id == withdrawal_id).with_for_update()
    )
    withdrawal = result.scalars().first()
    if not withdrawal:
        raise HTTPException(status_code=404, detail="Withdrawal request not found")

    current_status = withdrawal.status
    target_status = action.status or (
        {"approve": "approved", "reject": "rejected", "pay": "paid"}.get(action.action, action.action)
        if action.action else None
    )
    if not target_status:
        raise HTTPException(status_code=400, detail="Missing withdrawal action or status")

    if target_status == "paid":
        if not action.idempotency_key:
            raise HTTPException(
                status_code=400,
                detail="idempotency_key is required when status is paid",
            )
        payout_key = action.idempotency_key
        if (
            withdrawal.external_payout_idempotency_key
            and withdrawal.external_payout_idempotency_key != payout_key
        ):
            raise HTTPException(
                status_code=409,
                detail="Withdrawal already has a different external payout idempotency key",
            )
        if current_status == "paid":
            # Idempotent replay with matching key
            return withdrawal

        if not withdrawal.external_payout_idempotency_key:
            withdrawal.external_payout_idempotency_key = payout_key

        # ── Paystack Transfers: create recipient + initiate transfer ──
        if settings.PAYSTACK_SECRET_KEY:
            from app.services.paystack_transfer_service import (
                PaystackTransferService,
                PaystackTransferError,
            )
            try:
                user_res = await db.execute(select(Wallet).where(Wallet.user_id == withdrawal.user_id))
                u_wallet = user_res.scalars().first()
                currency = getattr(u_wallet, "currency", "NGN") if u_wallet else "NGN"
                amount_subunits = to_subunits(withdrawal.amount, currency=currency)

                # Look up the staff member's name for the recipient
                staff_res = await db.execute(select(User).where(User.id == withdrawal.user_id))
                staff_user = staff_res.scalars().first()
                staff_name = staff_user.full_name if staff_user else f"Staff #{withdrawal.user_id}"

                svc = PaystackTransferService(secret_key=settings.PAYSTACK_SECRET_KEY)

                # Resolve or create a Paystack transfer recipient from stored bank_info
                recipient_code = await svc.get_or_create_recipient_from_bank_info(
                    bank_info=str(withdrawal.bank_info or ""),
                    staff_name=staff_name,
                    currency=currency,
                )

                # Initiate the actual transfer
                transfer_data = await svc.initiate_transfer(
                    amount_subunits=amount_subunits,
                    recipient_code=recipient_code,
                    reference=withdrawal.external_payout_idempotency_key,
                    reason=f"TitanCode payout #{withdrawal.id} — {staff_name}",
                    currency=currency,
                )
                logger.info(
                    "Paystack transfer initiated for withdrawal %d: code=%s status=%s",
                    withdrawal.id,
                    transfer_data.get("transfer_code"),
                    transfer_data.get("status"),
                )
            except PaystackTransferError as exc:
                logger.error(
                    "Paystack transfer failed for withdrawal %d: %s",
                    withdrawal.id, exc,
                    extra={"raw": exc.raw},
                )
                raise HTTPException(
                    status_code=502,
                    detail=f"Payment gateway error: {exc}. Withdrawal not processed.",
                )
            except Exception as exc:
                logger.warning(
                    "Unexpected Paystack error for withdrawal %d: %s",
                    withdrawal.id, exc,
                )
                raise HTTPException(
                    status_code=502,
                    detail="Payment gateway unavailable. Try again shortly.",
                )

    # Idempotent replay: avoid repeated side effects (refunds/notifications/email).
    if target_status == current_status:
        return withdrawal

    if target_status not in WITHDRAWAL_ALLOWED_TRANSITIONS.get(current_status, set()):
        raise HTTPException(
            status_code=409,
            detail=f"Illegal withdrawal transition: {current_status} -> {target_status}",
        )

    # Handle fund restoration on rejection
    if target_status == "rejected":
        result = await db.execute(
            select(Wallet).where(Wallet.user_id == withdrawal.user_id).with_for_update()
        )
        user_wallet = result.scalars().first()
        if user_wallet:
            w_curr = getattr(user_wallet, "currency", "USD") or "USD"
            w_subunits = to_subunits(user_wallet.balance, currency=w_curr)
            refund_subunits = to_subunits(withdrawal.amount, currency=w_curr)
            clean_refund = from_subunits(refund_subunits, currency=w_curr)

            user_wallet.balance = from_subunits(w_subunits + refund_subunits, currency=w_curr)
            db.add(
                Transaction(
                    wallet_id=user_wallet.id,
                    amount=clean_refund,
                    transaction_type="credit",
                    description=f"Withdrawal #{withdrawal.id} rejected - funds restored",
                    reference_id=f"withdrawal:refund:{withdrawal.id}",
                )
            )

    # Update status and reviewer atomically to prevent concurrent race transitions
    stmt = (
        update(Withdrawal)
        .where(Withdrawal.id == withdrawal_id, Withdrawal.status == current_status)
        .values(
            status=target_status,
            reviewed_by=current_user.id,
            external_payout_idempotency_key=withdrawal.external_payout_idempotency_key,
        )
    )
    upd_res = await db.execute(stmt)
    if upd_res.rowcount == 0:
        await db.rollback()
        raise HTTPException(
            status_code=409,
            detail="Withdrawal status was updated concurrently by another operation.",
        )

    withdrawal.status = target_status
    withdrawal.reviewed_by = current_user.id
    
    # Audit log entry for tracking
    db.add(
        AuditLog(
            actor_type="admin",
            actor_id=current_user.id,
            action=f"withdrawal_{target_status}",
            target_type="withdrawal",
            target_id=withdrawal.id,
            details={
                "amount": str(withdrawal.amount),
                "idempotency_key": withdrawal.external_payout_idempotency_key,
                "provider": "paystack",
            },
        )
    )

    await db.commit()
    await db.refresh(withdrawal)

    # Notify the user of the action taken on their withdrawal request
    notification_messages = {
        "approved": (
            "Withdrawal Approved ✅",
            f"Your withdrawal of ${withdrawal.amount} has been approved and is being processed.",
        ),
        "rejected": (
            "Withdrawal Rejected ❌",
            f"Your withdrawal of ${withdrawal.amount} was rejected. The funds have been returned to your wallet.",
        ),
        "paid": (
            "Payout Sent! 💸",
            f"Your payout of ${withdrawal.amount} has been sent. Check your bank account!",
        ),
    }

    title, message_text = notification_messages.get(
        target_status, ("Withdrawal Update", f"Your withdrawal status is now: {target_status}")
    )

    # Real-time WebSocket push
    enqueue_websocket_task(
        user_id=withdrawal.user_id,
        message={
            "type": "withdrawal_update",
            "title": title,
            "message": message_text,
            "withdrawal_id": withdrawal.id,
            "status": target_status,
        },
    )

    # Fetch user info for email
    user_result = await db.execute(select(User).where(User.id == withdrawal.user_id))
    notified_user = user_result.scalars().first()
    if notified_user and notified_user.email:
        enqueue_email_task(
            recipient_email=notified_user.email,
            subject=f"Withdrawal Update: {title}",
            body=(
                f"Hi {notified_user.full_name},\n\n"
                f"{message_text}\n\n"
                f"Amount: ${withdrawal.amount}\n"
                f"Status: {target_status.upper()}\n\n"
                f"— The TitanCode Finance Team"
            ),
            html_content=(
                f"<p>Hi <strong>{notified_user.full_name}</strong>,</p>"
                f"<p>{message_text}</p>"
                f"<table style='border-collapse:collapse;font-family:sans-serif;'>"
                f"<tr><td style='padding:6px;font-weight:bold;'>Amount</td><td style='padding:6px;'>${withdrawal.amount}</td></tr>"
                f"<tr><td style='padding:6px;font-weight:bold;'>Status</td><td style='padding:6px;'>{target_status.upper()}</td></tr>"
                f"</table>"
                f"<br><p>— The TitanCode Finance Team</p>"
            ),
        )

    return withdrawal


# ═══════════════════════════════════════════════════════════════════════
# POST /payouts/{id}/approve — Approve Project Payout (Admin)
# ═══════════════════════════════════════════════════════════════════════
@router.post("/payouts/{invoice_id}/approve", response_model=PayoutInvoiceSchema)
@limiter.limit("5/minute")
async def approve_payout(
    request: Request,
    invoice_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(allow_admins),
) -> Any:
    """
    Approve an internal project payout invoice (CEO/Admin only).
    
    This is the "Safety Net" before funds are considered 'locked' 
    for bank transfer in future phases.
    
    Constraints:
    - Strictly protected by Admin RBAC.
    - Rate limited to 5 requests per minute per IP.
    """
    result = await db.execute(select(PayoutInvoice).where(PayoutInvoice.id == invoice_id))
    invoice = result.scalars().first()
    
    if not invoice:
        raise HTTPException(status_code=404, detail="Payout invoice not found")
        
    if invoice.is_approved:
        raise HTTPException(status_code=400, detail="Payout invoice is already approved")

    # Flip the approval bit
    invoice.is_approved = True
    invoice.processed_at = utcnow() # From db.models
    
    await db.commit()
    await db.refresh(invoice)
    return invoice


# ═══════════════════════════════════════════════════════════════════════
# SYSTEM SETTINGS & SALARY PROFIT SPLIT LOGIC
# ═══════════════════════════════════════════════════════════════════════

class PricingTierModel(BaseModel):
    id: str
    label: str
    min_amount: float
    max_amount: float | None = None
    description: str = ""
    is_active: bool = True


class SocialsModel(BaseModel):
    linkedin: str = ""
    twitter: str = ""
    instagram: str = ""
    tiktok: str = ""
    github: str = ""


class CompanyProfileModel(BaseModel):
    legal_name: str = "TitanCode Technologies Inc."
    phone: str = "+233(0)546606807"
    address: str = "Remote"
    website_url: str = "https://titancode.tech"
    payment_redirect_url: str = "https://titancode.tech/payments/complete"
    email_from_name: str = "TitanCode Technologies"
    email_signature: str = "— TitanCode Finance Team"
    socials: SocialsModel = SocialsModel()
    it_github_issues_url: str = "https://github.com/titancode/titancode/issues"
    it_slack_channel_url: str = "https://slack.com/app_redirect?channel=it-support"
    calendly_url: str = ""
    whatsapp_number: str = "+233(0)546606807"
    copyright_year: int = 2026


class FinancialSettingsModel(BaseModel):
    company_name: str = "TitanCode Technologies Inc."
    support_email: str = "support@titancode.tech"
    currency: str = "USD"
    timezone: str = "UTC"
    split_model: str = "three_tier_60_15_25"  # "standard_70_30" | "three_tier_60_15_25" | "custom"
    platform_split_percent: float = 25.0
    overhead_split_percent: float = 15.0
    member_split_percent: float = 60.0
    notify_on_milestone: bool = True
    notify_on_withdrawal: bool = True
    pricing_tiers: List[PricingTierModel] = []
    company_profile: CompanyProfileModel = CompanyProfileModel()
    role_weights: dict[str, float] = {
        "CEO": 2.0,
        "Admin": 1.8,
        "Manager": 1.5,
        "Team Lead": 1.3,
        "Member": 1.0,
        "Assistant": 0.8,
        "HR": 1.0,
    }
    min_withdrawal_amount: float = 50.0
    max_withdrawal_amount: float | None = None


class SalaryProjectionResponse(BaseModel):
    total_budget: float
    split_model: str = "three_tier_60_15_25"
    platform_split_percent: float
    overhead_split_percent: float = 0.0
    member_split_percent: float
    platform_treasury_share: float
    overhead_pool_share: float = 0.0
    team_pool_share: float
    member_count: int
    projected_salary_per_member: float


_DEFAULT_PRICING_TIERS = [
    {"id": "tier-1", "label": "Starter", "min_amount": 10000, "max_amount": 20000, "description": "Rapid MVP — Core features, 1-2 month delivery", "is_active": True},
    {"id": "tier-2", "label": "Standard", "min_amount": 20000, "max_amount": 40000, "description": "Full product — API integrations, admin panel, 2-3 month delivery", "is_active": True},
    {"id": "tier-3", "label": "Professional", "min_amount": 40000, "max_amount": 75000, "description": "Scale-ready — Multi-tenant, advanced analytics, 3-6 month delivery", "is_active": True},
    {"id": "tier-4", "label": "Enterprise", "min_amount": 75000, "max_amount": None, "description": "Custom — Dedicated team, SLA, compliance, ongoing support", "is_active": True},
]

_DEFAULT_SETTINGS = {
    "company_name": "TitanCode Technologies Inc.",
    "support_email": "support@titancode.tech",
    "currency": "USD",
    "timezone": "UTC",
    "split_model": "three_tier_60_15_25",
    "platform_split_percent": 25.0,
    "overhead_split_percent": 15.0,
    "member_split_percent": 60.0,
    "notify_on_milestone": True,
    "notify_on_withdrawal": True,
    "pricing_tiers": _DEFAULT_PRICING_TIERS,
    "role_weights": {
        "CEO": 2.0,
        "Admin": 1.8,
        "Manager": 1.5,
        "Team Lead": 1.3,
        "Member": 1.0,
        "Assistant": 0.8,
        "HR": 1.0,
    },
    "min_withdrawal_amount": 50.0,
    "max_withdrawal_amount": None,
    "company_profile": {
        "legal_name": "TitanCode Technologies Inc.",
        "phone": "+233(0)546606807",
        "address": "Remote",
        "website_url": "https://titancode.tech",
        "payment_redirect_url": "https://titancode.tech/payments/complete",
        "email_from_name": "TitanCode Technologies",
        "email_signature": "— TitanCode Finance Team",
        "socials": {"linkedin": "", "twitter": "", "instagram": "", "tiktok": "", "github": ""},
        "it_github_issues_url": "https://github.com/titancode/titancode/issues",
        "it_slack_channel_url": "https://slack.com/app_redirect?channel=it-support",
        "calendly_url": "",
        "whatsapp_number": "+233(0)546606807",
        "copyright_year": 2026,
    },
}
_SETTINGS_CACHE = dict(_DEFAULT_SETTINGS)
SETTINGS_REDIS_KEY = "titancode:financial_settings"


# Settings are read on every payout and settings page load. Each uncached read
# opens a Redis connection (several billable commands), so keep the last value
# in-process for a short time. Updates through PUT /settings refresh it at once;
# a change made by another process shows up within the TTL.
_SETTINGS_LOCAL_TTL_SECONDS = 60.0
_settings_local: tuple[float, dict] | None = None


def reset_settings_cache() -> None:
    """Forget the in-process copy of the settings (used by tests)."""
    global _settings_local
    _settings_local = None


async def _get_active_settings() -> dict:
    global _settings_local
    now = time.monotonic()
    if _settings_local is not None and _settings_local[0] > now:
        return copy.deepcopy(_settings_local[1])
    try:
        redis = Redis.from_url(settings.REDIS_URL, decode_responses=True)
        try:
            raw = await redis.get(SETTINGS_REDIS_KEY)
        finally:
            await redis.aclose()
        value = json.loads(raw) if raw else dict(_SETTINGS_CACHE)
        _settings_local = (now + _SETTINGS_LOCAL_TTL_SECONDS, value)
        return copy.deepcopy(value)
    except Exception:
        pass
    return dict(_SETTINGS_CACHE)


@router.get("/settings", response_model=FinancialSettingsModel)
async def get_financial_settings(
    _current_user: User = Depends(get_current_user),
) -> Any:
    """
    Get current global agency settings including profit split percentages.
    Available to all authenticated members.
    """
    data = await _get_active_settings()
    return FinancialSettingsModel(**data)


@router.put("/settings", response_model=FinancialSettingsModel)
async def update_financial_settings(
    payload: FinancialSettingsModel,
    _current_user: User = Depends(allow_admins),
) -> Any:
    """
    Update global agency and profit split settings. Restricted to CEO/Admin.
    Enforces that platform_split_percent + overhead_split_percent + member_split_percent equals 100%.
    """
    total_split = payload.platform_split_percent + payload.overhead_split_percent + payload.member_split_percent
    if abs(total_split - 100.0) > 0.01:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Profit split percentages must total 100%. Got {total_split:.2f}% (Platform Treasury: {payload.platform_split_percent}%, Non-Billable Overhead: {payload.overhead_split_percent}%, Squad Pool: {payload.member_split_percent}%)",
        )

    updated_dict = payload.model_dump()
    _SETTINGS_CACHE.update(updated_dict)
    global _settings_local
    _settings_local = (time.monotonic() + _SETTINGS_LOCAL_TTL_SECONDS, copy.deepcopy(updated_dict))

    try:
        redis = Redis.from_url(settings.REDIS_URL, decode_responses=True)
        await redis.set(SETTINGS_REDIS_KEY, json.dumps(updated_dict))
        await redis.aclose()
    except Exception:
        pass

    return payload


@router.get("/salary-projection", response_model=SalaryProjectionResponse)
async def calculate_salary_projection(
    budget: float = Query(..., ge=0, description="Total project budget in USD/currency units"),
    member_count: int = Query(1, ge=1, description="Number of participating team members"),
    split_model: str | None = Query(None, description="Active split model (standard_70_30 or three_tier_60_15_25)"),
    platform_split_percent: float | None = Query(None, ge=0, le=100),
    overhead_split_percent: float | None = Query(None, ge=0, le=100),
    member_split_percent: float | None = Query(None, ge=0, le=100),
    _current_user: User = Depends(get_current_user),
) -> Any:
    """
    Calculate salary and treasury projections based on project budget and profit split logic.
    Supports both 3-Tier (60% Squad / 15% Overhead / 25% Treasury) and Standard 70/30 distribution.
    """
    active_settings = await _get_active_settings()
    active_model = split_model or active_settings.get("split_model", "three_tier_60_15_25")

    if platform_split_percent is not None and member_split_percent is not None:
        p_split = platform_split_percent
        m_split = member_split_percent
        o_split = overhead_split_percent if overhead_split_percent is not None else max(0.0, 100.0 - p_split - m_split)
    elif active_model == "standard_70_30":
        p_split = 30.0
        o_split = 0.0
        m_split = 70.0
    else:
        # three_tier_60_15_25 default
        p_split = float(active_settings.get("platform_split_percent", 25.0))
        o_split = float(active_settings.get("overhead_split_percent", 15.0))
        m_split = float(active_settings.get("member_split_percent", 60.0))

    budget_subunits = to_subunits(budget, currency="USD")
    splits = split_subunits_by_percentages(
        budget_subunits,
        {"treasury": p_split, "overhead": o_split, "squad": m_split},
        remainder_key="treasury",
    )
    platform_share = float(from_subunits(splits["treasury"], "USD"))
    overhead_share = float(from_subunits(splits["overhead"], "USD"))
    team_share = float(from_subunits(splits["squad"], "USD"))

    if member_count > 0:
        member_shares = distribute_subunits_equally(splits["squad"], member_count)
        per_member = float(from_subunits(member_shares[0], "USD")) if member_shares else 0.0
    else:
        per_member = 0.0

    return SalaryProjectionResponse(
        total_budget=round(budget, 2),
        split_model=active_model,
        platform_split_percent=round(p_split, 2),
        overhead_split_percent=round(o_split, 2),
        member_split_percent=round(m_split, 2),
        platform_treasury_share=platform_share,
        overhead_pool_share=overhead_share,
        team_pool_share=team_share,
        member_count=member_count,
        projected_salary_per_member=per_member,
    )

