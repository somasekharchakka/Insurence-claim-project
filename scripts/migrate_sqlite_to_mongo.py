"""
Idempotent SQLite-to-MongoDB Atlas Migration Script for NexClaim.

Reads all 21 SQLite tables from `database.db`, maps and embeds related entities
into the 8 MongoDB collections in `NexClaim`, preserves relationships using
deterministic ObjectIds, prevents duplicates on re-execution, and outputs a
verification report comparing SQLite vs. MongoDB counts.

Usage:
    python scripts/migrate_sqlite_to_mongo.py --sqlite database.db
"""

import argparse
import asyncio
import hashlib
import json
import logging
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from bson import ObjectId

# Ensure project root is on sys.path when invoked directly
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.shared.backend.config import settings
from app.shared.backend.database import close_mongo, init_mongo
from app.shared.backend.models import (
    AUDIT_LOGS_COLLECTION,
    CLAIMS_COLLECTION,
    CONTACT_MESSAGES_COLLECTION,
    NOTIFICATIONS_COLLECTION,
    POLICIES_COLLECTION,
    USERS_COLLECTION,
    build_audit_log_doc,
    build_claim_doc,
    build_contact_message_doc,
    build_notification_doc,
    build_policy_doc,
    build_user_doc,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(message)s",
)
logger = logging.getLogger("sqlite_to_mongo")


def _det_object_id(namespace: str, sqlite_id: int) -> ObjectId:
    """Create a deterministic 12-byte ObjectId for idempotent migration."""
    digest = hashlib.sha256(f"nexclaim:{namespace}:{sqlite_id}".encode("utf-8")).digest()
    return ObjectId(digest[:12])


def _parse_dt(val: Any) -> Optional[datetime]:
    """Parse SQLite datetime strings into Python datetime objects."""
    if val is None or isinstance(val, datetime):
        return val
    if isinstance(val, str):
        val = val.strip()
        if not val:
            return None
        for fmt in (
            "%Y-%m-%d %H:%M:%S.%f",
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%dT%H:%M:%S.%f",
            "%Y-%m-%dT%H:%M:%S",
            "%Y-%m-%d",
        ):
            try:
                return datetime.strptime(val, fmt)
            except ValueError:
                continue
    return None


def _parse_json(val: Any, default: Any) -> Any:
    """Safely parse JSON text columns from SQLite."""
    if val is None:
        return default
    if isinstance(val, (dict, list)):
        return val
    try:
        return json.loads(val)
    except (json.JSONDecodeError, TypeError):
        return default


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def _fetch_all(conn: sqlite3.Connection, table_name: str) -> List[sqlite3.Row]:
    if not _table_exists(conn, table_name):
        return []
    return conn.execute(f"SELECT * FROM {table_name}").fetchall()


