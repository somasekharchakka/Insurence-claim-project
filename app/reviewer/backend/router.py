"""
NexClaim Reviewer Router (MongoDB Atlas).

Handles claim review queue, full claim inspection with AI outputs,
and decision recording (APPROVED, REJECTED, ESCALATED).
"""

import json
import logging
import os
from datetime import datetime
from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import FileResponse, RedirectResponse
from pymongo import ASCENDING
from pymongo.asynchronous.database import AsyncDatabase

from app.shared.backend.audit_service import log_audit
from app.shared.backend.database import get_db
from app.shared.backend.models import (
    CLAIMS_COLLECTION,
    POLICIES_COLLECTION,
    USERS_COLLECTION,
    parse_object_id,
)
from app.shared.backend.notification_service import notification_service
from app.shared.backend.schemas import MessageResponse, ReviewerDecisionRequest
from app.shared.backend.security import require_role

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/reviewer", tags=["Reviewer"])


async def _get_reviewer_user(db: AsyncDatabase, payload: dict) -> Dict[str, Any]:
    """Retrieve the authenticated reviewer user document."""
    user_oid = parse_object_id(payload["sub"], "user_id")
    user = await db[USERS_COLLECTION].find_one({"_id": user_oid, "role": "reviewer"})
    if not user:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Reviewer profile not found",
        )
    return user


@router.get("/dashboard", summary="Reviewer dashboard summary")
async def get_dashboard(
    payload: dict = Depends(require_role("reviewer")),
    db: AsyncDatabase = Depends(get_db),
):
    """Return dashboard metrics for the authenticated reviewer."""
    reviewer = await _get_reviewer_user(db, payload)

    pending = await db[CLAIMS_COLLECTION].count_documents({"status": "UNDER_REVIEW"})
    reviewed = await db[CLAIMS_COLLECTION].count_documents(
        {"reviewer_decision.reviewer_user_id": reviewer["_id"]}
    )
    escalated = await db[CLAIMS_COLLECTION].count_documents(
        {"status": {"$in": ["ESCALATED", "ADMIN_REVIEW"]}}
    )
    total_claims = await db[CLAIMS_COLLECTION].count_documents({})

    return {
        "pending_claims": pending,
        "reviewed_by_me": reviewed,
        "escalated_claims": escalated,
        "total_claims": total_claims,
    }


@router.get("/claims", summary="List claims for review")
async def list_review_queue(
    status_filter: str = "UNDER_REVIEW",
    page: int = 1,
    page_size: int = 10,
    limit: int = 0,
    payload: dict = Depends(require_role("reviewer")),
    db: AsyncDatabase = Depends(get_db),
):
    """Return paginated list of claims with the specified status."""
    await _get_reviewer_user(db, payload)
    effective_size = limit if limit > 0 else page_size

    query: Dict[str, Any] = {}
    if status_filter != "all":
        query["status"] = status_filter

    total = await db[CLAIMS_COLLECTION].count_documents(query)
    claims = (
        await db[CLAIMS_COLLECTION]
        .find(query)
        .sort("created_at", ASCENDING)
        .skip((page - 1) * effective_size)
        .limit(effective_size)
        .to_list(length=effective_size)
    )

    holder_ids = list({c["policyholder_user_id"] for c in claims if c.get("policyholder_user_id")})
    holders_map: Dict[Any, Dict[str, Any]] = {}
    if holder_ids:
        holders = await db[USERS_COLLECTION].find(
            {"_id": {"$in": holder_ids}}
        ).to_list(length=len(holder_ids))
        holders_map = {h["_id"]: h for h in holders}

    items = []
    for c in claims:
        holder = holders_map.get(c.get("policyholder_user_id"), {})
        ai = c.get("ai_assessment") or {}
        risk = ai.get("risk_score") or {}
        rec = ai.get("recommendation") or {}
        items.append(
            {
                "id": str(c["_id"]),
                "status": c.get("status"),
                "diagnosis": c.get("diagnosis"),
                "hospital_name": c.get("hospital_name"),
                "claim_amount": c.get("claim_amount", 0.0),
                "extracted_patient_name": c.get("extracted_patient_name") or holder.get("full_name"),
                "risk_level": risk.get("risk_level"),
                "confidence_score": rec.get("confidence_score"),
                "recommendation": rec.get("action"),
                "created_at": c["created_at"].isoformat() if c.get("created_at") else None,
            }
        )

    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": effective_size,
    }


