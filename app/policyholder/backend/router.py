"""
NexClaim Policyholder Router (MongoDB Atlas).

Handles claim submission (with file uploads and AI processing),
claim tracking, profile aggregation, and authenticated document downloads.
"""

import logging
import os
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional

from bson import ObjectId
from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile, status
from fastapi.responses import FileResponse, RedirectResponse
from pymongo import DESCENDING
from pymongo.asynchronous.database import AsyncDatabase

from app.ai.pipeline import ai_pipeline
from app.shared.backend.audit_service import log_audit
from app.shared.backend.config import settings
from app.shared.backend.database import get_db
from app.shared.backend.models import (
    CLAIMS_COLLECTION,
    NOTIFICATIONS_COLLECTION,
    POLICIES_COLLECTION,
    USERS_COLLECTION,
    ClaimContext,
    PolicyContext,
    build_claim_doc,
    parse_object_id,
)
from app.shared.backend.notification_service import notification_service
from app.shared.backend.security import require_role
from app.shared.backend.upload_service import upload_service

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/policyholder", tags=["Policyholder"])

ALLOWED_MIME_TYPES = {
    "application/pdf",
    "image/jpeg",
    "image/jpg",
    "image/png",
    "image/tiff",
}


async def _get_policyholder_user(db: AsyncDatabase, payload: dict) -> Dict[str, Any]:
    """Retrieve the authenticated policyholder user document."""
    user_oid = parse_object_id(payload["sub"], "user_id")
    user = await db[USERS_COLLECTION].find_one({"_id": user_oid, "role": "policyholder"})
    if not user:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Policyholder profile not found",
        )
    return user


def _validate_upload_file(file: UploadFile) -> None:
    """Validate uploaded file MIME type."""
    if file.content_type not in ALLOWED_MIME_TYPES:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail=(
                f"File type '{file.content_type}' is not allowed. "
                "Accepted: PDF, JPEG, PNG, TIFF"
            ),
        )


def _safe_parse_date(date_str: Any) -> Optional[datetime]:
    """Parse common date string formats safely."""
    if not date_str or not isinstance(date_str, str):
        return None
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%B %d, %Y", "%m/%d/%Y"):
        try:
            return datetime.strptime(date_str.strip()[:10], fmt)
        except ValueError:
            pass
    return None


def _get_claim_reason(claim: Dict[str, Any]) -> str:
    """Return a policyholder-safe status reason without exposing internal scores."""
    admin_dec = claim.get("admin_decision") or {}
    if admin_dec.get("comments"):
        return admin_dec["comments"]
    rev_dec = claim.get("reviewer_decision") or {}
    if rev_dec.get("comments"):
        return rev_dec["comments"]

    status_val = claim.get("status")
    if status_val in ("APPROVED", "FINAL_APPROVED"):
        return "Your claim has been successfully approved."
    if status_val in ("REJECTED", "FINAL_REJECTED"):
        rec = (claim.get("ai_assessment") or {}).get("recommendation") or {}
        for reason in rec.get("reasons", []):
            if "missing" in str(reason).lower():
                return reason
        return "Claim rejected. Please contact support."
    return "Your claim is currently under manual review."