async def migrate_sqlite_to_mongo(
    sqlite_path: str = "database.db",
    mongo_uri: Optional[str] = None,
    db_name: Optional[str] = None,
) -> Dict[str, Any]:
    """Migrate all SQLite data into MongoDB Atlas idempotently and return a report."""
    db_file = Path(sqlite_path)
    if not db_file.exists():
        raise FileNotFoundError(f"SQLite backup database not found: {sqlite_path}")

    conn = sqlite3.connect(str(db_file))
    conn.row_factory = sqlite3.Row

    report: Dict[str, Any] = {
        "sqlite_path": str(db_file.resolve()),
        "target_database": db_name or settings.MONGODB_DATABASE,
        "sqlite_counts": {},
        "migrated": {},
        "verification": {},
        "status": "SUCCESS",
    }

    db = await init_mongo(uri=mongo_uri, db_name=db_name, create_indexes=True)
    try:
        # Read all 21 SQLite tables
        roles_rows = _fetch_all(conn, "roles")
        users_rows = _fetch_all(conn, "users")
        ph_rows = _fetch_all(conn, "policyholders")
        rev_rows = _fetch_all(conn, "reviewers")
        admin_rows = _fetch_all(conn, "admins")
        blocked_rows = _fetch_all(conn, "blocked_users")
        ph_pol_rows = _fetch_all(conn, "policyholder_policies")
        policies_rows = _fetch_all(conn, "policies")
        claims_rows = _fetch_all(conn, "claims")
        claim_docs_rows = _fetch_all(conn, "claim_documents")
        ocr_rows = _fetch_all(conn, "ocr_results")
        ext_field_rows = _fetch_all(conn, "extracted_fields")
        val_rows = _fetch_all(conn, "validation_results")
        risk_rows = _fetch_all(conn, "risk_scores")
        rec_rows = _fetch_all(conn, "recommendations")
        rev_dec_rows = _fetch_all(conn, "reviewer_decisions")
        admin_dec_rows = _fetch_all(conn, "admin_decisions")
        esc_rows = _fetch_all(conn, "escalated_claims")
        notif_rows = _fetch_all(conn, "notifications")
        contact_rows = _fetch_all(conn, "contact_messages")
        audit_rows = _fetch_all(conn, "audit_logs")

        report["sqlite_counts"] = {
            "roles": len(roles_rows),
            "users": len(users_rows),
            "policyholders": len(ph_rows),
            "reviewers": len(rev_rows),
            "admins": len(admin_rows),
            "blocked_users": len(blocked_rows),
            "policyholder_policies": len(ph_pol_rows),
            "policies": len(policies_rows),
            "claims": len(claims_rows),
            "claim_documents": len(claim_docs_rows),
            "ocr_results": len(ocr_rows),
            "extracted_fields": len(ext_field_rows),
            "validation_results": len(val_rows),
            "risk_scores": len(risk_rows),
            "recommendations": len(rec_rows),
            "reviewer_decisions": len(rev_dec_rows),
            "admin_decisions": len(admin_dec_rows),
            "escalated_claims": len(esc_rows),
            "notifications": len(notif_rows),
            "contact_messages": len(contact_rows),
            "audit_logs": len(audit_rows),
        }

        # Build lookup maps from SQLite relations
        role_by_id = {r["id"]: r["name"] for r in roles_rows}
        ph_by_user_id = {r["user_id"]: r for r in ph_rows}
        user_id_by_ph_id = {r["id"]: r["user_id"] for r in ph_rows}
        rev_by_user_id = {r["user_id"]: r for r in rev_rows}
        user_id_by_rev_id = {r["id"]: r["user_id"] for r in rev_rows}
        user_id_by_admin_id = {r["id"]: r["user_id"] for r in admin_rows}
        blocked_by_user_id = {r["user_id"]: r for r in blocked_rows}

        ph_policy_links: Dict[int, List[int]] = {}
        for link in ph_pol_rows:
            ph_policy_links.setdefault(link["policyholder_id"], []).append(link["policy_id"])

        # -------------------------------------------------------------------
        # 1. Migrate policies first (needed for user policyholder_profile.policy_ids)
        # -------------------------------------------------------------------
        policy_oid_by_sqlite_id: Dict[int, ObjectId] = {}
        policies_inserted = 0
        policies_reused = 0

        # Precompute user ObjectId map for admin references
        prelim_user_oid_by_sqlite_id: Dict[int, ObjectId] = {
            u["id"]: _det_object_id("users", u["id"]) for u in users_rows
        }

        for p in policies_rows:
            existing_pol = await db[POLICIES_COLLECTION].find_one(
                {"policy_number": p["policy_number"]}
            )
            if existing_pol:
                policy_oid_by_sqlite_id[p["id"]] = existing_pol["_id"]
                policies_reused += 1
                continue

            pol_oid = _det_object_id("policies", p["id"])
            admin_sqlite_user_id = user_id_by_admin_id.get(p["admin_id"])
            created_by_admin_oid = (
                prelim_user_oid_by_sqlite_id.get(admin_sqlite_user_id)
                if admin_sqlite_user_id
                else None
            )
            pol_doc = build_policy_doc(
                policy_number=p["policy_number"],
                policy_name=p["policy_name"],
                insurer_name=p["insurer_name"],
                coverage_limit=float(p["coverage_limit"] or 0.0),
                covered_diseases=_parse_json(p["covered_diseases"], []),
                waiting_period_days=int(p["waiting_period_days"] or 0),
                premium_paid_until=_parse_dt(p["premium_paid_until"]),
                is_active=bool(p["is_active"]),
                raw_ocr_text=p["raw_ocr_text"],
                extracted_fields=_parse_json(p["extracted_fields_json"], {}),
                ocr_quality_score=float(p["ocr_quality_score"] or 0.0),
                file_url=p["file_path"],
                created_by_admin_id=created_by_admin_oid,
                created_at=_parse_dt(p["created_at"]),
                updated_at=_parse_dt(p["updated_at"]),
            )
            pol_doc["_id"] = pol_oid
            await db[POLICIES_COLLECTION].update_one(
                {"_id": pol_oid}, {"$setOnInsert": pol_doc}, upsert=True
            )
            policy_oid_by_sqlite_id[p["id"]] = pol_oid
            policies_inserted += 1

        report["migrated"]["policies"] = {
            "inserted": policies_inserted,
            "existing_reused": policies_reused,
        }

        # -------------------------------------------------------------------
        # 2. Migrate users (merging roles, profiles, block_status, policy links)
        # -------------------------------------------------------------------
        user_oid_by_sqlite_id: Dict[int, ObjectId] = {}
        users_inserted = 0
        users_reused = 0

        for u in users_rows:
            email_norm = u["email"].strip().lower()
            existing_user = await db[USERS_COLLECTION].find_one({"email": email_norm})
            if existing_user:
                user_oid_by_sqlite_id[u["id"]] = existing_user["_id"]
                users_reused += 1
                continue

            user_oid = prelim_user_oid_by_sqlite_id[u["id"]]
            role_name = role_by_id.get(u["role_id"], "policyholder")

            otp_obj = None
            if u["otp_code"] and u["otp_expires_at"]:
                otp_obj = {
                    "code_hash": u["otp_code"],
                    "expires_at": _parse_dt(u["otp_expires_at"]),
                }

            rev_profile = None
            if role_name == "reviewer" or u["id"] in rev_by_user_id:
                rv = rev_by_user_id.get(u["id"])
                rev_profile = {
                    "employee_id": rv["employee_id"] if rv else None,
                    "department": rv["department"] if rv else None,
                    "is_active": bool(rv["is_active"]) if rv else True,
                }

            ph_profile = None
            if role_name == "policyholder" or u["id"] in ph_by_user_id:
                ph = ph_by_user_id.get(u["id"])
                linked_pol_oids = []
                if ph:
                    for pol_sq_id in ph_policy_links.get(ph["id"], []):
                        if pol_sq_id in policy_oid_by_sqlite_id:
                            linked_pol_oids.append(policy_oid_by_sqlite_id[pol_sq_id])
                ph_profile = {"policy_ids": linked_pol_oids}

            block_status = None
            blk = blocked_by_user_id.get(u["id"])
            if blk:
                blk_admin_uid = user_id_by_admin_id.get(blk["blocked_by_admin_id"])
                block_status = {
                    "is_blocked": bool(blk["is_active_block"]),
                    "reason": blk["reason"],
                    "blocked_by_admin_id": (
                        prelim_user_oid_by_sqlite_id.get(blk_admin_uid)
                        if blk_admin_uid
                        else None
                    ),
                    "blocked_at": _parse_dt(blk["blocked_at"]),
                    "unblocked_at": _parse_dt(blk["unblocked_at"]),
                }

            user_doc = build_user_doc(
                full_name=u["full_name"],
                email=email_norm,
                phone=u["phone"],
                hashed_password=u["hashed_password"],
                role=role_name,
                is_active=bool(u["is_active"]),
                is_verified=bool(u["is_verified"]),
                first_login=bool(u["first_login"]),
                otp=otp_obj,
                reviewer_profile=rev_profile,
                policyholder_profile=ph_profile,
                block_status=block_status,
                created_at=_parse_dt(u["created_at"]),
                updated_at=_parse_dt(u["updated_at"]),
            )
            user_doc["_id"] = user_oid
            await db[USERS_COLLECTION].update_one(
                {"_id": user_oid}, {"$setOnInsert": user_doc}, upsert=True
            )
            user_oid_by_sqlite_id[u["id"]] = user_oid
            users_inserted += 1

        report["migrated"]["users"] = {
            "inserted": users_inserted,
            "existing_reused": users_reused,
        }

        # -------------------------------------------------------------------
        # 3. Migrate claims (embedding documents, AI assessment, decisions)
        # -------------------------------------------------------------------
        docs_by_claim_id: Dict[int, List[sqlite3.Row]] = {}
        for d in claim_docs_rows:
            docs_by_claim_id.setdefault(d["claim_id"], []).append(d)

        fields_by_ocr_id: Dict[int, List[Dict[str, Any]]] = {}
        for ef in ext_field_rows:
            fields_by_ocr_id.setdefault(ef["ocr_result_id"], []).append(
                {
                    "field_name": ef["field_name"],
                    "field_value": ef["field_value"],
                    "confidence": float(ef["confidence"] or 0.0),
                }
            )

        ocrs_by_claim_id: Dict[int, List[Dict[str, Any]]] = {}
        for oc in ocr_rows:
            if oc["claim_id"] is not None:
                ocrs_by_claim_id.setdefault(oc["claim_id"], []).append(
                    {
                        "source_type": oc["source_type"],
                        "raw_text": oc["raw_text"],
                        "ocr_quality_score": float(oc["ocr_quality_score"] or 0.0),
                        "extracted_fields": fields_by_ocr_id.get(oc["id"], []),
                        "created_at": _parse_dt(oc["created_at"]),
                    }
                )

        val_by_claim_id = {v["claim_id"]: v for v in val_rows}
        risk_by_claim_id = {r["claim_id"]: r for r in risk_rows}
        rec_by_claim_id = {r["claim_id"]: r for r in rec_rows}
        rev_dec_by_claim_id = {r["claim_id"]: r for r in rev_dec_rows}
        admin_dec_by_claim_id = {r["claim_id"]: r for r in admin_dec_rows}
        esc_by_claim_id = {e["claim_id"]: e for e in esc_rows}

        claims_inserted = 0
        claims_reused = 0
        for c in claims_rows:
            claim_oid = _det_object_id("claims", c["id"])
            existing_claim = await db[CLAIMS_COLLECTION].find_one({"_id": claim_oid})
            if existing_claim:
                claims_reused += 1
                continue

            holder_uid = user_id_by_ph_id.get(c["policyholder_id"])
            holder_oid = user_oid_by_sqlite_id.get(holder_uid) if holder_uid else None
            if not holder_oid:
                logger.warning("Skipping claim %s: missing policyholder mapping", c["id"])
                continue

            pol_oid = policy_oid_by_sqlite_id.get(c["policy_id"]) if c["policy_id"] else None

            embedded_docs = [
                {
                    "id": str(_det_object_id("claim_documents", d["id"])),
                    "doc_type": d["doc_type"],
                    "original_filename": d["original_filename"],
                    "stored_filename": d["stored_filename"],
                    "file_path": d["file_path"],
                    "mime_type": d["mime_type"],
                    "file_size_bytes": int(d["file_size_bytes"] or 0),
                    "uploaded_at": _parse_dt(d["uploaded_at"]),
                }
                for d in docs_by_claim_id.get(c["id"], [])
            ]

            brief_obj = _parse_json(c["ai_extraction_json"], {})
            vr = val_by_claim_id.get(c["id"])
            rk = risk_by_claim_id.get(c["id"])
            rc = rec_by_claim_id.get(c["id"])

            ai_assessment: Dict[str, Any] = {
                "brief": brief_obj if isinstance(brief_obj, dict) else {},
                "ocr_results": ocrs_by_claim_id.get(c["id"], []),
            }
            if vr:
                ai_assessment["validation"] = {
                    "is_policy_active": bool(vr["is_policy_active"]),
                    "is_premium_paid": bool(vr["is_premium_paid"]),
                    "is_disease_covered": bool(vr["is_disease_covered"]),
                    "is_within_limit": bool(vr["is_within_limit"]),
                    "is_waiting_period_met": bool(vr["is_waiting_period_met"]),
                    "results": _parse_json(vr["report_json"], []),
                }
            if rk:
                ai_assessment["risk_score"] = {
                    "risk_level": rk["risk_level"],
                    "probability": float(rk["probability"] or 0.0),
                    "features": _parse_json(rk["features_json"], []),
                }
            if rc:
                ai_assessment["recommendation"] = {
                    "action": rc["action"],
                    "confidence_score": float(rc["confidence_score"] or 0.0),
                    "reasons": _parse_json(rc["reasons_json"], []),
                    "explanation": rc["explanation"],
                }

            rd_row = rev_dec_by_claim_id.get(c["id"])
            rev_dec_obj = None
            if rd_row:
                rev_uid = user_id_by_rev_id.get(rd_row["reviewer_id"])
                rev_dec_obj = {
                    "reviewer_user_id": user_oid_by_sqlite_id.get(rev_uid) if rev_uid else None,
                    "decision": rd_row["decision"],
                    "comments": rd_row["comments"],
                    "decided_at": _parse_dt(rd_row["decided_at"]),
                }

            esc_row = esc_by_claim_id.get(c["id"])
            esc_obj = None
            if esc_row:
                esc_uid = user_id_by_rev_id.get(esc_row["reviewer_id"])
                esc_obj = {
                    "reviewer_user_id": user_oid_by_sqlite_id.get(esc_uid) if esc_uid else None,
                    "reason": esc_row["reason"],
                    "escalated_at": _parse_dt(esc_row["escalated_at"]),
                }

            ad_row = admin_dec_by_claim_id.get(c["id"])
            admin_dec_obj = None
            if ad_row:
                ad_uid = user_id_by_admin_id.get(ad_row["admin_id"])
                admin_dec_obj = {
                    "admin_user_id": user_oid_by_sqlite_id.get(ad_uid) if ad_uid else None,
                    "decision": ad_row["decision"],
                    "comments": ad_row["comments"],
                    "decided_at": _parse_dt(ad_row["decided_at"]),
                }

            claim_doc = build_claim_doc(
                policyholder_user_id=holder_oid,
                policy_id=pol_oid,
                claim_number=c["claim_number"],
                status_value=c["status"],
                diagnosis=c["diagnosis"],
                hospital_name=c["hospital_name"],
                admission_date=_parse_dt(c["admission_date"]),
                discharge_date=_parse_dt(c["discharge_date"]),
                claim_amount=float(c["claim_amount"] or 0.0),
                extracted_policy_number=c["extracted_policy_number"],
                extracted_patient_name=c["extracted_patient_name"],
                notes=c["notes"],
                documents=embedded_docs,
                ai_assessment=ai_assessment,
                reviewer_decision=rev_dec_obj,
                escalation=esc_obj,
                admin_decision=admin_dec_obj,
                created_at=_parse_dt(c["created_at"]),
                updated_at=_parse_dt(c["updated_at"]),
            )
            claim_doc["_id"] = claim_oid
            await db[CLAIMS_COLLECTION].update_one(
                {"_id": claim_oid}, {"$setOnInsert": claim_doc}, upsert=True
            )
            claims_inserted += 1

        report["migrated"]["claims"] = {
            "inserted": claims_inserted,
            "existing_reused": claims_reused,
        }

        # -------------------------------------------------------------------
        # 4. Migrate notifications, contact_messages, and audit_logs
        # -------------------------------------------------------------------
        notif_inserted = 0
        for n in notif_rows:
            user_oid = user_oid_by_sqlite_id.get(n["user_id"])
            if not user_oid:
                continue
            notif_oid = _det_object_id("notifications", n["id"])
            doc = build_notification_doc(
                user_id=user_oid,
                title=n["title"],
                message=n["message"],
                notification_type=n["notification_type"] or "INFO",
                is_read=bool(n["is_read"]),
                created_at=_parse_dt(n["created_at"]),
            )
            doc["_id"] = notif_oid
            res = await db[NOTIFICATIONS_COLLECTION].update_one(
                {"_id": notif_oid}, {"$setOnInsert": doc}, upsert=True
            )
            if res.upserted_id is not None:
                notif_inserted += 1
        report["migrated"]["notifications"] = {"inserted": notif_inserted}

        contact_inserted = 0
        for cm in contact_rows:
            cm_oid = _det_object_id("contact_messages", cm["id"])
            doc = build_contact_message_doc(
                full_name=cm["full_name"],
                email=cm["email"],
                subject=cm["subject"],
                message=cm["message"],
                status_value=cm["status"] or "NEW",
                priority=cm["priority"] or "Medium",
                category=cm["category"] or "General Enquiry",
                admin_notes=cm["admin_notes"],
                is_read=bool(cm["is_read"]),
                created_at=_parse_dt(cm["created_at"]),
            )
            doc["_id"] = cm_oid
            res = await db[CONTACT_MESSAGES_COLLECTION].update_one(
                {"_id": cm_oid}, {"$setOnInsert": doc}, upsert=True
            )
            if res.upserted_id is not None:
                contact_inserted += 1
        report["migrated"]["contact_messages"] = {"inserted": contact_inserted}

        audit_inserted = 0
        for al in audit_rows:
            al_oid = _det_object_id("audit_logs", al["id"])
            user_oid = user_oid_by_sqlite_id.get(al["user_id"]) if al["user_id"] else None
            doc = build_audit_log_doc(
                user_id=user_oid,
                action=al["action"],
                resource=al["resource"] or "",
                details=_parse_json(al["details_json"], {}),
                ip_address=al["ip_address"],
                created_at=_parse_dt(al["created_at"]),
            )
            doc["_id"] = al_oid
            res = await db[AUDIT_LOGS_COLLECTION].update_one(
                {"_id": al_oid}, {"$setOnInsert": doc}, upsert=True
            )
            if res.upserted_id is not None:
                audit_inserted += 1
        report["migrated"]["audit_logs"] = {"inserted": audit_inserted}

        # -------------------------------------------------------------------
        # 5. Verification against MongoDB
        # -------------------------------------------------------------------
        mongo_counts = {
            "users": await db[USERS_COLLECTION].count_documents({}),
            "policies": await db[POLICIES_COLLECTION].count_documents({}),
            "claims": await db[CLAIMS_COLLECTION].count_documents({}),
            "notifications": await db[NOTIFICATIONS_COLLECTION].count_documents({}),
            "contact_messages": await db[CONTACT_MESSAGES_COLLECTION].count_documents({}),
            "audit_logs": await db[AUDIT_LOGS_COLLECTION].count_documents({}),
        }
        report["verification"] = {
            "mongo_counts": mongo_counts,
            "users_match_or_exceed_sqlite": mongo_counts["users"] >= len(users_rows),
            "policies_match_or_exceed_sqlite": mongo_counts["policies"] >= len(policies_rows),
            "claims_match_or_exceed_sqlite": mongo_counts["claims"] >= len(claims_rows),
            "notifications_match_or_exceed_sqlite": mongo_counts["notifications"] >= len(notif_rows),
            "contact_messages_match_or_exceed_sqlite": mongo_counts["contact_messages"] >= len(contact_rows),
            "audit_logs_match_or_exceed_sqlite": mongo_counts["audit_logs"] >= len(audit_rows),
        }
        return report
    finally:
        conn.close()
        await close_mongo()


def main() -> None:
    parser = argparse.ArgumentParser(description="Migrate NexClaim SQLite DB to MongoDB Atlas")
    parser.add_argument("--sqlite", default="database.db", help="Path to SQLite database file")
    parser.add_argument("--db-name", default=None, help="Target MongoDB database name")
    args = parser.parse_args()

    result = asyncio.run(
        migrate_sqlite_to_mongo(sqlite_path=args.sqlite, db_name=args.db_name)
    )
    print(json.dumps(result, indent=2, default=str))


if __name__ == "__main__":
    main()
