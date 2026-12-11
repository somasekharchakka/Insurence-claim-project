"""
NexClaim Admin Router (MongoDB Atlas).

Handles policy repository management (OCR ingestion and manual CRUD),
reviewer and policyholder management, user blocking/unblocking, escalated claim
review, claim overrides, contact message management, and analytics.
"""

import csv
import io
import json
import logging
import os
import re
import secrets
import string
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional

from bson import ObjectId
from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile, status
from fastapi.responses import FileResponse, RedirectResponse, StreamingResponse
from pymongo import ASCENDING, DESCENDING
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import DuplicateKeyError

from app.ai.extraction.extraction import extractor_engine
from app.ai.ocr.ocr import ocr_processor
from app.shared.backend.audit_service import log_audit
from app.shared.backend.config import settings
from app.shared.backend.database import get_db
from app.shared.backend.email_service import email_service
from app.shared.backend.models import (
    CLAIMS_COLLECTION,
    CONTACT_MESSAGES_COLLECTION,
    POLICIES_COLLECTION,
    USERS_COLLECTION,
    build_policy_doc,
    build_user_doc,
    parse_object_id,
)
from app.shared.backend.notification_service import notification_service
from app.shared.backend.schemas import (
    AdminDecisionRequest,
    BlockUserRequest,
    ContactMessageResponse,
    ContactMessageUpdateRequest,
    CreatePolicyholderRequest,
    CreateReviewerRequest,
    MessageResponse,
    PolicyCreateRequest,
    PolicyUpdateRequest,
    ResetPasswordRequest,
    UpdatePolicyholderRequest,
)
from app.shared.backend.security import (
    hash_password,
    require_role,
    validate_password_strength,
)
from app.shared.backend.upload_service import upload_service

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/admin", tags=["Admin"])

ALLOWED_MIME_TYPES = {
    "application/pdf",
    "image/jpeg",
    "image/jpg",
    "image/png",
    "image/tiff",
}


async def _get_admin_user(db: AsyncDatabase, payload: dict) -> Dict[str, Any]:
    """Retrieve the authenticated admin user document."""
    user_oid = parse_object_id(payload["sub"], "user_id")
    admin = await db[USERS_COLLECTION].find_one({"_id": user_oid, "role": "admin"})
    if not admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin profile not found",
        )
    return admin


def _generate_temp_password(length: int = 12) -> str:
    """Generate a complex temporary password meeting strength rules."""
    alphabet = string.ascii_letters + string.digits + "@$!%*?&_-#"
    while True:
        pwd = "".join(secrets.choice(alphabet) for _ in range(length))
        if validate_password_strength(pwd):
            return pwd


# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------

@router.get("/dashboard", summary="Admin analytics dashboard")
async def get_dashboard(
    payload: dict = Depends(require_role("admin")),
    db: AsyncDatabase = Depends(get_db),
):
    """Return system-wide analytics for admin dashboard."""
    await _get_admin_user(db, payload)

    total_claims = await db[CLAIMS_COLLECTION].count_documents({})
    total_users = await db[USERS_COLLECTION].count_documents({})
    total_reviewers = await db[USERS_COLLECTION].count_documents({"role": "reviewer"})
    total_policies = await db[POLICIES_COLLECTION].count_documents({})

    approved = await db[CLAIMS_COLLECTION].count_documents(
        {"status": {"$in": ["APPROVED", "FINAL_APPROVED"]}}
    )
    rejected = await db[CLAIMS_COLLECTION].count_documents(
        {"status": {"$in": ["REJECTED", "FINAL_REJECTED"]}}
    )
    escalated = await db[CLAIMS_COLLECTION].count_documents(
        {"status": {"$in": ["ESCALATED", "ADMIN_REVIEW"]}}
    )
    pending = await db[CLAIMS_COLLECTION].count_documents(
        {"status": {"$in": ["SUBMITTED", "UNDER_REVIEW", "AI_PROCESSING"]}}
    )

    approval_rate = round((approved / total_claims * 100), 1) if total_claims > 0 else 0.0
    escalation_rate = round((escalated / total_claims * 100), 1) if total_claims > 0 else 0.0

    recent_claims = (
        await db[CLAIMS_COLLECTION]
        .find({})
        .sort("created_at", DESCENDING)
        .limit(5)
        .to_list(length=5)
    )

    return {
        "total_claims": total_claims,
        "total_users": total_users,
        "total_reviewers": total_reviewers,
        "total_policies": total_policies,
        "approved_claims": approved,
        "rejected_claims": rejected,
        "escalated_claims": escalated,
        "pending_claims": pending,
        "approval_rate": approval_rate,
        "escalation_rate": escalation_rate,
        "recent_activities": [
            {
                "claim_id": str(c["_id"]),
                "status": c.get("status"),
                "created_at": c["created_at"].isoformat() if c.get("created_at") else None,
            }
            for c in recent_claims
        ],
    }


# ---------------------------------------------------------------------------
# Policy Repository
# ---------------------------------------------------------------------------

