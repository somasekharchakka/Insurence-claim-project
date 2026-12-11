"""
NexClaim Contact Messages Tests (MongoDB Atlas).
"""

from bson import ObjectId
from fastapi.testclient import TestClient

from app.shared.backend.database import get_database
from app.shared.backend.models import CONTACT_MESSAGES_COLLECTION, build_contact_message_doc


def test_submit_contact_message(client: TestClient):
    response = client.post(
        "/api/auth/contact",
        json={
            "full_name": "John Doe",
            "email": "johndoe@example.com",
            "subject": "Login Issue",
            "message": "I cannot login to my account.",
        },
    )
    assert response.status_code == 200
    assert (
        response.json()["message"]
        == "Your message has been sent successfully. We will get back to you soon!"
    )

    async def _find_msg():
        db = get_database()
        return await db[CONTACT_MESSAGES_COLLECTION].find_one(
            {"email": "johndoe@example.com"}
        )

    msg = client.portal.call(_find_msg)
    assert msg is not None
    assert msg["full_name"] == "John Doe"
    assert msg["subject"] == "Login Issue"
    assert msg["status"] == "NEW"


def test_admin_get_contact_messages(client: TestClient, auth_headers: dict):
    response = client.get("/api/admin/contact-messages", headers=auth_headers)
    assert response.status_code == 200
    data = response.json()
    assert isinstance(data, list)
    assert len(data) > 0
    assert "full_name" in data[0]


def test_admin_get_contact_message_stats(client: TestClient, auth_headers: dict):
    response = client.get("/api/admin/contact-messages/stats", headers=auth_headers)
    assert response.status_code == 200
    data = response.json()
    assert "total" in data
    assert "unread" in data
    assert "resolved" in data


def test_admin_update_contact_message(client: TestClient, auth_headers: dict):
    async def _insert_msg():
        db = get_database()
        res = await db[CONTACT_MESSAGES_COLLECTION].insert_one(
            build_contact_message_doc(
                full_name="Update Test",
                email="update.test@example.com",
                subject="Test Update",
                message="Test Update Msg",
            )
        )
        return str(res.inserted_id)

    msg_id = client.portal.call(_insert_msg)

    response = client.patch(
        f"/api/admin/contact-messages/{msg_id}",
        json={
            "status": "Resolved",
            "priority": "High",
            "admin_notes": "Fixed this issue",
        },
        headers=auth_headers,
    )
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "Resolved"
    assert data["priority"] == "High"
    assert data["admin_notes"] == "Fixed this issue"


def test_admin_delete_contact_message(client: TestClient, auth_headers: dict):
    async def _insert_msg():
        db = get_database()
        res = await db[CONTACT_MESSAGES_COLLECTION].insert_one(
            build_contact_message_doc(
                full_name="Delete Test",
                email="delete.test@example.com",
                subject="Test Delete",
                message="Test Delete Msg",
            )
        )
        return str(res.inserted_id)

    msg_id = client.portal.call(_insert_msg)

    response = client.delete(
        f"/api/admin/contact-messages/{msg_id}",
        headers=auth_headers,
    )
    assert response.status_code == 200

    async def _check_deleted():
        db = get_database()
        return await db[CONTACT_MESSAGES_COLLECTION].find_one(
            {"_id": ObjectId(msg_id)}
        )

    assert client.portal.call(_check_deleted) is None


def test_admin_export_contact_messages(client: TestClient, auth_headers: dict):
    response = client.get("/api/admin/contact-messages/export", headers=auth_headers)
    assert response.status_code == 200
    assert response.headers["content-type"] == "text/csv; charset=utf-8"
    assert "attachment; filename=contact_messages.csv" in response.headers["content-disposition"]
    assert "johndoe@example.com" in response.text
