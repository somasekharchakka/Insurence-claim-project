"""
End-to-End MongoDB Atlas Integration Tests for NexClaim.

Covers MongoDB connectivity, indexes, claim submission with OCR + AI assessment,
document download without ?token=, reviewer escalation, admin final decision,
notifications, and audit logs.
"""

import io
import json
from unittest.mock import patch

from bson import ObjectId
from fastapi.testclient import TestClient

from app.shared.backend.database import get_database
from app.shared.backend.models import (
    AUDIT_LOGS_COLLECTION,
    CLAIMS_COLLECTION,
    NOTIFICATIONS_COLLECTION,
)


def _create_sample_pdf_bytes(text: str) -> bytes:
    """Build a valid single-page PDF containing extractable text."""
    escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 12 Tf 50 700 Td ({escaped}) Tj ET".encode("latin-1")
    objs = [
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >> endobj\n",
        f"4 0 obj << /Length {len(stream)} >> stream\n".encode("latin-1")
        + stream
        + b"\nendstream endobj\n",
        b"5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
    ]
    buf = io.BytesIO()
    buf.write(b"%PDF-1.4\n")
    offsets = []
    for obj in objs:
        offsets.append(buf.tell())
        buf.write(obj)
    xref_pos = buf.tell()
    buf.write(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("latin-1"))
    for off in offsets:
        buf.write(f"{off:010d} 00000 n \n".encode("latin-1"))
    buf.write(
        f"trailer << /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode(
            "latin-1"
        )
    )
    return buf.getvalue()


def test_mongo_atlas_connectivity_and_indexes(client: TestClient):
    """Verify MongoDB ping succeeds and all required collections/indexes exist."""

    async def _check():
        db = get_database()
        ping = await db.command("ping")
        assert ping.get("ok") == 1.0
        users_idx = await db["users"].index_information()
        assert any(v.get("unique") for v in users_idx.values())
        captchas_idx = await db["captchas"].index_information()
        assert any(v.get("expireAfterSeconds") == 0 for v in captchas_idx.values())
        revoked_idx = await db["revoked_tokens"].index_information()
        assert any(v.get("unique") for v in revoked_idx.values())
        assert any(v.get("expireAfterSeconds") == 0 for v in revoked_idx.values())

    client.portal.call(_check)