@router.post(
    "/policies/upload",
    status_code=status.HTTP_201_CREATED,
    summary="Upload and OCR a policy document",
)
async def upload_policy_document(
    request: Request,
    file: UploadFile = File(...),
    payload: dict = Depends(require_role("admin")),
    db: AsyncDatabase = Depends(get_db),
):
    """Upload a policy document, extract fields via OCR, and store in MongoDB."""
    admin = await _get_admin_user(db, payload)

    if file.content_type not in ALLOWED_MIME_TYPES:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail=f"Unsupported file type: {file.content_type}",
        )

    file_size = getattr(file, "size", None)
    if file_size is None:
        file.file.seek(0, os.SEEK_END)
        file_size = file.file.tell()
        file.file.seek(0)

    if file_size > settings.max_file_size_bytes:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"File exceeds max size of {settings.MAX_FILE_SIZE_MB}MB",
        )

    secure_url, _ = await upload_service.upload_file(file, folder="nexclaim/policies")
    if not secure_url:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to upload document",
        )

    raw_text, ocr_quality = ocr_processor.extract_text_from_file(secure_url)
    extracted = extractor_engine.extract(raw_text)

    policy_num_val = (extracted.get("policy_number") or {}).get("value")
    if not policy_num_val:
        policy_num_val = f"AUTO_{uuid.uuid4().hex[:8].upper()}"

    policy_name_val = (extracted.get("policy_name") or {}).get("value", policy_num_val)
    cov_limit_val = (extracted.get("coverage_limit") or {}).get("value", 0.0)
    wait_period_raw = (extracted.get("waiting_period_days") or {}).get("value", 0)

    try:
        cov_limit_val = float(cov_limit_val)
    except (ValueError, TypeError):
        cov_limit_val = 0.0

    wait_period_val = 0
    if isinstance(wait_period_raw, str):
        wait_lower = wait_period_raw.lower()
        m = re.search(r"(\d+)", wait_lower)
        if m:
            val = int(m.group(1))
            if "month" in wait_lower:
                val *= 30
            elif "year" in wait_lower:
                val *= 365
            wait_period_val = val
    elif isinstance(wait_period_raw, int):
        wait_period_val = wait_period_raw

    existing = await db[POLICIES_COLLECTION].find_one({"policy_number": policy_num_val})
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Policy with number '{policy_num_val}' already exists",
        )

    policy_doc = build_policy_doc(
        policy_number=policy_num_val,
        policy_name=policy_name_val,
        coverage_limit=cov_limit_val,
        waiting_period_days=wait_period_val,
        raw_ocr_text=raw_text,
        extracted_fields=extracted,
        ocr_quality_score=ocr_quality,
        file_url=secure_url,
        created_by_admin_id=admin["_id"],
    )
    res = await db[POLICIES_COLLECTION].insert_one(policy_doc)

    await log_audit(
        db,
        user_id=admin["_id"],
        action="POLICY_UPLOADED",
        resource="policies",
        details={"policy_id": str(res.inserted_id), "policy_number": policy_num_val},
        request=request,
    )

    return {
        "message": "Policy document uploaded and processed successfully",
        "policy_id": str(res.inserted_id),
        "policy_number": policy_num_val,
        "ocr_quality_score": round(ocr_quality * 100, 1),
        "extracted_fields": extracted,
        "coverage_limit": cov_limit_val,
        "waiting_period_days": wait_period_val,
    }


@router.post("/policies/manual", status_code=status.HTTP_201_CREATED, summary="Create policy manually")
async def create_policy_manual(
    policy_data: PolicyCreateRequest,
    request: Request,
    payload: dict = Depends(require_role("admin")),
    db: AsyncDatabase = Depends(get_db),
):
    """Create a policy record manually without document upload."""
    admin = await _get_admin_user(db, payload)
    existing = await db[POLICIES_COLLECTION].find_one(
        {"policy_number": policy_data.policy_number}
    )
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Policy '{policy_data.policy_number}' already exists",
        )

    policy_doc = build_policy_doc(
        policy_number=policy_data.policy_number,
        policy_name=policy_data.policy_name,
        insurer_name=policy_data.insurer_name,
        coverage_limit=policy_data.coverage_limit,
        covered_diseases=policy_data.covered_diseases,
        waiting_period_days=policy_data.waiting_period_days,
        premium_paid_until=policy_data.premium_paid_until,
        is_active=policy_data.is_active,
        created_by_admin_id=admin["_id"],
    )
    try:
        res = await db[POLICIES_COLLECTION].insert_one(policy_doc)
    except DuplicateKeyError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Policy '{policy_data.policy_number}' already exists",
        ) from exc

    await log_audit(
        db,
        user_id=admin["_id"],
        action="POLICY_CREATED",
        resource="policies",
        details={"policy_id": str(res.inserted_id), "policy_number": policy_data.policy_number},
        request=request,
    )
    return {"message": "Policy created", "policy_id": str(res.inserted_id)}


@router.get("/policies", summary="List all policies")
async def list_policies(
    page: int = 1,
    page_size: int = 10,
    payload: dict = Depends(require_role("admin")),
    db: AsyncDatabase = Depends(get_db),
):
    """Return paginated list of all policies."""
    await _get_admin_user(db, payload)
    total = await db[POLICIES_COLLECTION].count_documents({})
    policies = (
        await db[POLICIES_COLLECTION]
        .find({})
        .sort("created_at", DESCENDING)
        .skip((page - 1) * page_size)
        .limit(page_size)
        .to_list(length=page_size)
    )
    return {
        "items": [
            {
                "id": str(p["_id"]),
                "policy_number": p["policy_number"],
                "policy_name": p["policy_name"],
                "insurer_name": p.get("insurer_name"),
                "coverage_limit": p.get("coverage_limit", 0.0),
                "covered_diseases": p.get("covered_diseases", []),
                "waiting_period_days": p.get("waiting_period_days", 0),
                "premium_paid_until": (
                    p["premium_paid_until"].isoformat()
                    if p.get("premium_paid_until")
                    else None
                ),
                "is_active": bool(p.get("is_active", True)),
                "ocr_quality_score": p.get("ocr_quality_score", 0.0),
                "created_at": p["created_at"].isoformat() if p.get("created_at") else None,
            }
            for p in policies
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


@router.get("/policies/{policy_id}/document", summary="Get policy PDF document")
async def get_policy_document(
    policy_id: str,
    payload: dict = Depends(require_role("admin")),
    db: AsyncDatabase = Depends(get_db),
):
    """Return the raw PDF/image document for a policy."""
    await _get_admin_user(db, payload)
    policy_oid = parse_object_id(policy_id, "policy_id")
    policy = await db[POLICIES_COLLECTION].find_one({"_id": policy_oid})
    if not policy or not policy.get("file_url"):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Policy document not found",
        )

    file_url = policy["file_url"]
    if file_url.startswith("http://") or file_url.startswith("https://"):
        return RedirectResponse(url=file_url)

    if not os.path.exists(file_url):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Policy document missing on disk",
        )
    return FileResponse(path=file_url, filename=os.path.basename(file_url))


