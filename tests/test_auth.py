"""
NexClaim Authentication Tests (MongoDB Atlas).

Tests server-side CAPTCHA, registration, duplicate email validation,
OTP verification, login, logout/token revocation, and /me profile.
"""

from datetime import datetime, timedelta
from unittest.mock import patch

from bson import ObjectId
from fastapi.testclient import TestClient

from app.shared.backend.database import get_database
from app.shared.backend.models import CAPTCHAS_COLLECTION, USERS_COLLECTION
from tests.conftest import (
    TEST_ADMIN_EMAIL,
    TEST_ADMIN_PASSWORD,
    TEST_REVIEWER_EMAIL,
    TEST_REVIEWER_PASSWORD,
)


def _solve_captcha(client: TestClient) -> tuple[str, str]:
    res = client.get("/api/auth/captcha")
    assert res.status_code == 200
    data = res.json()
    assert "answer" not in data
    parts = data["question"].replace("What is ", "").replace("?", "").split("+")
    answer = str(int(parts[0].strip()) + int(parts[1].strip()))
    return data["captcha_id"], answer


class TestCaptcha:
    """Tests for server-side CAPTCHA endpoint."""

    def test_get_captcha_does_not_leak_answer(self, client: TestClient):
        response = client.get("/api/auth/captcha")
        assert response.status_code == 200
        data = response.json()
        assert "captcha_id" in data
        assert "question" in data
        assert "answer" not in data

    def test_expired_captcha_rejected(self, client: TestClient):
        cap_id, answer = _solve_captcha(client)

        async def _expire():
            db = get_database()
            await db[CAPTCHAS_COLLECTION].update_one(
                {"_id": ObjectId(cap_id)},
                {"$set": {"expires_at": datetime.utcnow() - timedelta(minutes=1)}},
            )

        client.portal.call(_expire)
        res = client.post(
            "/api/auth/login",
            json={
                "email": TEST_REVIEWER_EMAIL,
                "password": TEST_REVIEWER_PASSWORD,
                "role": "reviewer",
                "captcha_id": cap_id,
                "captcha_answer": answer,
            },
        )
        assert res.status_code == 400


class TestRegistration:
    """Tests for policyholder registration and OTP verification."""

    def test_register_valid_policyholder_and_verify_otp(self, client: TestClient):
        captured = {}

        def _capture_otp(to_email, full_name, otp_code):
            captured["otp"] = otp_code
            return True

        cap_id, answer = _solve_captcha(client)
        with patch(
            "app.shared.backend.email_service.EmailService.send_otp_email",
            side_effect=_capture_otp,
        ):
            response = client.post(
                "/api/auth/register",
                json={
                    "full_name": "Test User",
                    "email": "jahnavichevuri@gmail.com",
                    "phone": "9876543210",
                    "policy_number": "POL-TEST-001",
                    "policy_pin": "1234",
                    "password": "Test@Pass1",
                    "captcha_id": cap_id,
                    "captcha_answer": answer,
                },
            )
        assert response.status_code == 201
        assert "Registration successful" in response.json()["message"]
        assert len(captured["otp"]) == 6

        verify_res = client.post(
            "/api/auth/verify-otp",
            json={"email": "jahnavichevuri@gmail.com", "otp_code": captured["otp"]},
        )
        assert verify_res.status_code == 200
        assert "verified" in verify_res.json()["message"].lower()

    def test_register_duplicate_email_fails(self, client: TestClient):
        cap_id1, ans1 = _solve_captcha(client)
        data = {
            "full_name": "Duplicate User",
            "email": "dup@example.com",
            "phone": "9999999999",
            "policy_number": "POL-DUP-001",
            "policy_pin": "5678",
            "password": "Test@Pass1",
            "captcha_id": cap_id1,
            "captcha_answer": ans1,
        }
        with patch("app.shared.backend.email_service.EmailService.send_otp_email", return_value=True):
            res1 = client.post("/api/auth/register", json=data)
            assert res1.status_code == 201

            cap_id2, ans2 = _solve_captcha(client)
            data["policy_number"] = "POL-DUP-002"
            data["captcha_id"] = cap_id2
            data["captcha_answer"] = ans2
            res2 = client.post("/api/auth/register", json=data)
            assert res2.status_code == 409

    def test_register_weak_password_fails(self, client: TestClient):
        cap_id, ans = _solve_captcha(client)
        response = client.post(
            "/api/auth/register",
            json={
                "full_name": "Weak Pass",
                "email": "weakpass@example.com",
                "phone": "1234567890",
                "policy_number": "POL-WEAK-001",
                "policy_pin": "0000",
                "password": "weak",
                "captcha_id": cap_id,
                "captcha_answer": ans,
            },
        )
        assert response.status_code == 422

    def test_expired_otp_rejected(self, client: TestClient):
        captured = {}

        def _capture_otp(to_email, full_name, otp_code):
            captured["otp"] = otp_code
            return True

        cap_id, ans = _solve_captcha(client)
        with patch(
            "app.shared.backend.email_service.EmailService.send_otp_email",
            side_effect=_capture_otp,
        ):
            reg = client.post(
                "/api/auth/register",
                json={
                    "full_name": "OTP Expire User",
                    "email": "otpexpire@example.com",
                    "phone": "9123456780",
                    "policy_number": "POL-EXP-001",
                    "password": "Test@Pass1",
                    "captcha_id": cap_id,
                    "captcha_answer": ans,
                },
            )
            assert reg.status_code == 201

        async def _expire_otp():
            db = get_database()
            await db[USERS_COLLECTION].update_one(
                {"email": "otpexpire@example.com"},
                {"$set": {"otp.expires_at": datetime.utcnow() - timedelta(minutes=1)}},
            )

        client.portal.call(_expire_otp)
        res = client.post(
            "/api/auth/verify-otp",
            json={"email": "otpexpire@example.com", "otp_code": captured["otp"]},
        )
        assert res.status_code == 400