async def _run_ai_pipeline(
    db: AsyncDatabase,
    claim_doc: Dict[str, Any],
    holder_user: Dict[str, Any],
) -> Dict[str, Any]:
    """Execute OCR, extraction, validation, risk scoring, and brief generation."""
    claim_oid = claim_doc["_id"]
    await db[CLAIMS_COLLECTION].update_one(
        {"_id": claim_oid},
        {"$set": {"status": "AI_PROCESSING", "updated_at": datetime.utcnow()}},
    )

    documents = claim_doc.get("documents", [])
    file_paths = [doc["file_path"] for doc in documents if doc.get("file_path")]

    extracted_data = ai_pipeline.extract(file_paths)
    extracted_data["submitted_docs"] = [doc["doc_type"] for doc in documents]

    claim_data = extracted_data.get("claim_data", {})
    hospital_data = extracted_data.get("hospital_data", {})
    policy_data = extracted_data.get("policy_data", {})
    financial_data = extracted_data.get("financial_data", {})

    extracted_patient_name = (claim_data.get("patient_name") or {}).get("value")
    diagnosis = (claim_data.get("diagnosis") or {}).get("value") or (
        (financial_data.get("diagnosis") or {}).get("value")
    )
    hospital_name = (hospital_data.get("hospital_name") or {}).get("value")
    admission_date = _safe_parse_date((hospital_data.get("admission_date") or {}).get("value"))
    discharge_date = _safe_parse_date((hospital_data.get("discharge_date") or {}).get("value"))
    extracted_policy_number = (policy_data.get("policy_number") or {}).get("value")

    claim_amount = 0.0
    if "claim_amount" in financial_data:
        try:
            claim_amount = float((financial_data["claim_amount"] or {}).get("value", 0.0))
        except (ValueError, TypeError):
            claim_amount = 0.0

    # Find Policy in MongoDB
    policy_doc = None
    if extracted_policy_number:
        policy_doc = await db[POLICIES_COLLECTION].find_one(
            {"policy_number": extracted_policy_number}
        )
    if not policy_doc:
        ph_policy_ids = (holder_user.get("policyholder_profile") or {}).get("policy_ids", [])
        if ph_policy_ids:
            policy_doc = await db[POLICIES_COLLECTION].find_one(
                {"_id": ph_policy_ids[0]}
            )

    policy_id = policy_doc["_id"] if policy_doc else None
    policy_ctx = PolicyContext(policy_doc) if policy_doc else None
    claim_ctx = ClaimContext(claim_doc, holder_full_name=holder_user.get("full_name", ""))

    dss_brief = ai_pipeline.assess(
        claim_ctx,
        extracted_data,
        policy_ctx,
        required_docs_count=2,
    )

    engine_output = dss_brief.get("engine_output", {})
    val_results = engine_output.get("validation_results", [])
    legacy_val = {r["rule"]: r["status"] for r in val_results}
    risk_data = dss_brief.get("risk_assessment", {})
    rec_data = dss_brief.get("executive_summary", {})
    action_val = rec_data.get("recommendation", "ESCALATE")

    if action_val == "APPROVE_RECOMMENDATION":
        final_status = "APPROVED"
    elif action_val == "REJECT_RECOMMENDATION":
        final_status = "REJECTED"
    else:
        final_status = "UNDER_REVIEW"

    ai_assessment = {
        "brief": dss_brief,
        "extracted_data": {
            "claim_data": claim_data,
            "hospital_data": hospital_data,
            "policy_data": policy_data,
            "financial_data": financial_data,
        },
        "validation": {
            "is_policy_active": legacy_val.get("policy_active") == "PASS",
            "is_premium_paid": legacy_val.get("premium_status") == "PASS",
            "is_disease_covered": legacy_val.get("disease_coverage") == "PASS",
            "is_within_limit": legacy_val.get("coverage_amount") == "PASS",
            "is_waiting_period_met": legacy_val.get("waiting_period") == "PASS",
            "results": val_results,
        },
        "risk_score": {
            "risk_level": risk_data.get("category", "UNKNOWN"),
            "probability": float(risk_data.get("probability", 0.0)),
            "features": risk_data.get("risk_factors", []),
        },
        "recommendation": {
            "action": action_val,
            "confidence_score": float(rec_data.get("confidence_score", 0.0)),
            "reasons": rec_data.get("primary_reasons", []),
        },
    }

    update_fields = {
        "policy_id": policy_id,
        "status": final_status,
        "diagnosis": diagnosis,
        "hospital_name": hospital_name,
        "admission_date": admission_date,
        "discharge_date": discharge_date,
        "claim_amount": claim_amount,
        "extracted_policy_number": extracted_policy_number,
        "extracted_patient_name": extracted_patient_name,
        "ai_assessment": ai_assessment,
        "updated_at": datetime.utcnow(),
    }

    await db[CLAIMS_COLLECTION].update_one({"_id": claim_oid}, {"$set": update_fields})
    claim_doc.update(update_fields)
    logger.info("AI pipeline complete for claim_id=%s: action=%s", claim_oid, action_val)
    return claim_doc


# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------