@router.get("/policies/{policy_id}", summary="Get policy details")
async def get_policy(
    policy_id: str,
    payload: dict = Depends(require_role("admin")),
    db: AsyncDatabase = Depends(get_db),
):
    """Return full policy details including extracted OCR fields."""
    await _get_admin_user(db, payload)
    policy_oid = parse_object_id(policy_id, "policy_id")
    policy = await db[POLICIES_COLLECTION].find_one({"_id": policy_oid})
    if not policy:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Policy not found")
    return {
        "id": str(policy["_id"]),
        "policy_number": policy["policy_number"],
        "policy_name": policy["policy_name"],
        "insurer_name": policy.get("insurer_name"),
        "coverage_limit": policy.get("coverage_limit", 0.0),
        "covered_diseases": policy.get("covered_diseases", []),
        "waiting_period_days": policy.get("waiting_period_days", 0),
        "premium_paid_until": (
            policy["premium_paid_until"].isoformat()
            if policy.get("premium_paid_until")
            else None
        ),
        "is_active": bool(policy.get("is_active", True)),
        "ocr_quality_score": policy.get("ocr_quality_score", 0.0),
        "raw_ocr_text": policy.get("raw_ocr_text"),
        "extracted_fields": policy.get("extracted_fields", {}),
        "file_path": policy.get("file_url"),
        "created_at": policy["created_at"].isoformat() if policy.get("created_at") else None,
    }


@router.put("/policies/{policy_id}", response_model=MessageResponse, summary="Update policy")
async def update_policy(
    policy_id: str,
    update_data: PolicyUpdateRequest,
    payload: dict = Depends(require_role("admin")),
    db: AsyncDatabase = Depends(get_db),
):
    """Update a policy record."""
    await _get_admin_user(db, payload)
    policy_oid = parse_object_id(policy_id, "policy_id")

    updates: Dict[str, Any] = {"updated_at": datetime.utcnow()}
    if update_data.policy_name is not None:
        updates["policy_name"] = update_data.policy_name
    if update_data.insurer_name is not None:
        updates["insurer_name"] = update_data.insurer_name
    if update_data.coverage_limit is not None:
        updates["coverage_limit"] = update_data.coverage_limit
    if update_data.covered_diseases is not None:
        updates["covered_diseases"] = update_data.covered_diseases
    if update_data.waiting_period_days is not None:
        updates["waiting_period_days"] = update_data.waiting_period_days
    if update_data.premium_paid_until is not None:
        updates["premium_paid_until"] = update_data.premium_paid_until
    if update_data.is_active is not None:
        updates["is_active"] = update_data.is_active

    result = await db[POLICIES_COLLECTION].update_one(
        {"_id": policy_oid}, {"$set": updates}
    )
    if result.matched_count == 0:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Policy not found")
    return MessageResponse(message="Policy updated successfully")


@router.delete("/policies/{policy_id}", response_model=MessageResponse, summary="Delete policy")
async def delete_policy(
    policy_id: str,
    request: Request,
    payload: dict = Depends(require_role("admin")),
    db: AsyncDatabase = Depends(get_db),
):
    """Permanently delete a policy record and unlink it from users."""
    admin = await _get_admin_user(db, payload)
    policy_oid = parse_object_id(policy_id, "policy_id")
    result = await db[POLICIES_COLLECTION].delete_one({"_id": policy_oid})
    if result.deleted_count == 0:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Policy not found")

    await db[USERS_COLLECTION].update_many(
        {"policyholder_profile.policy_ids": policy_oid},
        {"$pull": {"policyholder_profile.policy_ids": policy_oid}},
    )
    await log_audit(
        db,
        user_id=admin["_id"],
        action="POLICY_DELETED",
        resource="policies",
        details={"policy_id": str(policy_oid)},
        request=request,
    )
    return MessageResponse(message="Policy deleted successfully")


@router.patch("/policies/{policy_id}/activate", response_model=MessageResponse)
async def activate_policy(
    policy_id: str,
    payload: dict = Depends(require_role("admin")),
    db: AsyncDatabase = Depends(get_db),
):
    """Activate a policy."""
    await _get_admin_user(db, payload)
    policy_oid = parse_object_id(policy_id, "policy_id")
    result = await db[POLICIES_COLLECTION].update_one(
        {"_id": policy_oid},
        {"$set": {"is_active": True, "updated_at": datetime.utcnow()}},
    )
    if result.matched_count == 0:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Policy not found")
    return MessageResponse(message="Policy activated")


@router.patch("/policies/{policy_id}/deactivate", response_model=MessageResponse)
async def deactivate_policy(
    policy_id: str,
    payload: dict = Depends(require_role("admin")),
    db: AsyncDatabase = Depends(get_db),
):
    """Deactivate a policy."""
    await _get_admin_user(db, payload)
    policy_oid = parse_object_id(policy_id, "policy_id")
    result = await db[POLICIES_COLLECTION].update_one(
        {"_id": policy_oid},
        {"$set": {"is_active": False, "updated_at": datetime.utcnow()}},
    )
    if result.matched_count == 0:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Policy not found")
    return MessageResponse(message="Policy deactivated")


# ---------------------------------------------------------------------------
# Reviewer & Policyholder Account Management
# ---------------------------------------------------------------------------

