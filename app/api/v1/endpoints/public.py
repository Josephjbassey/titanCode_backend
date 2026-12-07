import logging
from typing import Any, List, Optional
from fastapi import APIRouter, Query
from pydantic import BaseModel
import httpx
from app.core.config import settings
from app.api.v1.endpoints.financials import _get_active_settings

logger = logging.getLogger(__name__)
router = APIRouter()


class PublicPricingTier(BaseModel):
    id: str
    label: str
    min_amount: float
    max_amount: float | None = None
    description: str = ""
    is_active: bool = True


class BankItem(BaseModel):
    name: str
    code: str
    slug: Optional[str] = None
    country: Optional[str] = "Nigeria"
    currency: Optional[str] = "NGN"
    active: bool = True


_BANKS_CACHE: dict[str, list[dict[str, Any]]] = {}

_DEFAULT_NG_BANKS: list[dict[str, Any]] = [
    {"name": "Access Bank", "code": "044", "slug": "access-bank", "country": "Nigeria", "currency": "NGN", "active": True},
    {"name": "Guaranty Trust Bank", "code": "058", "slug": "guaranty-trust-bank", "country": "Nigeria", "currency": "NGN", "active": True},
    {"name": "Zenith Bank", "code": "057", "slug": "zenith-bank", "country": "Nigeria", "currency": "NGN", "active": True},
    {"name": "United Bank for Africa", "code": "033", "slug": "united-bank-for-africa", "country": "Nigeria", "currency": "NGN", "active": True},
    {"name": "First Bank of Nigeria", "code": "011", "slug": "first-bank-of-nigeria", "country": "Nigeria", "currency": "NGN", "active": True},
    {"name": "Kuda Bank", "code": "50211", "slug": "kuda-bank", "country": "Nigeria", "currency": "NGN", "active": True},
    {"name": "OPay (PayCom)", "code": "999992", "slug": "opay", "country": "Nigeria", "currency": "NGN", "active": True},
    {"name": "PalmPay", "code": "999991", "slug": "palmpay", "country": "Nigeria", "currency": "NGN", "active": True},
    {"name": "Stanbic IBTC Bank", "code": "221", "slug": "stanbic-ibtc-bank", "country": "Nigeria", "currency": "NGN", "active": True},
    {"name": "Sterling Bank", "code": "232", "slug": "sterling-bank", "country": "Nigeria", "currency": "NGN", "active": True},
    {"name": "Fidelity Bank", "code": "070", "slug": "fidelity-bank", "country": "Nigeria", "currency": "NGN", "active": True},
    {"name": "First City Monument Bank", "code": "214", "slug": "first-city-monument-bank", "country": "Nigeria", "currency": "NGN", "active": True},
    {"name": "Providus Bank", "code": "101", "slug": "providus-bank", "country": "Nigeria", "currency": "NGN", "active": True},
    {"name": "Wema Bank", "code": "035", "slug": "wema-bank", "country": "Nigeria", "currency": "NGN", "active": True},
    {"name": "Union Bank of Nigeria", "code": "032", "slug": "union-bank-of-nigeria", "country": "Nigeria", "currency": "NGN", "active": True},
]

_DEFAULT_GH_BANKS: list[dict[str, Any]] = [
    {"name": "GCB Bank", "code": "040100", "slug": "gcb-bank", "country": "Ghana", "currency": "GHS", "active": True},
    {"name": "Ecobank Ghana", "code": "130100", "slug": "ecobank-ghana", "country": "Ghana", "currency": "GHS", "active": True},
    {"name": "Absa Bank Ghana", "code": "030100", "slug": "absa-bank-ghana", "country": "Ghana", "currency": "GHS", "active": True},
    {"name": "Stanbic Bank Ghana", "code": "190100", "slug": "stanbic-bank-ghana", "country": "Ghana", "currency": "GHS", "active": True},
    {"name": "MTN Mobile Money", "code": "MTN", "slug": "mtn-momo-ghana", "country": "Ghana", "currency": "GHS", "active": True},
    {"name": "Vodafone Cash", "code": "VOD", "slug": "vodafone-cash-ghana", "country": "Ghana", "currency": "GHS", "active": True},
]

_DEFAULT_KE_BANKS: list[dict[str, Any]] = [
    {"name": "KCB Bank Kenya", "code": "01", "slug": "kcb-kenya", "country": "Kenya", "currency": "KES", "active": True},
    {"name": "Equity Bank", "code": "68", "slug": "equity-bank-kenya", "country": "Kenya", "currency": "KES", "active": True},
    {"name": "Co-operative Bank of Kenya", "code": "11", "slug": "cooperative-bank", "country": "Kenya", "currency": "KES", "active": True},
    {"name": "M-PESA", "code": "MPESA", "slug": "mpesa-kenya", "country": "Kenya", "currency": "KES", "active": True},
]


@router.get("/pricing-tiers", response_model=List[PublicPricingTier])
async def get_public_pricing_tiers() -> Any:
    """
    Return active pricing tiers for public display — no auth required.
    Exposes only label, price range, description, and active status.
    """
    settings_data = await _get_active_settings()
    tiers = settings_data.get("pricing_tiers", [])
    return [t for t in tiers if t.get("is_active", True)]


@router.get("/banks", response_model=List[BankItem])
async def list_public_banks(
    country: str = Query("nigeria", description="Country name or code (nigeria, ghana, kenya)"),
    currency: Optional[str] = Query(None, description="Currency code (NGN, GHS, KES)"),
) -> Any:
    """
    Public directory of supported payout settlement banks.
    Queries Paystack with in-memory caching and resilient regional fallbacks.
    """
    c_norm = country.strip().lower()
    cache_key = f"{c_norm}:{currency or ''}"
    if cache_key in _BANKS_CACHE:
        return _BANKS_CACHE[cache_key]

    if c_norm in ["ghana", "ghs"]:
        fallback = _DEFAULT_GH_BANKS
        ps_country = "ghana"
    elif c_norm in ["kenya", "kes"]:
        fallback = _DEFAULT_KE_BANKS
        ps_country = "kenya"
    else:
        fallback = _DEFAULT_NG_BANKS
        ps_country = "nigeria"

    if getattr(settings, "PAYSTACK_SECRET_KEY", None):
        try:
            params: dict[str, Any] = {"country": ps_country, "perPage": 100}
            if currency:
                params["currency"] = currency
            async with httpx.AsyncClient(timeout=4.0) as client:
                resp = await client.get(
                    "https://api.paystack.co/bank",
                    headers={"Authorization": f"Bearer {settings.PAYSTACK_SECRET_KEY}"},
                    params=params,
                )
                if resp.status_code == 200:
                    data = resp.json().get("data", [])
                    if data and isinstance(data, list):
                        banks = [
                            BankItem(
                                name=b.get("name", ""),
                                code=b.get("code", ""),
                                slug=b.get("slug"),
                                country=b.get("country", ps_country.capitalize()),
                                currency=b.get("currency", currency or "NGN"),
                                active=b.get("active", True),
                            )
                            for b in data
                            if b.get("name") and b.get("code")
                        ]
                        if banks:
                            _BANKS_CACHE[cache_key] = [b.model_dump() for b in banks]
                            return banks
        except Exception as exc:
            logger.warning("Could not fetch bank list from Paystack: %s. Using regional fallback.", exc)

    _BANKS_CACHE[cache_key] = fallback
    return fallback