def test_end_to_end_claim_ocr_ai_escalation_admin_audit(
    client: TestClient,
    auth_headers: dict,
    reviewer_headers: dict,
):
    """Full lifecycle: policy -> policyholder -> claim upload + OCR + AI -> escalate -> admin final decision."""
    # 1. Admin creates policy
    pol_res = client.post(
        "/api/admin/policies/manual",
        json={
            "policy_number": "POL-E2E-100",
            "policy_name": "Comprehensive Health Shield",
            "insurer_name": "NexClaim Insure",
            "coverage_limit": 200000.0,
            "covered_diseases": ["Dengue", "Appendicitis"],
            "waiting_period_days": 0,
            "is_active": True,
        },
        headers=auth_headers,
    )
    assert pol_res.status_code == 201
    policy_id = pol_res.json()["policy_id"]

    # 2. Admin creates policyholder linked to policy
    with patch("app.shared.backend.email_service.EmailService.send_welcome_email", return_value=True):
        ph_res = client.post(
            "/api/admin/policyholders",
            json={
                "full_name": "Alice E2E",
                "email": "alice.e2e@example.com",
                "phone": "9876501234",
                "password": "Alice@Pass2024",
                "policy_number": "POL-E2E-100",
            },
            headers=auth_headers,
        )
    assert ph_res.status_code == 201

    # 3. Policyholder logs in (first_login -> forced password change -> OTP login)
    login1 = client.post(
        "/api/auth/login",
        json={
            "email": "alice.e2e@example.com",
            "password": "Alice@Pass2024",
            "role": "policyholder",
        },
    )
    assert login1.status_code == 200
    assert login1.json()["first_login"] is True
    temp_token = login1.json()["access_token"]

    # First-login user cannot access dashboard before changing password
    blocked_dash = client.get(
        "/api/policyholder/dashboard",
        headers={"Authorization": f"Bearer {temp_token}"},
    )
    assert blocked_dash.status_code == 403

    captured = {}
    with patch(
        "app.shared.backend.email_service.EmailService.send_otp_email",
        side_effect=lambda e, n, c: captured.update({"otp": c}) or True,
    ):
        pw_res = client.post(
            "/api/auth/first-login-change-password",
            json={"new_password": "Alice@New2024"},
            headers={"Authorization": f"Bearer {temp_token}"},
        )
    assert pw_res.status_code == 200

    # Verify OTP from first login flow, then log in normally
    with patch(
        "app.shared.backend.email_service.EmailService.send_otp_email",
        side_effect=lambda e, n, c: captured.update({"otp": c}) or True,
    ):
        login2 = client.post(
            "/api/auth/login",
            json={
                "email": "alice.e2e@example.com",
                "password": "Alice@New2024",
                "role": "policyholder",
            },
        )
    assert login2.status_code == 200
    assert login2.json()["require_otp"] is True

    otp_login = client.post(
        "/api/auth/login/verify-otp",
        json={"email": "alice.e2e@example.com", "otp_code": captured["otp"]},
    )
    assert otp_login.status_code == 200
    ph_headers = {"Authorization": f"Bearer {otp_login.json()['access_token']}"}

    # 4. Submit claim with real PDF documents (triggers OCR + AI pipeline)
    pdf_bytes = _create_sample_pdf_bytes(
        "Patient Name: Alice E2E Policy Number: POL-E2E-100 "
        "Hospital Name: Apollo Care Hospital Diagnosis: Dengue Fever Claim Amount: 45000"
    )
    with (
        patch("app.shared.backend.email_service.EmailService.send_claim_status_email", return_value=True),
        patch("app.shared.backend.email_service.EmailService.send_reviewer_notification_email", return_value=True),
    ):
        submit_res = client.post(
            "/api/policyholder/claims/submit",
            data={"notes": "Hospitalized for Dengue", "doc_types": json.dumps(["CLAIM_FORM", "HOSPITAL_BILL", "DISCHARGE_SUMMARY"])},
            files=[
                ("files", ("claim_form.pdf", pdf_bytes, "application/pdf")),
                ("files", ("hospital_bill.pdf", pdf_bytes, "application/pdf")),
                ("files", ("discharge_summary.pdf", pdf_bytes, "application/pdf")),
            ],
            headers=ph_headers,
        )
    assert submit_res.status_code == 201, submit_res.text
    claim_id = submit_res.json()["claim_id"]

    # 5. Verify claim detail & document download via Bearer header (no ?token=)
    detail_res = client.get(f"/api/policyholder/claims/{claim_id}", headers=ph_headers)
    assert detail_res.status_code == 200
    detail = detail_res.json()
    assert len(detail["documents"]) == 3
    doc_id = detail["documents"][0]["id"]

    # Calling document download without Bearer header must fail (even with ?token= query param)
    no_auth_doc = client.get(f"/api/policyholder/claims/{claim_id}/documents/{doc_id}?token=fake")
    assert no_auth_doc.status_code in (401, 403)

    ok_doc = client.get(
        f"/api/policyholder/claims/{claim_id}/documents/{doc_id}",
        headers=ph_headers,
    )
    assert ok_doc.status_code == 200

    # Ensure claim is in UNDER_REVIEW for reviewer escalation test
    async def _force_under_review():
        db = get_database()
        await db[CLAIMS_COLLECTION].update_one(
            {"_id": ObjectId(claim_id)},
            {"$set": {"status": "UNDER_REVIEW"}},
        )

    client.portal.call(_force_under_review)

    # 6. Reviewer escalates claim -> ADMIN_REVIEW
    with patch("app.shared.backend.email_service.EmailService.send_claim_status_email", return_value=True):
        esc_res = client.post(
            f"/api/reviewer/claims/{claim_id}/decision",
            json={"decision": "ESCALATED", "comments": "Verify itemized pharmacy bill"},
            headers=reviewer_headers,
        )
    assert esc_res.status_code == 200

    esc_list = client.get("/api/admin/escalated-claims", headers=auth_headers)
    assert esc_list.status_code == 200
    assert any(item["id"] == claim_id for item in esc_list.json())

    # 7. Admin issues final decision
    with patch("app.shared.backend.email_service.EmailService.send_claim_status_email", return_value=True):
        final_res = client.post(
            f"/api/admin/escalated-claims/{claim_id}/decision",
            json={"decision": "FINAL_APPROVED", "comments": "Verified and approved"},
            headers=auth_headers,
        )
    assert final_res.status_code == 200

    # 8. Verify notifications and audit logs exist in MongoDB
    notif_res = client.get("/api/auth/notifications", headers=ph_headers)
    assert notif_res.status_code == 200
    assert len(notif_res.json()) >= 2

    async def _verify_audit_and_notif():
        db = get_database()
        audit_cnt = await db[AUDIT_LOGS_COLLECTION].count_documents(
            {"action": {"$in": ["CLAIM_SUBMITTED", "REVIEWER_DECISION", "ADMIN_FINAL_DECISION"]}}
        )
        assert audit_cnt >= 3
        notif_cnt = await db[NOTIFICATIONS_COLLECTION].count_documents({})
        assert notif_cnt >= 2

    client.portal.call(_verify_audit_and_notif)
    assert policy_id