@router.post("/reviewers", status_code=status.HTTP_201_CREATED, summary="Create reviewer account")
async def create_reviewer(
    reviewer_data: CreateReviewerRequest,
    request: Request,
    payload: dict = Depends(require_role("admin")),
    db: AsyncDatabase = Depends(get_db),
):
    """Create a new reviewer account and send welcome email."""
    admin = await _get_admin_user(db, payload)
    password = reviewer_data.password or _generate_temp_password()

    if not validate_password_strength(password):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Password must be at least 8 chars with uppercase, lowercase, digit, and special char",
        )

    normalized_email = reviewer_data.email.strip().lower()
    if await db[USERS_COLLECTION].find_one({"email": normalized_email}):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Email already registered",
        )

    user_doc = build_user_doc(
        full_name=reviewer_data.full_name,
        email=normalized_email,
        phone=reviewer_data.phone,
        hashed_password=hash_password(password),
        role="reviewer",
        is_active=True,
        is_verified=True,
        first_login=True,
        reviewer_profile={
            "employee_id": reviewer_data.employee_id,
            "department": reviewer_data.department,
            "is_active": True,
        },
    )
    try:
        res = await db[USERS_COLLECTION].insert_one(user_doc)
    except DuplicateKeyError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Email already registered",
        ) from exc

    login_url = str(request.base_url) if request else "http://localhost:8000/"
    email_service.send_welcome_email(
        to_email=normalized_email,
        full_name=reviewer_data.full_name,
        temp_password=password,
        login_url=login_url,
    )

    await log_audit(
        db,
        user_id=admin["_id"],
        action="REVIEWER_CREATED",
        resource="users",
        details={"reviewer_user_id": str(res.inserted_id)},
        request=request,
    )
    return {"message": "Reviewer account created successfully", "reviewer_id": str(res.inserted_id)}


@router.put("/policyholders/{user_id}", response_model=MessageResponse, summary="Update policyholder details")
async def update_policyholder(
    user_id: str,
    update_data: UpdatePolicyholderRequest,
    payload: dict = Depends(require_role("admin")),
    db: AsyncDatabase = Depends(get_db),
):
    """Update policyholder details and linked policies."""
    await _get_admin_user(db, payload)
    user_oid = parse_object_id(user_id, "user_id")
    user = await db[USERS_COLLECTION].find_one({"_id": user_oid})
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    if user.get("role") != "policyholder":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="User is not a policyholder")

    updates: Dict[str, Any] = {"updated_at": datetime.utcnow()}
    if update_data.full_name is not None:
        updates["full_name"] = update_data.full_name
    if update_data.phone is not None:
        updates["phone"] = update_data.phone
    if update_data.policy_number is not None:
        policy = await db[POLICIES_COLLECTION].find_one(
            {"policy_number": update_data.policy_number}
        )
        if not policy:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Policy number '{update_data.policy_number}' not found.",
            )
        updates["policyholder_profile.policy_ids"] = [policy["_id"]]

    await db[USERS_COLLECTION].update_one({"_id": user_oid}, {"$set": updates})
    return MessageResponse(message="Policyholder updated successfully")


@router.post("/policyholders", status_code=status.HTTP_201_CREATED, summary="Create policyholder account")
async def create_policyholder(
    ph_data: CreatePolicyholderRequest,
    request: Request,
    payload: dict = Depends(require_role("admin")),
    db: AsyncDatabase = Depends(get_db),
):
    """Create a new policyholder account and send welcome email."""
    admin = await _get_admin_user(db, payload)
    password = ph_data.password or _generate_temp_password()

    if not validate_password_strength(password):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Password must be at least 8 chars with uppercase, lowercase, digit, and special char",
        )

    normalized_email = ph_data.email.strip().lower()
    if await db[USERS_COLLECTION].find_one({"email": normalized_email}):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Email already registered",
        )

    policy_ids: List[ObjectId] = []
    if ph_data.policy_number:
        policy = await db[POLICIES_COLLECTION].find_one(
            {"policy_number": ph_data.policy_number}
        )
        if not policy:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Policy number '{ph_data.policy_number}' not found. Policyholder not created.",
            )
        policy_ids.append(policy["_id"])

    user_doc = build_user_doc(
        full_name=ph_data.full_name,
        email=normalized_email,
        phone=ph_data.phone,
        hashed_password=hash_password(password),
        role="policyholder",
        is_active=True,
        is_verified=True,
        first_login=True,
        policyholder_profile={"policy_ids": policy_ids},
    )
    try:
        res = await db[USERS_COLLECTION].insert_one(user_doc)
    except DuplicateKeyError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Email already registered",
        ) from exc

    login_url = str(request.base_url) if request else "http://localhost:8000/"
    email_service.send_welcome_email(
        to_email=normalized_email,
        full_name=ph_data.full_name,
        temp_password=password,
        login_url=login_url,
    )

    await log_audit(
        db,
        user_id=admin["_id"],
        action="POLICYHOLDER_CREATED",
        resource="users",
        details={"policyholder_user_id": str(res.inserted_id)},
        request=request,
    )
    return {
        "message": "Policyholder account created successfully",
        "policyholder_id": str(res.inserted_id),
    }


@router.get("/reviewers", summary="List all reviewers")
async def list_reviewers(
    payload: dict = Depends(require_role("admin")),
    db: AsyncDatabase = Depends(get_db),
):
    """Return all reviewer accounts."""
    await _get_admin_user(db, payload)
    reviewers = await db[USERS_COLLECTION].find({"role": "reviewer"}).to_list(length=500)
    return [
        {
            "id": str(r["_id"]),
            "full_name": r.get("full_name"),
            "email": r.get("email"),
            "employee_id": (r.get("reviewer_profile") or {}).get("employee_id"),
            "department": (r.get("reviewer_profile") or {}).get("department"),
            "is_active": bool(
                r.get("is_active", True)
                and (r.get("reviewer_profile") or {}).get("is_active", True)
            ),
            "created_at": r["created_at"].isoformat() if r.get("created_at") else None,
        }
        for r in reviewers
    ]


