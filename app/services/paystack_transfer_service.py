"""
TitanCode Technologies — Paystack Transfer Service
====================================================
Handles staff/member payouts via the Paystack Transfers API.

Paystack Transfer Flow:
  1. Resolve bank account   → GET  /bank/resolve
  2. Create recipient        → POST /transferrecipient
  3. Initiate transfer       → POST /transfer
  4. Webhook confirms status → transfer.success / transfer.failed

Docs: https://paystack.com/docs/api/transfer
      https://paystack.com/docs/transfers/single-transfers/
"""

import logging
import re
from decimal import Decimal
from typing import Optional
import httpx

logger = logging.getLogger(__name__)

PAYSTACK_BASE = "https://api.paystack.co"


class PaystackTransferError(Exception):
    """Raised when Paystack returns an error response."""
    def __init__(self, message: str, status_code: int = 0, raw: dict | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.raw = raw or {}


class PaystackTransferService:
    """
    Stateless async service for Paystack recipient + transfer operations.

    Usage:
        svc = PaystackTransferService(secret_key=settings.PAYSTACK_SECRET_KEY)
        recipient_code = await svc.get_or_create_recipient(
            account_number="0123456789",
            bank_code="058",
            name="John Doe",
            currency="NGN",
        )
        transfer = await svc.initiate_transfer(
            amount_kobo=50000,          # always in subunits (kobo / cents)
            recipient_code=recipient_code,
            reference="withdrawal:42",
            reason="TitanCode payout #42",
        )
    """

    def __init__(self, secret_key: str) -> None:
        self._secret_key = secret_key
        self._headers = {
            "Authorization": f"Bearer {secret_key}",
            "Content-Type": "application/json",
        }

    # ── 1. Bank list & account resolution ──────────────────────────────

    async def list_banks(self, currency: str = "NGN", country: str = "NG") -> list[dict]:
        """Return [{name, code, ...}, ...] from Paystack bank list."""
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(
                f"{PAYSTACK_BASE}/bank",
                headers=self._headers,
                params={"currency": currency, "country": country, "per_page": 200},
            )
        data = resp.json()
        if not data.get("status"):
            logger.warning("Paystack /bank list failed: %s", data.get("message"))
            return []
        return data.get("data", [])

    async def resolve_account(
        self, account_number: str, bank_code: str
    ) -> dict | None:
        """
        Verify that an account number exists at a bank.
        Returns {"account_name": "...", "account_number": "..."} or None.
        """
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(
                f"{PAYSTACK_BASE}/bank/resolve",
                headers=self._headers,
                params={"account_number": account_number, "bank_code": bank_code},
            )
        data = resp.json()
        if not data.get("status"):
            logger.warning(
                "Paystack account resolve failed: %s (account=%s bank=%s)",
                data.get("message"), account_number, bank_code,
            )
            return None
        return data.get("data")

    # ── 2. Transfer recipient ───────────────────────────────────────────

    async def create_recipient(
        self,
        *,
        account_number: str,
        bank_code: str,
        name: str,
        currency: str = "NGN",
        description: str = "",
    ) -> str:
        """
        Create a transfer recipient and return the recipient_code (RCP_xxx).

        Raises PaystackTransferError on API failure.
        """
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                f"{PAYSTACK_BASE}/transferrecipient",
                headers=self._headers,
                json={
                    "type": "nuban",
                    "name": name,
                    "account_number": account_number,
                    "bank_code": bank_code,
                    "currency": currency,
                    "description": description or f"TitanCode staff — {name}",
                },
            )
        data = resp.json()
        if not data.get("status"):
            raise PaystackTransferError(
                message=data.get("message", "Failed to create transfer recipient"),
                status_code=resp.status_code,
                raw=data,
            )
        recipient_code: str = data["data"]["recipient_code"]
        logger.info(
            "Paystack recipient created: %s for %s (%s / %s)",
            recipient_code, name, account_number, bank_code,
        )
        return recipient_code

    async def get_or_create_recipient_from_bank_info(
        self,
        bank_info: str,
        staff_name: str = "TitanCode Staff",
        currency: str = "NGN",
    ) -> str:
        """
        Parse bank_info string and return a valid Paystack recipient_code.

        Accepts several formats:
          - Already a recipient code: "RCP_abc123"
          - JSON: '{"account_number":"0123456789","bank_code":"058","bank_name":"GTBank"}'
          - Pipe-separated: "0123456789|058|GTBank"
          - Plain account number (fallback — requires bank_code separately)

        Raises PaystackTransferError if it cannot derive a recipient code.
        """
        bank_info = (bank_info or "").strip()

        # Already a recipient code
        if bank_info.startswith("RCP_"):
            return bank_info

        # Recipient code embedded in a longer string
        match = re.search(r"RCP_[a-zA-Z0-9]+", bank_info)
        if match:
            return match.group(0)

        # Try JSON format: {"account_number": "...", "bank_code": "...", "name": "..."}
        account_number: Optional[str] = None
        bank_code: Optional[str] = None
        name = staff_name

        if bank_info.startswith("{"):
            try:
                import json
                parsed = json.loads(bank_info)
                account_number = parsed.get("account_number") or parsed.get("account")
                bank_code = parsed.get("bank_code") or parsed.get("code")
                name = parsed.get("name") or parsed.get("account_name") or staff_name
            except (ValueError, KeyError):
                pass

        # Pipe-separated: "account|bank_code|bank_name"
        if not account_number and "|" in bank_info:
            parts = [p.strip() for p in bank_info.split("|")]
            if len(parts) >= 2:
                account_number = parts[0]
                bank_code = parts[1]
                if len(parts) >= 3:
                    name = parts[2] or staff_name

        if not account_number or not bank_code:
            raise PaystackTransferError(
                message=(
                    "Cannot determine account_number and bank_code from bank_info. "
                    "Store bank_info as JSON {account_number, bank_code} or "
                    "as a Paystack recipient_code (RCP_xxx)."
                )
            )

        return await self.create_recipient(
            account_number=account_number,
            bank_code=bank_code,
            name=name,
            currency=currency,
        )

    # ── 3. Initiate transfer ────────────────────────────────────────────

    async def initiate_transfer(
        self,
        *,
        amount_subunits: int,
        recipient_code: str,
        reference: str,
        reason: str = "TitanCode staff payout",
        currency: str = "NGN",
    ) -> dict:
        """
        Initiate a single transfer to a recipient.

        Args:
            amount_subunits: Amount in the smallest currency unit (kobo for NGN, cents for USD).
            recipient_code:  Paystack RCP_xxx code.
            reference:       Your unique reference (idempotency key).
            reason:          Narration shown on bank statement.

        Returns:
            Paystack transfer data dict: {transfer_code, reference, status, ...}

        Raises:
            PaystackTransferError on API failure.
        """
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(
                f"{PAYSTACK_BASE}/transfer",
                headers=self._headers,
                json={
                    "source": "balance",
                    "amount": amount_subunits,
                    "recipient": recipient_code,
                    "reason": reason,
                    "reference": reference,
                    "currency": currency,
                },
            )
        data = resp.json()

        if not data.get("status"):
            raise PaystackTransferError(
                message=data.get("message", "Transfer initiation failed"),
                status_code=resp.status_code,
                raw=data,
            )

        transfer_data = data.get("data", {})
        logger.info(
            "Paystack transfer initiated: code=%s ref=%s status=%s amount_subunits=%d",
            transfer_data.get("transfer_code"),
            reference,
            transfer_data.get("status"),
            amount_subunits,
        )
        return transfer_data

    # ── 4. Verify a transfer (for reconciliation) ───────────────────────

    async def verify_transfer(self, reference: str) -> dict | None:
        """
        Look up a transfer by reference.
        Returns the transfer data dict or None if not found.
        """
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(
                f"{PAYSTACK_BASE}/transfer/verify/{reference}",
                headers=self._headers,
            )
        data = resp.json()
        if not data.get("status"):
            return None
        return data.get("data")