@router.get("/dashboard", summary="Policyholder dashboard summary")
async def get_dashboard(
    payload: dict = Depends(require_role("policyholder")),
    db: AsyncDatabase = Depends(get_db),
):
    """Return dashboard summary for authenticated policyholder."""
    user = await _get_policyholder_user(db, payload)
    claims = (
        await db[CLAIMS_COLLECTION]
        .find({"policyholder_user_id": user["_id"]})
        .sort("created_at", DESCENDING)
        .to_list(length=500)
    )

    status_counts: Dict[str, int] = {}
    for c in claims:
        st = c.get("status", "SUBMITTED")
        status_counts[st] = status_counts.get(st, 0) + 1

    unread_notifications = await db[NOTIFICATIONS_COLLECTION].count_documents(
        {"user_id": user["_id"], "is_read": False}
    )

    policy_ids = (user.get("policyholder_profile") or {}).get("policy_ids", [])
    policy_numbers: List[str] = []
    if policy_ids:
        policies = await db[POLICIES_COLLECTION].find(
            {"_id": {"$in": policy_ids}}
        ).to_list(length=50)
        policy_numbers = [p["policy_number"] for p in policies]

    recent_claims = [
        {
            "id": str(c["_id"]),
            "status": c.get("status"),
            "diagnosis": c.get("diagnosis"),
            "claim_amount": c.get("claim_amount", 0.0),
            "created_at": c["created_at"].isoformat() if c.get("created_at") else None,
            "reason": _get_claim_reason(c),
        }
        for c in claims[:5]
    ]

    return {
        "total_claims": len(claims),
        "status_breakdown": status_counts,
        "unread_notifications": unread_notifications,
        "policy_number": policy_numbers[0] if policy_numbers else None,
        "policies": policy_numbers,
        "under_review": status_counts.get("UNDER_REVIEW", 0) + status_counts.get("AI_PROCESSING", 0),
        "approved": status_counts.get("APPROVED", 0) + status_counts.get("FINAL_APPROVED", 0),
        "rejected": status_counts.get("REJECTED", 0) + status_counts.get("FINAL_REJECTED", 0),
        "escalated": status_counts.get("ESCALATED", 0) + status_counts.get("ADMIN_REVIEW", 0),
        "recent_claims": recent_claims,
    }


# ---------------------------------------------------------------------------
# Submit Claim
# ---------------------------------------------------------------------------

@router.post("/claims/submit", status_code=status.HTTP_201_CREATED, summary="Submit a new claim")
async def submit_claim(
    request: Request,
    notes: Optional[str] = Form(default=None),
    files: List[UploadFile] = File(...),
    doc_types: str = Form(...),
    payload: dict = Depends(require_role("policyholder")),
    db: AsyncDatabase = Depends(get_db),
):
    """Submit a new insurance claim with uploaded documents and run AI pipeline."""
    import json as _json

    user = await _get_policyholder_user(db, payload)
    doc_type_list = _json.loads(doc_types) if doc_types else ["other"] * len(files)

    if not files:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="At least one document must be uploaded",
        )

    for file in files:
        _validate_upload_file(file)

    embedded_docs: List[Dict[str, Any]] = []
    for i, file in enumerate(files):
        doc_type = doc_type_list[i] if i < len(doc_type_list) else "other"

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

        secure_url, public_id = await upload_service.upload_file(file, folder="nexclaim/claims")
        if not secure_url:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="File upload failed",
            )

        embedded_docs.append(
            {
                "id": str(ObjectId()),
                "doc_type": doc_type,
                "original_filename": file.filename or "document",
                "stored_filename": public_id or f"claim_{uuid.uuid4().hex[:8]}",
                "file_path": secure_url,
                "mime_type": file.content_type,
                "file_size_bytes": file_size,
                "uploaded_at": datetime.utcnow(),
            }
        )

    claim_number = f"CLM-{datetime.utcnow().year}-{uuid.uuid4().hex[:8].upper()}"
    claim_doc = build_claim_doc(
        policyholder_user_id=user["_id"],
        claim_number=claim_number,
        status_value="SUBMITTED",
        notes=notes,
        documents=embedded_docs,
    )
    res = await db[CLAIMS_COLLECTION].insert_one(claim_doc)
    claim_doc["_id"] = res.inserted_id

    await notification_service.notify_claim_status(
        db=db,
        user=user,
        claim_id=res.inserted_id,
        status="SUBMITTED",
        message="Your claim has been submitted successfully and is now being processed by our AI system.",
    )

    try:
        claim_doc = await _run_ai_pipeline(db, claim_doc, user)
        reviewers = await db[USERS_COLLECTION].find(
            {
                "role": "reviewer",
                "is_active": True,
                "reviewer_profile.is_active": {"$ne": False},
            }
        ).to_list(length=100)
        for rev_user in reviewers:
            await notification_service.notify_reviewer(
                db=db,
                reviewer_user=rev_user,
                claim_id=res.inserted_id,
                action=f"A new claim #{res.inserted_id} has been submitted and is ready for your review.",
            )
    except Exception as exc:  # noqa: BLE001
        logger.error("AI pipeline failed for claim_id=%s: %s", res.inserted_id, exc)
        await db[CLAIMS_COLLECTION].update_one(
            {"_id": res.inserted_id},
            {"$set": {"status": "SUBMITTED", "updated_at": datetime.utcnow()}},
        )
        claim_doc["status"] = "SUBMITTED"

    await log_audit(
        db,
        user_id=user["_id"],
        action="CLAIM_SUBMITTED",
        resource="claims",
        details={"claim_id": str(res.inserted_id), "doc_count": len(embedded_docs)},
        request=request,
    )

    return {
        "message": "Claim submitted successfully",
        "claim_id": str(res.inserted_id),
        "status": claim_doc["status"],
    }