@router.patch("/reviewers/{reviewer_id}/disable", response_model=MessageResponse)
async def disable_reviewer(
    reviewer_id: str,
    payload: dict = Depends(require_role("admin")),
    db: AsyncDatabase = Depends(get_db),
):
    """Disable a reviewer account."""
    await _get_admin_user(db, payload)
    rev_oid = parse_object_id(reviewer_id, "reviewer_id")
    result = await db[USERS_COLLECTION].update_one(
        {"_id": rev_oid, "role": "reviewer"},
        {
            "$set": {
                "is_active": False,
                "reviewer_profile.is_active": False,
                "updated_at": datetime.utcnow(),
            }
        },
    )
    if result.matched_count == 0:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Reviewer not found")
    return MessageResponse(message="Reviewer disabled")


@router.patch("/reviewers/{reviewer_id}/enable", response_model=MessageResponse)
async def enable_reviewer(
    reviewer_id: str,
    payload: dict = Depends(require_role("admin")),
    db: AsyncDatabase = Depends(get_db),
):
    """Enable a reviewer account."""
    await _get_admin_user(db, payload)
    rev_oid = parse_object_id(reviewer_id, "reviewer_id")
    result = await db[USERS_COLLECTION].update_one(
        {"_id": rev_oid, "role": "reviewer"},
        {
            "$set": {
                "is_active": True,
                "reviewer_profile.is_active": True,
                "updated_at": datetime.utcnow(),
            }
        },
    )
    if result.matched_count == 0:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Reviewer not found")
    return MessageResponse(message="Reviewer enabled")


@router.patch("/reviewers/{reviewer_id}/reset-password", response_model=MessageResponse)
async def reset_reviewer_password(
    reviewer_id: str,
    reset_data: ResetPasswordRequest,
    request: Request,
    payload: dict = Depends(require_role("admin")),
    db: AsyncDatabase = Depends(get_db),
):
    """Reset a reviewer's password."""
    admin = await _get_admin_user(db, payload)
    if not validate_password_strength(reset_data.new_password):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Password does not meet strength requirements",
        )
    rev_oid = parse_object_id(reviewer_id, "reviewer_id")
    result = await db[USERS_COLLECTION].update_one(
        {"_id": rev_oid, "role": "reviewer"},
        {
            "$set": {
                "hashed_password": hash_password(reset_data.new_password),
                "updated_at": datetime.utcnow(),
            }
        },
    )
    if result.matched_count == 0:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Reviewer not found")
    await log_audit(
        db,
        user_id=admin["_id"],
        action="REVIEWER_PASSWORD_RESET",
        resource="users",
        details={"reviewer_user_id": str(rev_oid)},
        request=request,
    )
    return MessageResponse(message="Reviewer password reset successfully")


# ---------------------------------------------------------------------------
# User Management (Listing & Blocking)
# ---------------------------------------------------------------------------

