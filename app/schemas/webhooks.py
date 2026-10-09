from pydantic import BaseModel, ConfigDict
from typing import Any, Optional


class PaystackWebhookEnvelope(BaseModel):
    model_config = ConfigDict(extra="ignore")
    event: str
    data: dict[str, Any]


class FlutterwaveWebhookEnvelope(BaseModel):
    model_config = ConfigDict(extra="ignore")
    event: str
    data: dict[str, Any]


class DiditWebhookEnvelope(BaseModel):
    model_config = ConfigDict(extra="ignore")
    # Didit sends a top-level "status" and a "session_id" on every event
    session_id: Optional[str] = None
    status: Optional[str] = None          # "Approved" | "Declined" | "Not Started" | "In Progress"
    vendor_data: Optional[str] = None     # The external_user_id we passed when creating the session
    created_at: Optional[str] = None
    decision: Optional[dict[str, Any]] = None


class StripeWebhookEnvelope(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: Optional[str] = None
    type: str
    data: dict[str, Any]