# ---------------------------------------------------------------------------
# List & Detail Claims
# ---------------------------------------------------------------------------

@router.get("/claims", summary="List all claims for the policyholder")
async def list_claims(
    page: int = 1,
    page_size: int = 10,
    limit: Optional[int] = None,
    payload: dict = Depends(require_role("policyholder")),
    db: AsyncDatabase = Depends(get_db),
):
    """Return paginated list of claims for the authenticated policyholder."""
    effective_size = limit or page_size
    user = await _get_policyholder_user(db, payload)
    query = {"policyholder_user_id": user["_id"]}
    total = await db[CLAIMS_COLLECTION].count_documents(query)
    claims = (
        await db[CLAIMS_COLLECTION]
        .find(query)
        .sort("created_at", DESCENDING)
        .skip((page - 1) * effective_size)
        .limit(effective_size)
        .to_list(length=effective_size)
    )

    return {
        "items": [
            {
                "id": str(c["_id"]),
                "status": c.get("status"),
                "diagnosis": c.get("diagnosis"),
                "hospital_name": c.get("hospital_name"),
                "claim_amount": c.get("claim_amount", 0.0),
                "created_at": c["created_at"].isoformat() if c.get("created_at") else None,
                "reason": _get_claim_reason(c),
            }
            for c in claims
        ],
        "total": total,
        "page": page,
        "page_size": effective_size,
    }