@router.get("/users", summary="List all users")
async def list_users(
    page: int = 1,
    page_size: int = 20,
    payload: dict = Depends(require_role("admin")),
    db: AsyncDatabase = Depends(get_db),
):
    """Return paginated list of all users."""
    await _get_admin_user(db, payload)
    total = await db[USERS_COLLECTION].count_documents({})
    users = (
        await db[USERS_COLLECTION]
        .find({})
        .sort("created_at", DESCENDING)
        .skip((page - 1) * page_size)
        .limit(page_size)
        .to_list(length=page_size)
    )

    all_policy_ids: List[ObjectId] = []
    for u in users:
        ph_prof = u.get("policyholder_profile") or {}
        all_policy_ids.extend(ph_prof.get("policy_ids", []))
    policy_map: Dict[ObjectId, str] = {}
    if all_policy_ids:
        policies = await db[POLICIES_COLLECTION].find(
            {"_id": {"$in": list(set(all_policy_ids))}}
        ).to_list(length=len(all_policy_ids))
        policy_map = {p["_id"]: p["policy_number"] for p in policies}

    return {
        "items": [
            {
                "id": str(u["_id"]),
                "full_name": u["full_name"],
                "email": u["email"],
                "phone": u.get("phone"),
                "role": u.get("role"),
                "is_active": bool(u.get("is_active", True)),
                "is_verified": bool(u.get("is_verified", False)),
                "is_blocked": bool((u.get("block_status") or {}).get("is_blocked", False)),
                "created_at": u["created_at"].isoformat() if u.get("created_at") else None,
                "policies": [
                    policy_map[pid]
                    for pid in (u.get("policyholder_profile") or {}).get("policy_ids", [])
                    if pid in policy_map
                ],
            }
            for u in users
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


@router.post("/users/{user_id}/block", response_model=MessageResponse)
async def block_user(
    user_id: str,
    block_data: BlockUserRequest,
    request: Request,
    payload: dict = Depends(require_role("admin")),
    db: AsyncDatabase = Depends(get_db),
):
    """Block a user from logging in or calling protected endpoints."""
    admin = await _get_admin_user(db, payload)
    target_oid = parse_object_id(user_id, "user_id")
    user = await db[USERS_COLLECTION].find_one({"_id": target_oid})
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    if user.get("role") == "admin":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot block an administrator account",
        )

    if (user.get("block_status") or {}).get("is_blocked"):
        return MessageResponse(message="User is already blocked")

    now = datetime.utcnow()
    await db[USERS_COLLECTION].update_one(
        {"_id": target_oid},
        {
            "$set": {
                "block_status": {
                    "is_blocked": True,
                    "reason": block_data.reason,
                    "blocked_by_admin_id": admin["_id"],
                    "blocked_at": now,
                    "unblocked_at": None,
                },
                "updated_at": now,
            }
        },
    )
    await log_audit(
        db,
        user_id=admin["_id"],
        action="USER_BLOCKED",
        resource="users",
        details={"target_user_id": str(target_oid), "reason": block_data.reason},
        request=request,
    )
    return MessageResponse(message="User blocked successfully")


@router.post("/users/{user_id}/unblock", response_model=MessageResponse)
async def unblock_user(
    user_id: str,
    request: Request,
    payload: dict = Depends(require_role("admin")),
    db: AsyncDatabase = Depends(get_db),
):
    """Unblock a previously blocked user."""
    admin = await _get_admin_user(db, payload)
    target_oid = parse_object_id(user_id, "user_id")
    user = await db[USERS_COLLECTION].find_one({"_id": target_oid})
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    if not (user.get("block_status") or {}).get("is_blocked"):
        return MessageResponse(message="User is not blocked")

    now = datetime.utcnow()
    await db[USERS_COLLECTION].update_one(
        {"_id": target_oid},
        {
            "$set": {
                "block_status.is_blocked": False,
                "block_status.unblocked_at": now,
                "updated_at": now,
            }
        },
    )
    await log_audit(
        db,
        user_id=admin["_id"],
        action="USER_UNBLOCKED",
        resource="users",
        details={"target_user_id": str(target_oid)},
        request=request,
    )
    return MessageResponse(message="User unblocked successfully")


# ---------------------------------------------------------------------------
# Escalated Claims & Admin Claim Views
# ---------------------------------------------------------------------------

@router.get("/escalated-claims", summary="List escalated claims")
async def list_escalated_claims(
    payload: dict = Depends(require_role("admin")),
    db: AsyncDatabase = Depends(get_db),
):
    """Return all claims currently in ADMIN_REVIEW or ESCALATED status."""
    await _get_admin_user(db, payload)
    claims = (
        await db[CLAIMS_COLLECTION]
        .find({"status": {"$in": ["ADMIN_REVIEW", "ESCALATED"]}})
        .sort("updated_at", DESCENDING)
        .to_list(length=500)
    )
    return [
        {
            "id": str(c["_id"]),
            "status": c.get("status"),
            "diagnosis": c.get("diagnosis"),
            "hospital_name": c.get("hospital_name"),
            "claim_amount": c.get("claim_amount", 0.0),
            "risk_level": ((c.get("ai_assessment") or {}).get("risk_score") or {}).get("risk_level"),
            "confidence_score": ((c.get("ai_assessment") or {}).get("recommendation") or {}).get("confidence_score"),
            "recommendation": ((c.get("ai_assessment") or {}).get("recommendation") or {}).get("action"),
            "reviewer_comments": (c.get("reviewer_decision") or {}).get("comments"),
            "escalated_at": (
                c["escalation"]["escalated_at"].isoformat()
                if (c.get("escalation") or {}).get("escalated_at")
                else None
            ),
            "created_at": c["created_at"].isoformat() if c.get("created_at") else None,
        }
        for c in claims
    ]


async def _build_admin_claim_detail(
    db: AsyncDatabase,
    claim: Dict[str, Any],
    include_policyholder_name: bool = False,
) -> Dict[str, Any]:
    """Assemble full claim details including AI outputs and reviewer decision."""
    result: Dict[str, Any] = {
        "id": str(claim["_id"]),
        "status": claim.get("status"),
        "diagnosis": claim.get("diagnosis"),
        "hospital_name": claim.get("hospital_name"),
        "admission_date": claim["admission_date"].isoformat() if claim.get("admission_date") else None,
        "discharge_date": claim["discharge_date"].isoformat() if claim.get("discharge_date") else None,
        "claim_amount": claim.get("claim_amount", 0.0),
        "notes": claim.get("notes"),
        "created_at": claim["created_at"].isoformat() if claim.get("created_at") else None,
        "documents": [
            {
                "id": d.get("id"),
                "doc_type": d.get("doc_type"),
                "original_filename": d.get("original_filename"),
            }
            for d in claim.get("documents", [])
        ],
        "validation": None,
        "risk_score": None,
        "recommendation": None,
        "reviewer_decision": None,
        "pre_assessment_brief": None,
    }

    if include_policyholder_name:
        holder = await db[USERS_COLLECTION].find_one({"_id": claim["policyholder_user_id"]})
        result["policyholder_name"] = holder["full_name"] if holder else "Unknown"

    brief = (claim.get("ai_assessment") or {}).get("brief")
    if brief:
        result["brief_data"] = brief
        result["validation"] = brief.get("validation_results", [])
        result["recommendation"] = brief.get("executive_summary", {})
        result["risk_score"] = brief.get("risk_assessment", {})
        result["pre_assessment_brief"] = json.dumps(brief, indent=2)

    rd = claim.get("reviewer_decision")
    if rd:
        rev_user = (
            await db[USERS_COLLECTION].find_one({"_id": rd["reviewer_user_id"]})
            if rd.get("reviewer_user_id")
            else None
        )
        result["reviewer_decision"] = {
            "decision": rd.get("decision"),
            "comments": rd.get("comments"),
            "reviewer_name": rev_user["full_name"] if rev_user else "Unknown Reviewer",
            "decided_at": rd["decided_at"].isoformat() if rd.get("decided_at") else None,
        }
    return result


@router.get("/escalated-claims/{claim_id}", summary="Get escalated claim details")
async def get_escalated_claim(
    claim_id: str,
    payload: dict = Depends(require_role("admin")),
    db: AsyncDatabase = Depends(get_db),
):
    """Return full details for an escalated claim including AI outputs."""
    await _get_admin_user(db, payload)
    claim_oid = parse_object_id(claim_id, "claim_id")
    claim = await db[CLAIMS_COLLECTION].find_one({"_id": claim_oid})
    if not claim:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Claim not found")
    return await _build_admin_claim_detail(db, claim)


@router.post("/escalated-claims/{claim_id}/decision", response_model=MessageResponse)
async def admin_final_decision(
    claim_id: str,
    decision_request: AdminDecisionRequest,
    request: Request,
    payload: dict = Depends(require_role("admin")),
    db: AsyncDatabase = Depends(get_db),
):
    """Record admin's final decision on an escalated claim."""
    admin = await _get_admin_user(db, payload)
    claim_oid = parse_object_id(claim_id, "claim_id")
    claim = await db[CLAIMS_COLLECTION].find_one({"_id": claim_oid})
    if not claim:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Claim not found")
    if claim.get("status") not in ("ADMIN_REVIEW", "ESCALATED"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Claim is in status '{claim.get('status')}', not ADMIN_REVIEW",
        )

    now = datetime.utcnow()
    await db[CLAIMS_COLLECTION].update_one(
        {"_id": claim_oid},
        {
            "$set": {
                "admin_decision": {
                    "admin_user_id": admin["_id"],
                    "decision": decision_request.decision,
                    "comments": decision_request.comments,
                    "decided_at": now,
                },
                "status": decision_request.decision,
                "updated_at": now,
            }
        },
    )

    holder = await db[USERS_COLLECTION].find_one({"_id": claim["policyholder_user_id"]})
    if holder:
        friendly = "APPROVED" if "APPROVED" in decision_request.decision else "REJECTED"
        await notification_service.notify_claim_status(
            db=db,
            user=holder,
            claim_id=claim_oid,
            status=decision_request.decision,
            message=f"Your escalated claim #{claim_oid} has received a final decision: {friendly}",
            reviewer_comments=decision_request.comments,
            notification_type="SUCCESS" if "APPROVED" in decision_request.decision else "ERROR",
        )

    await log_audit(
        db,
        user_id=admin["_id"],
        action="ADMIN_FINAL_DECISION",
        resource="claims",
        details={"claim_id": str(claim_oid), "decision": decision_request.decision},
        request=request,
    )
    return MessageResponse(message=f"Final decision '{decision_request.decision}' recorded")


@router.get("/claims", summary="Admin: list all claims")
async def list_all_claims(
    page: int = 1,
    page_size: int = 20,
    status_filter: Optional[str] = None,
    payload: dict = Depends(require_role("admin")),
    db: AsyncDatabase = Depends(get_db),
):
    """Return paginated list of all claims with optional status filter."""
    await _get_admin_user(db, payload)
    query: Dict[str, Any] = {}
    if status_filter:
        if status_filter == "ESCALATED":
            query["status"] = {"$in": ["ESCALATED", "ADMIN_REVIEW"]}
        else:
            query["status"] = status_filter

    total = await db[CLAIMS_COLLECTION].count_documents(query)
    claims = (
        await db[CLAIMS_COLLECTION]
        .find(query)
        .sort("created_at", ASCENDING)
        .skip((page - 1) * page_size)
        .limit(page_size)
        .to_list(length=page_size)
    )

    user_ids = set()
    for c in claims:
        if c.get("policyholder_user_id"):
            user_ids.add(c["policyholder_user_id"])
        rev_id = (c.get("reviewer_decision") or {}).get("reviewer_user_id")
        if rev_id:
            user_ids.add(rev_id)

    users_map: Dict[ObjectId, Dict[str, Any]] = {}
    if user_ids:
        users = await db[USERS_COLLECTION].find(
            {"_id": {"$in": list(user_ids)}}
        ).to_list(length=len(user_ids))
        users_map = {u["_id"]: u for u in users}

    items = []
    for c in claims:
        holder = users_map.get(c.get("policyholder_user_id"), {})
        rd = c.get("reviewer_decision") or {}
        rev = users_map.get(rd.get("reviewer_user_id"), {})
        risk = ((c.get("ai_assessment") or {}).get("risk_score") or {}).get("risk_level")
        items.append(
            {
                "id": str(c["_id"]),
                "status": c.get("status"),
                "diagnosis": c.get("diagnosis"),
                "hospital_name": c.get("hospital_name"),
                "claim_amount": c.get("claim_amount", 0.0),
                "risk_level": risk,
                "policyholder_name": holder.get("full_name", "Unknown"),
                "reviewer_name": rev.get("full_name", "Pending") if rd else "Pending",
                "reviewer_decision": rd.get("decision", "Pending") if rd else "Pending",
                "created_at": c["created_at"].isoformat() if c.get("created_at") else None,
            }
        )

    return {"items": items, "total": total, "page": page, "page_size": page_size}


@router.get("/claims/{claim_id}", summary="Admin: Get full claim details")
async def admin_get_claim(
    claim_id: str,
    payload: dict = Depends(require_role("admin")),
    db: AsyncDatabase = Depends(get_db),
):
    """Return full details for a claim including AI outputs and decisions."""
    await _get_admin_user(db, payload)
    claim_oid = parse_object_id(claim_id, "claim_id")
    claim = await db[CLAIMS_COLLECTION].find_one({"_id": claim_oid})
    if not claim:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Claim not found")
    return await _build_admin_claim_detail(db, claim, include_policyholder_name=True)


@router.post("/claims/{claim_id}/override", response_model=MessageResponse)
async def admin_override_decision(
    claim_id: str,
    decision_request: AdminDecisionRequest,
    request: Request,
    payload: dict = Depends(require_role("admin")),
    db: AsyncDatabase = Depends(get_db),
):
    """Override a claim's status, ignoring reviewer decision."""
    admin = await _get_admin_user(db, payload)
    claim_oid = parse_object_id(claim_id, "claim_id")
    claim = await db[CLAIMS_COLLECTION].find_one({"_id": claim_oid})
    if not claim:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Claim not found")

    now = datetime.utcnow()
    existing_comments = (claim.get("admin_decision") or {}).get("comments")
    comments = decision_request.comments or existing_comments or "Admin forcefully overridden decision."

    await db[CLAIMS_COLLECTION].update_one(
        {"_id": claim_oid},
        {
            "$set": {
                "admin_decision": {
                    "admin_user_id": admin["_id"],
                    "decision": decision_request.decision,
                    "comments": comments,
                    "decided_at": now,
                },
                "status": decision_request.decision,
                "updated_at": now,
            }
        },
    )

    holder = await db[USERS_COLLECTION].find_one({"_id": claim["policyholder_user_id"]})
    if holder:
        friendly = "APPROVED" if "APPROVED" in decision_request.decision else "REJECTED"
        await notification_service.notify_claim_status(
            db=db,
            user=holder,
            claim_id=claim_oid,
            status=decision_request.decision,
            message=f"Your claim #{claim_oid} has been overridden and received a final decision: {friendly}",
            reviewer_comments=comments,
            notification_type="SUCCESS" if "APPROVED" in decision_request.decision else "ERROR",
        )

    await log_audit(
        db,
        user_id=admin["_id"],
        action="ADMIN_OVERRIDE_DECISION",
        resource="claims",
        details={"claim_id": str(claim_oid), "decision": decision_request.decision},
        request=request,
    )
    return MessageResponse(
        message=f"Claim forcefully overridden to '{decision_request.decision}'"
    )


# ---------------------------------------------------------------------------
# Contact Messages Management
# ---------------------------------------------------------------------------

def _serialize_contact_message(msg: Dict[str, Any]) -> ContactMessageResponse:
    return ContactMessageResponse(
        id=str(msg["_id"]),
        full_name=msg["full_name"],
        email=msg["email"],
        subject=msg["subject"],
        message=msg["message"],
        is_read=bool(msg.get("is_read", False)),
        status=msg.get("status", "NEW"),
        priority=msg.get("priority"),
        category=msg.get("category"),
        admin_notes=msg.get("admin_notes"),
        created_at=msg.get("created_at") or datetime.utcnow(),
    )


@router.get("/contact-messages/stats", summary="Get contact message statistics")
async def get_contact_message_stats(
    db: AsyncDatabase = Depends(get_db),
    payload: dict = Depends(require_role("admin")),
):
    await _get_admin_user(db, payload)
    today = datetime.utcnow().date()
    today_start = datetime(today.year, today.month, today.day)

    col = db[CONTACT_MESSAGES_COLLECTION]
    return {
        "total": await col.count_documents({}),
        "unread": await col.count_documents({"is_read": False}),
        "resolved": await col.count_documents({"status": "Resolved"}),
        "today": await col.count_documents({"created_at": {"$gte": today_start}}),
        "categories": {
            "claim": await col.count_documents({"category": "Claim Support"}),
            "technical": await col.count_documents({"category": "Technical Support"}),
            "policy": await col.count_documents({"category": "Policy Query"}),
            "partnership": await col.count_documents({"category": "Partnership"}),
            "feedback": await col.count_documents({"category": "Feedback"}),
        },
    }


@router.get(
    "/contact-messages",
    response_model=List[ContactMessageResponse],
    summary="List all contact messages",
)
async def get_contact_messages(
    db: AsyncDatabase = Depends(get_db),
    payload: dict = Depends(require_role("admin")),
):
    """Retrieve all contact messages."""
    await _get_admin_user(db, payload)
    msgs = (
        await db[CONTACT_MESSAGES_COLLECTION]
        .find({})
        .sort("created_at", DESCENDING)
        .to_list(length=500)
    )
    return [_serialize_contact_message(m) for m in msgs]


@router.patch(
    "/contact-messages/{message_id}",
    response_model=ContactMessageResponse,
    summary="Update contact message",
)
async def update_contact_message(
    message_id: str,
    request_data: ContactMessageUpdateRequest,
    db: AsyncDatabase = Depends(get_db),
    payload: dict = Depends(require_role("admin")),
):
    await _get_admin_user(db, payload)
    msg_oid = parse_object_id(message_id, "message_id")
    updates: Dict[str, Any] = {}
    if request_data.status is not None:
        updates["status"] = request_data.status
    if request_data.priority is not None:
        updates["priority"] = request_data.priority
    if request_data.category is not None:
        updates["category"] = request_data.category
    if request_data.admin_notes is not None:
        updates["admin_notes"] = request_data.admin_notes
    if request_data.is_read is not None:
        updates["is_read"] = request_data.is_read

    if updates:
        res = await db[CONTACT_MESSAGES_COLLECTION].update_one(
            {"_id": msg_oid}, {"$set": updates}
        )
        if res.matched_count == 0:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Message not found")

    msg = await db[CONTACT_MESSAGES_COLLECTION].find_one({"_id": msg_oid})
    if not msg:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Message not found")
    return _serialize_contact_message(msg)


@router.delete("/contact-messages/{message_id}", summary="Delete contact message")
async def delete_contact_message(
    message_id: str,
    db: AsyncDatabase = Depends(get_db),
    payload: dict = Depends(require_role("admin")),
):
    await _get_admin_user(db, payload)
    msg_oid = parse_object_id(message_id, "message_id")
    res = await db[CONTACT_MESSAGES_COLLECTION].delete_one({"_id": msg_oid})
    if res.deleted_count == 0:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Message not found")
    return {"message": "Contact message deleted successfully."}


@router.get("/contact-messages/export", summary="Export contact messages as CSV")
async def export_contact_messages(
    db: AsyncDatabase = Depends(get_db),
    payload: dict = Depends(require_role("admin")),
):
    await _get_admin_user(db, payload)
    messages = (
        await db[CONTACT_MESSAGES_COLLECTION]
        .find({})
        .sort("created_at", DESCENDING)
        .to_list(length=5000)
    )

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(
        ["ID", "Name", "Email", "Subject", "Message", "Date", "Status", "Priority", "Category", "Admin Notes"]
    )

    for msg in messages:
        writer.writerow(
            [
                str(msg["_id"]),
                msg["full_name"],
                msg["email"],
                msg["subject"],
                msg["message"],
                msg["created_at"].strftime("%Y-%m-%d %H:%M:%S") if msg.get("created_at") else "",
                msg.get("status", "NEW"),
                msg.get("priority") or "Medium",
                msg.get("category") or "General Enquiry",
                msg.get("admin_notes") or "",
            ]
        )

    response = StreamingResponse(iter([output.getvalue()]), media_type="text/csv")
    response.headers["Content-Disposition"] = "attachment; filename=contact_messages.csv"
    return response