@router.get("/claims/{claim_id}", summary="Get full claim details for review")
async def get_claim_for_review(
    claim_id: str,
    payload: dict = Depends(require_role("reviewer")),
    db: AsyncDatabase = Depends(get_db),
):
    """Return complete claim details including AI brief for reviewer inspection."""
    await _get_reviewer_user(db, payload)
    claim_oid = parse_object_id(claim_id, "claim_id")
    claim = await db[CLAIMS_COLLECTION].find_one({"_id": claim_oid})
    if not claim:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Claim not found")

    holder = await db[USERS_COLLECTION].find_one({"_id": claim["policyholder_user_id"]})
    policy = (
        await db[POLICIES_COLLECTION].find_one({"_id": claim["policy_id"]})
        if claim.get("policy_id")
        else None
    )

    policyholder_info = None
    if holder:
        policyholder_info = {
            "full_name": holder.get("full_name"),
            "email": holder.get("email"),
            "phone": holder.get("phone"),
            "policy_number": policy.get("policy_number") if policy else None,
        }

    result: Dict[str, Any] = {
        "id": str(claim["_id"]),
        "status": claim.get("status"),
        "policyholder": policyholder_info,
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
    }

    ai = claim.get("ai_assessment") or {}
    brief = ai.get("brief")
    if brief:
        result["brief_data"] = brief
        result["validation"] = brief.get("validation_results", [])
        result["recommendation"] = brief.get("executive_summary", {})
        result["risk_score"] = brief.get("risk_assessment", {})
        result["pre_assessment_brief"] = json.dumps(brief, indent=2)

    return result


@router.get("/claims/{claim_id}/documents/{doc_id}/view", summary="View an uploaded claim document")
async def get_claim_document(
    claim_id: str,
    doc_id: str,
    payload: dict = Depends(require_role("reviewer")),
    db: AsyncDatabase = Depends(get_db),
):
    """Return the raw file for an uploaded claim document."""
    await _get_reviewer_user(db, payload)
    claim_oid = parse_object_id(claim_id, "claim_id")
    claim = await db[CLAIMS_COLLECTION].find_one({"_id": claim_oid})
    if not claim:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Claim not found")

    document = next((d for d in claim.get("documents", []) if str(d.get("id")) == doc_id), None)
    if not document or not document.get("file_path"):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found")

    file_path = document["file_path"]
    if file_path.startswith("http://") or file_path.startswith("https://"):
        return RedirectResponse(file_path)

    if not os.path.exists(file_path):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File missing on disk")

    return FileResponse(file_path)


@router.post("/claims/{claim_id}/decision", response_model=MessageResponse, summary="Submit reviewer decision")
async def submit_decision(
    claim_id: str,
    decision_request: ReviewerDecisionRequest,
    request: Request,
    payload: dict = Depends(require_role("reviewer")),
    db: AsyncDatabase = Depends(get_db),
):
    """Record a reviewer decision (APPROVED, REJECTED, or ESCALATED) for a claim."""
    reviewer = await _get_reviewer_user(db, payload)
    claim_oid = parse_object_id(claim_id, "claim_id")
    claim = await db[CLAIMS_COLLECTION].find_one({"_id": claim_oid})
    if not claim:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Claim not found")

    if claim.get("status") not in ("UNDER_REVIEW", "SUBMITTED"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Claim is in status '{claim.get('status')}' and cannot be reviewed",
        )

    if claim.get("reviewer_decision"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A decision has already been recorded for this claim",
        )

    now = datetime.utcnow()
    new_status = (
        "ADMIN_REVIEW"
        if decision_request.decision == "ESCALATED"
        else decision_request.decision
    )

    update_doc: Dict[str, Any] = {
        "reviewer_decision": {
            "reviewer_user_id": reviewer["_id"],
            "decision": decision_request.decision,
            "comments": decision_request.comments,
            "decided_at": now,
        },
        "status": new_status,
        "updated_at": now,
    }
    if decision_request.decision == "ESCALATED":
        update_doc["escalation"] = {
            "reviewer_user_id": reviewer["_id"],
            "reason": decision_request.comments,
            "escalated_at": now,
        }

    await db[CLAIMS_COLLECTION].update_one({"_id": claim_oid}, {"$set": update_doc})

    holder = await db[USERS_COLLECTION].find_one({"_id": claim["policyholder_user_id"]})
    if holder:
        await notification_service.notify_claim_status(
            db=db,
            user=holder,
            claim_id=claim_oid,
            status=new_status,
            message=f"Your claim #{claim_oid} has been reviewed. Decision: {decision_request.decision}",
            reviewer_comments=decision_request.comments,
            notification_type="SUCCESS" if decision_request.decision == "APPROVED" else "WARNING",
        )

    if decision_request.decision == "ESCALATED":
        admins = await db[USERS_COLLECTION].find({"role": "admin"}).to_list(length=50)
        for admin_user in admins:
            await notification_service.notify_admin(
                db=db,
                admin_user=admin_user,
                claim_id=claim_oid,
                message=f"Claim #{claim_oid} has been escalated by reviewer for your review.",
            )

    await log_audit(
        db,
        user_id=reviewer["_id"],
        action="REVIEWER_DECISION",
        resource="claims",
        details={"claim_id": str(claim_oid), "decision": decision_request.decision},
        request=request,
    )
    logger.info(
        "Reviewer decision recorded: claim_id=%s, decision=%s, reviewer_id=%s",
        claim_oid,
        decision_request.decision,
        reviewer["_id"],
    )
    return MessageResponse(
        message=f"Decision '{decision_request.decision}' recorded successfully"
    )