@router.get("/claims/{claim_id}", summary="Get claim details")
async def get_claim_detail(
    claim_id: str,
    payload: dict = Depends(require_role("policyholder")),
    db: AsyncDatabase = Depends(get_db),
):
    """Return policyholder-safe details for a specific claim."""
    user = await _get_policyholder_user(db, payload)
    claim_oid = parse_object_id(claim_id, "claim_id")
    claim = await db[CLAIMS_COLLECTION].find_one(
        {"_id": claim_oid, "policyholder_user_id": user["_id"]}
    )
    if not claim:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Claim not found")

    result: Dict[str, Any] = {
        "id": str(claim["_id"]),
        "status": claim.get("status"),
        "diagnosis": claim.get("diagnosis"),
        "hospital_name": claim.get("hospital_name"),
        "admission_date": claim["admission_date"].isoformat() if claim.get("admission_date") else None,
        "discharge_date": claim["discharge_date"].isoformat() if claim.get("discharge_date") else None,
        "claim_amount": claim.get("claim_amount", 0.0),
        "extracted_policy_number": claim.get("extracted_policy_number"),
        "extracted_patient_name": claim.get("extracted_patient_name"),
        "notes": claim.get("notes"),
        "created_at": claim["created_at"].isoformat() if claim.get("created_at") else None,
        "documents": [
            {
                "id": d.get("id"),
                "doc_type": d.get("doc_type"),
                "original_filename": d.get("original_filename"),
                "file_size_bytes": d.get("file_size_bytes", 0),
            }
            for d in claim.get("documents", [])
        ],
        "validation": None,
        "risk_score": None,
        "recommendation": None,
        "reviewer_comments": None,
    }

    ai_assessment = claim.get("ai_assessment") or {}
    rec = ai_assessment.get("recommendation")
    if rec:
        raw_reasons = rec.get("reasons", [])
        if claim.get("status") in ("APPROVED", "FINAL_APPROVED"):
            filtered_reasons = ["Your claim has been successfully approved."]
        elif claim.get("status") in ("REJECTED", "FINAL_REJECTED"):
            filtered_reasons = [
                r for r in raw_reasons if "missing these documents" in str(r).lower()
            ] or ["Claim rejected. Please contact support."]
        else:
            filtered_reasons = ["Your claim is currently under manual review."]

        result["recommendation"] = {
            "action": claim.get("status"),
            "confidence_score": 0.0,
            "reasons": filtered_reasons,
            "explanation": "Your claim is being processed according to standard procedures.",
        }

    rev_dec = claim.get("reviewer_decision")
    if rev_dec:
        result["reviewer_comments"] = rev_dec.get("comments")
        result["reviewer_decision"] = rev_dec.get("decision")

    admin_dec = claim.get("admin_decision")
    if admin_dec:
        result["admin_decision"] = admin_dec.get("decision")
        result["admin_comments"] = admin_dec.get("comments")

    brief = ai_assessment.get("brief") or {}
    result["extracted_data"] = brief.get("extracted_data") or ai_assessment.get("extracted_data") or {}
    return result


@router.get("/claims/{claim_id}/timeline", summary="Get claim status timeline")
async def get_claim_timeline(
    claim_id: str,
    payload: dict = Depends(require_role("policyholder")),
    db: AsyncDatabase = Depends(get_db),
):
    """Return the 4-stage status timeline for a claim."""
    user = await _get_policyholder_user(db, payload)
    claim_oid = parse_object_id(claim_id, "claim_id")
    claim = await db[CLAIMS_COLLECTION].find_one(
        {"_id": claim_oid, "policyholder_user_id": user["_id"]}
    )
    if not claim:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Claim not found")

    status_val = claim.get("status", "SUBMITTED")
    created_at = claim.get("created_at")
    timeline = [
        {
            "status": "SUBMITTED",
            "label": "Claim Submitted",
            "completed": True,
            "active": status_val == "SUBMITTED",
            "comment": (
                f"Claim submitted on {created_at.strftime('%Y-%m-%d')}."
                if created_at
                else "Claim submitted."
            ),
        }
    ]

    ai_completed = status_val != "SUBMITTED"
    ai_comment = "Pending AI Evaluation."
    missing_docs_flag = False
    rec = (claim.get("ai_assessment") or {}).get("recommendation")
    if ai_completed:
        if rec:
            reasons = rec.get("reasons", [])
            missing_reason = next(
                (r for r in reasons if "missing these documents" in str(r).lower()),
                None,
            )
            if missing_reason:
                ai_comment = missing_reason
                missing_docs_flag = True
            else:
                ai_comment = "All required documents were successfully verified."
        else:
            ai_comment = "AI Evaluation completed."

    timeline.append(
        {
            "status": "AI_EVALUATED",
            "label": "AI Document Evaluation",
            "completed": ai_completed,
            "active": status_val == "AI_PROCESSING",
            "comment": ai_comment,
        }
    )

    human_completed = status_val in ("APPROVED", "REJECTED", "FINAL_APPROVED", "FINAL_REJECTED")
    human_active = status_val in ("UNDER_REVIEW", "ESCALATED", "ADMIN_REVIEW")
    human_comment = "Pending manual human review."

    admin_dec = claim.get("admin_decision") or {}
    rev_dec = claim.get("reviewer_decision") or {}
    if status_val in ("REJECTED", "FINAL_REJECTED") and missing_docs_flag:
        human_completed = False
        human_active = False
        human_comment = "Skipped due to missing required documents."
    elif human_completed:
        if admin_dec.get("comments"):
            human_comment = f"Admin: {admin_dec['comments']}"
        elif rev_dec.get("comments"):
            human_comment = f"Reviewer: {rev_dec['comments']}"
        else:
            human_comment = "Human review completed."
    elif human_active:
        human_comment = "Claim is currently under manual review by an agent."

    timeline.append(
        {
            "status": "HUMAN_REVIEW",
            "label": "Human Review",
            "completed": human_completed,
            "active": human_active,
            "comment": human_comment,
        }
    )

    final_completed = status_val in ("APPROVED", "REJECTED", "FINAL_APPROVED", "FINAL_REJECTED")
    if status_val in ("APPROVED", "FINAL_APPROVED"):
        final_label = "Accepted"
        final_comment = "Claim was successfully accepted."
    elif status_val in ("REJECTED", "FINAL_REJECTED"):
        final_label = "Rejected"
        final_comment = "Claim was rejected."
    else:
        final_label = "Final Decision"
        final_comment = "Pending final decision."

    timeline.append(
        {
            "status": "FINAL_DECISION",
            "label": final_label,
            "completed": final_completed,
            "active": final_completed,
            "comment": final_comment,
        }
    )

    return {"claim_id": str(claim["_id"]), "current_status": status_val, "timeline": timeline}


