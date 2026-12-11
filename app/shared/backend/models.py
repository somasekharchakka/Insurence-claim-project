"""
NexClaim MongoDB Collection Definitions, Serialization & Domain Helpers.

Defines collection names, ObjectId parsing/serialization utilities,
consistent document builders for all 8 MongoDB collections, and lightweight
adapter objects for the AI processing pipeline.
"""

from datetime import datetime
from typing import Any, Dict, List, Optional

from bson import ObjectId
from fastapi import HTTPException, status

# ---------------------------------------------------------------------------
# Collection names
# ---------------------------------------------------------------------------

USERS_COLLECTION = "users"
POLICIES_COLLECTION = "policies"
CLAIMS_COLLECTION = "claims"
NOTIFICATIONS_COLLECTION = "notifications"
CONTACT_MESSAGES_COLLECTION = "contact_messages"
AUDIT_LOGS_COLLECTION = "audit_logs"
CAPTCHAS_COLLECTION = "captchas"
REVOKED_TOKENS_COLLECTION = "revoked_tokens"


# ---------------------------------------------------------------------------
# ObjectId helpers
# ---------------------------------------------------------------------------

def parse_object_id(value: str, field_name: str = "id") -> ObjectId:
    """Convert a string ID into a MongoDB ObjectId or raise HTTP 400."""
    if not value or not ObjectId.is_valid(value):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid {field_name}: '{value}'",
        )
    return ObjectId(value)


def _convert_value(val: Any) -> Any:
    """Recursively convert ObjectIds inside dicts/lists to strings."""
    if isinstance(val, ObjectId):
        return str(val)
    if isinstance(val, list):
        return [_convert_value(item) for item in val]
    if isinstance(val, dict):
        return {k: _convert_value(v) for k, v in val.items()}
    return val