class TestLoginAndLogout:
    """Tests for user login, logout, and token revocation."""

    def test_admin_login_succeeds(self, client: TestClient):
        response = client.post(
            "/api/auth/login",
            json={"email": TEST_ADMIN_EMAIL, "password": TEST_ADMIN_PASSWORD, "role": "admin"},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["access_token"]
        assert data["role"] == "admin"

    def test_wrong_password_fails(self, client: TestClient):
        response = client.post(
            "/api/auth/login",
            json={"email": TEST_ADMIN_EMAIL, "password": "WrongPassword", "role": "admin"},
        )
        assert response.status_code == 401

    def test_reviewer_login_requires_valid_captcha_and_otp(self, client: TestClient):
        bad_res = client.post(
            "/api/auth/login",
            json={
                "email": TEST_REVIEWER_EMAIL,
                "password": TEST_REVIEWER_PASSWORD,
                "role": "reviewer",
                "captcha_id": "invalid",
                "captcha_answer": "10",
            },
        )
        assert bad_res.status_code == 400

        captured = {}
        cap_id, ans = _solve_captcha(client)
        with patch(
            "app.shared.backend.email_service.EmailService.send_otp_email",
            side_effect=lambda e, n, c: captured.update({"otp": c}) or True,
        ):
            ok_res = client.post(
                "/api/auth/login",
                json={
                    "email": TEST_REVIEWER_EMAIL,
                    "password": TEST_REVIEWER_PASSWORD,
                    "role": "reviewer",
                    "captcha_id": cap_id,
                    "captcha_answer": ans,
                },
            )
        assert ok_res.status_code == 200
        assert ok_res.json()["require_otp"] is True

        otp_res = client.post(
            "/api/auth/login/verify-otp",
            json={"email": TEST_REVIEWER_EMAIL, "otp_code": captured["otp"]},
        )
        assert otp_res.status_code == 200
        assert otp_res.json()["role"] == "reviewer"
        assert otp_res.json()["access_token"]

    def test_nonexistent_user_fails(self, client: TestClient):
        response = client.post(
            "/api/auth/login",
            json={"email": "nobody@example.com", "password": "Whatever@1", "role": "policyholder"},
        )
        assert response.status_code == 401

    def test_logout_revokes_token(self, client: TestClient):
        login_res = client.post(
            "/api/auth/login",
            json={"email": TEST_ADMIN_EMAIL, "password": TEST_ADMIN_PASSWORD, "role": "admin"},
        )
        token = login_res.json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}

        assert client.get("/api/auth/me", headers=headers).status_code == 200

        logout_res = client.post("/api/auth/logout", headers=headers)
        assert logout_res.status_code == 200

        after_res = client.get("/api/auth/me", headers=headers)
        assert after_res.status_code == 401


class TestProfile:
    """Tests for the /me profile endpoint."""

    def test_get_profile_authenticated(self, client: TestClient, auth_headers: dict):
        response = client.get("/api/auth/me", headers=auth_headers)
        assert response.status_code == 200
        assert response.json()["email"] == TEST_ADMIN_EMAIL

    def test_get_profile_unauthenticated(self, client: TestClient):
        response = client.get("/api/auth/me")
        assert response.status_code in [401, 403]