# ---------------------------------------------------------------------------
# Profile & Authenticated Document Downloads
# ---------------------------------------------------------------------------

@router.get("/profile", summary="Get policyholder profile")
async def get_profile(
    payload: dict = Depends(require_role("policyholder")),
    db: AsyncDatabase = Depends(get_db),
):
    """Retrieve aggregated policyholder profile for dashboard."""
    user = await _get_policyholder_user(db, payload)
    claims = (
        await db[CLAIMS_COLLECTION]
        .find({"policyholder_user_id": user["_id"]})
        .sort("created_at", DESCENDING)
        .to_list(length=500)
    )

    total_claims = len(claims)
    approved_claims = sum(
        1 for c in claims if c.get("status") in ("APPROVED", "FINAL_APPROVED")
    )
    rejected_claims = sum(
        1 for c in claims if c.get("status") in ("REJECTED", "FINAL_REJECTED")
    )
    pending_claims = total_claims - approved_claims - rejected_claims

    timeline_data = [
        {
            "id": str(c["_id"]),
            "claim_number": c.get("claim_number") or f"CLM-{str(c['_id'])[-6:]}",
            "status": c.get("status"),
            "amount": c.get("claim_amount", 0.0),
            "date": c["created_at"].isoformat() if c.get("created_at") else None,
        }
        for c in claims[:5]
    ]

    policy_ids = (user.get("policyholder_profile") or {}).get("policy_ids", [])
    policies = (
        await db[POLICIES_COLLECTION]
        .find({"_id": {"$in": policy_ids}})
        .to_list(length=50)
        if policy_ids
        else []
    )

    has_active_policy = any(p.get("is_active") for p in policies)
    health_score = 100
    if not has_active_policy:
        health_score -= 50
    health_score -= rejected_claims * 10
    health_score = max(0, min(100, health_score))

    policies_data = []
    total_limit = 0.0
    total_used = 0.0
    documents_data = []

    for p in policies:
        used_coverage = sum(
            float(c.get("claim_amount") or 0.0)
            for c in claims
            if c.get("policy_id") == p["_id"]
            and c.get("status") in ("APPROVED", "FINAL_APPROVED")
        )
        limit_val = float(p.get("coverage_limit") or 0.0)
        total_limit += limit_val
        total_used += used_coverage
        policies_data.append(
            {
                "id": str(p["_id"]),
                "policy_number": p["policy_number"],
                "policy_name": p["policy_name"],
                "insurer_name": p.get("insurer_name"),
                "coverage_limit": limit_val,
                "coverage_used": used_coverage,
                "remaining_coverage": limit_val - used_coverage,
                "is_active": bool(p.get("is_active", True)),
            }
        )
        if p.get("file_url"):
            documents_data.append(
                {
                    "id": str(p["_id"]),
                    "type": "Policy Document",
                    "name": f"{p['policy_name']} Document",
                    "date": p["created_at"].isoformat() if p.get("created_at") else None,
                    "is_policy": True,
                }
            )

    for c in claims:
        for doc in c.get("documents", []):
            documents_data.append(
                {
                    "id": doc.get("id"),
                    "type": doc.get("doc_type"),
                    "name": doc.get("original_filename"),
                    "date": doc["uploaded_at"].isoformat() if doc.get("uploaded_at") else None,
                    "is_policy": False,
                    "claim_id": str(c["_id"]),
                }
            )

    notifs = (
        await db[NOTIFICATIONS_COLLECTION]
        .find({"user_id": user["_id"]})
        .sort("created_at", DESCENDING)
        .limit(5)
        .to_list(length=5)
    )
    notif_data = [
        {
            "title": n["title"],
            "message": n["message"],
            "type": n.get("notification_type", "INFO"),
            "date": n["created_at"].isoformat() if n.get("created_at") else None,
        }
        for n in notifs
    ]

    return {
        "user": {
            "full_name": user["full_name"],
            "email": user["email"],
            "phone": user.get("phone"),
            "is_verified": bool(user.get("is_verified", False)),
            "created_at": user["created_at"].isoformat() if user.get("created_at") else None,
        },
        "stats": {
            "total_claims": total_claims,
            "approved_claims": approved_claims,
            "rejected_claims": rejected_claims,
            "pending_claims": pending_claims,
            "health_score": health_score,
        },
        "coverage": {
            "total_limit": total_limit,
            "total_used": total_used,
            "total_remaining": total_limit - total_used,
        },
        "policies": policies_data,
        "latest_claims": timeline_data,
        "documents": sorted(documents_data, key=lambda x: x["date"] or "", reverse=True)[:10],
        "notifications": notif_data,
    }