def serialize_doc(doc: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """
    Serialize a MongoDB document for JSON API responses.

    Converts `_id` to string `id` and recursively converts nested ObjectIds to strings.
    """
    if doc is None:
        return None
    out: Dict[str, Any] = {}
    for key, value in doc.items():
        if key == "_id":
            out["id"] = str(value)
        else:
            out[key] = _convert_value(value)
    return out


# ---------------------------------------------------------------------------
# Document builders
# ---------------------------------------------------------------------------

def build_user_doc(
    *,
    full_name: str,
    email: str,
    hashed_password: str,
    role: str,
    phone: Optional[str] = None,
    is_active: bool = True,
    is_verified: bool = False,
    first_login: bool = True,
    otp: Optional[Dict[str, Any]] = None,
    reviewer_profile: Optional[Dict[str, Any]] = None,
    policyholder_profile: Optional[Dict[str, Any]] = None,
    block_status: Optional[Dict[str, Any]] = None,
    created_at: Optional[datetime] = None,
    updated_at: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Build a standardized document for the `users` collection."""
    now = datetime.utcnow()
    if role == "policyholder" and policyholder_profile is None:
        policyholder_profile = {"policy_ids": []}
    return {
        "full_name": full_name,
        "email": email.strip().lower(),
        "phone": phone,
        "hashed_password": hashed_password,
        "role": role,
        "is_active": is_active,
        "is_verified": is_verified,
        "first_login": first_login,
        "otp": otp,
        "reviewer_profile": reviewer_profile,
        "policyholder_profile": policyholder_profile,
        "block_status": block_status,
        "created_at": created_at or now,
        "updated_at": updated_at or now,
    }


def build_policy_doc(
    *,
    policy_number: str,
    policy_name: str,
    insurer_name: Optional[str] = None,
    coverage_limit: float = 0.0,
    covered_diseases: Optional[List[str]] = None,
    waiting_period_days: int = 0,
    premium_paid_until: Optional[datetime] = None,
    is_active: bool = True,
    raw_ocr_text: Optional[str] = None,
    extracted_fields: Optional[Dict[str, Any]] = None,
    ocr_quality_score: float = 0.0,
    file_url: Optional[str] = None,
    created_by_admin_id: Optional[ObjectId] = None,
    created_at: Optional[datetime] = None,
    updated_at: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Build a standardized document for the `policies` collection."""
    now = datetime.utcnow()
    return {
        "policy_number": policy_number,
        "policy_name": policy_name,
        "insurer_name": insurer_name or "",
        "coverage_limit": float(coverage_limit or 0.0),
        "covered_diseases": list(covered_diseases or []),
        "waiting_period_days": int(waiting_period_days or 0),
        "premium_paid_until": premium_paid_until,
        "is_active": bool(is_active),
        "raw_ocr_text": raw_ocr_text,
        "extracted_fields": dict(extracted_fields or {}),
        "ocr_quality_score": float(ocr_quality_score or 0.0),
        "file_url": file_url,
        "created_by_admin_id": created_by_admin_id,
        "created_at": created_at or now,
        "updated_at": updated_at or now,
    }


def build_claim_doc(
    *,
    policyholder_user_id: ObjectId,
    policy_id: Optional[ObjectId] = None,
    claim_number: Optional[str] = None,
    status_value: str = "SUBMITTED",
    diagnosis: Optional[str] = None,
    hospital_name: Optional[str] = None,
    admission_date: Optional[datetime] = None,
    discharge_date: Optional[datetime] = None,
    claim_amount: float = 0.0,
    extracted_policy_number: Optional[str] = None,
    extracted_patient_name: Optional[str] = None,
    notes: Optional[str] = None,
    documents: Optional[List[Dict[str, Any]]] = None,
    ai_assessment: Optional[Dict[str, Any]] = None,
    reviewer_decision: Optional[Dict[str, Any]] = None,
    escalation: Optional[Dict[str, Any]] = None,
    admin_decision: Optional[Dict[str, Any]] = None,
    created_at: Optional[datetime] = None,
    updated_at: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Build a standardized document for the `claims` collection."""
    now = datetime.utcnow()
    doc: Dict[str, Any] = {
        "policyholder_user_id": policyholder_user_id,
        "policy_id": policy_id,
        "status": status_value,
        "diagnosis": diagnosis,
        "hospital_name": hospital_name,
        "admission_date": admission_date,
        "discharge_date": discharge_date,
        "claim_amount": float(claim_amount or 0.0),
        "extracted_policy_number": extracted_policy_number,
        "extracted_patient_name": extracted_patient_name,
        "notes": notes,
        "documents": list(documents or []),
        "ai_assessment": ai_assessment or {},
        "reviewer_decision": reviewer_decision,
        "escalation": escalation,
        "admin_decision": admin_decision,
        "created_at": created_at or now,
        "updated_at": updated_at or now,
    }
    if claim_number is not None:
        doc["claim_number"] = claim_number
    return doc


def build_notification_doc(
    *,
    user_id: ObjectId,
    title: str,
    message: str,
    notification_type: str = "INFO",
    is_read: bool = False,
    created_at: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Build a standardized document for the `notifications` collection."""
    return {
        "user_id": user_id,
        "title": title,
        "message": message,
        "is_read": is_read,
        "notification_type": notification_type,
        "created_at": created_at or datetime.utcnow(),
    }


def build_contact_message_doc(
    *,
    full_name: str,
    email: str,
    subject: str,
    message: str,
    priority: str = "Medium",
    category: str = "General Enquiry",
    status_value: str = "NEW",
    admin_notes: Optional[str] = None,
    is_read: bool = False,
    created_at: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Build a standardized document for the `contact_messages` collection."""
    return {
        "full_name": full_name,
        "email": email,
        "subject": subject,
        "message": message,
        "status": status_value,
        "priority": priority,
        "category": category,
        "admin_notes": admin_notes,
        "is_read": is_read,
        "created_at": created_at or datetime.utcnow(),
    }


def build_audit_log_doc(
    *,
    user_id: Optional[ObjectId],
    action: str,
    resource: str,
    details: Optional[Dict[str, Any]] = None,
    ip_address: Optional[str] = None,
    created_at: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Build a standardized document for the `audit_logs` collection."""
    return {
        "user_id": user_id,
        "action": action,
        "resource": resource,
        "details": dict(details or {}),
        "ip_address": ip_address,
        "created_at": created_at or datetime.utcnow(),
    }


# ---------------------------------------------------------------------------
# AI Pipeline Context Adapters
# ---------------------------------------------------------------------------

class PolicyContext:
    """Adapter exposing attributes expected by the AI validation engine."""

    def __init__(self, policy_doc: Dict[str, Any]):
        self.id = str(policy_doc.get("_id", ""))
        self.policy_number = policy_doc.get("policy_number", "")
        self.policy_name = policy_doc.get("policy_name", "")
        self.insurer_name = policy_doc.get("insurer_name", "")
        self.coverage_limit = float(policy_doc.get("coverage_limit") or 0.0)
        self.covered_diseases = list(policy_doc.get("covered_diseases") or [])
        self.waiting_period_days = int(policy_doc.get("waiting_period_days") or 0)
        self.premium_paid_until = policy_doc.get("premium_paid_until")
        self.is_active = bool(policy_doc.get("is_active", True))
        self.created_at = policy_doc.get("created_at")

    @property
    def covered_diseases_list(self) -> List[str]:
        return self.covered_diseases


class _UserRef:
    def __init__(self, full_name: str):
        self.full_name = full_name


class _PolicyholderRef:
    def __init__(self, full_name: str):
        self.user = _UserRef(full_name)


class ClaimContext:
    """Adapter exposing attributes expected by the AI validation & brief engines."""

    def __init__(self, claim_doc: Dict[str, Any], holder_full_name: str = ""):
        self.id = str(claim_doc.get("_id", ""))
        self.status = claim_doc.get("status", "SUBMITTED")
        self.policyholder = _PolicyholderRef(holder_full_name)