@router.get("/claims/{claim_id}/documents/{doc_id}", summary="Download claim document")
async def download_claim_document(
    claim_id: str,
    doc_id: str,
    payload: dict = Depends(require_role("policyholder")),
    db: AsyncDatabase = Depends(get_db),
):
    """Download an uploaded claim document using Bearer authentication."""
    user = await _get_policyholder_user(db, payload)
    claim_oid = parse_object_id(claim_id, "claim_id")
    claim = await db[CLAIMS_COLLECTION].find_one(
        {"_id": claim_oid, "policyholder_user_id": user["_id"]}
    )
    if not claim:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Claim not found")

    doc = next((d for d in claim.get("documents", []) if str(d.get("id")) == doc_id), None)
    if not doc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found")

    file_path = doc.get("file_path")
    if not file_path:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Document file not found on server",
        )

    if file_path.startswith("http://") or file_path.startswith("https://"):
        return RedirectResponse(file_path)

    if not os.path.exists(file_path):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Document file not found on server",
        )

    return FileResponse(path=file_path, filename=doc.get("original_filename", "document"))


@router.get("/policies/{policy_id}/document", summary="Download policy document")
async def download_policy_document(
    policy_id: str,
    payload: dict = Depends(require_role("policyholder")),
    db: AsyncDatabase = Depends(get_db),
):
    """Download a linked policy document using Bearer authentication."""
    user = await _get_policyholder_user(db, payload)
    policy_oid = parse_object_id(policy_id, "policy_id")
    linked_ids = (user.get("policyholder_profile") or {}).get("policy_ids", [])

    if policy_oid not in linked_ids:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Policy not found or not linked to your account.",
        )

    policy = await db[POLICIES_COLLECTION].find_one({"_id": policy_oid})
    if not policy or not policy.get("file_url"):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Policy document file not found on server.",
        )

    file_url = policy["file_url"]
    if file_url.startswith("http://") or file_url.startswith("https://"):
        return RedirectResponse(file_url)

    if not os.path.exists(file_url):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Policy document file not found on server.",
        )

    return FileResponse(path=file_url, filename=os.path.basename(file_url))
