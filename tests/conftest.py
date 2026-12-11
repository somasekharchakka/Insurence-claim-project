"""
NexClaim Test Configuration (MongoDB Atlas).

Provides shared session-scoped TestClient and MongoDB test database fixtures.
Uses `<MONGODB_DATABASE>_test` on MongoDB Atlas so production data in `NexClaim`
is never modified by the test suite.
"""

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.shared.backend.config import settings
from app.shared.backend.database import ensure_indexes, get_database
from app.shared.backend.models import USERS_COLLECTION, build_user_doc
from app.shared.backend.security import hash_password

TEST_ADMIN_EMAIL = "test_admin@nexclaim.com"
TEST_ADMIN_PASSWORD = "Admin@Test2024"
TEST_REVIEWER_EMAIL = "test_reviewer@nexclaim.com"
TEST_REVIEWER_PASSWORD = "Reviewer@Test2024"


@pytest.fixture(scope="session")
def client():
    """Provide a FastAPI TestClient backed by an isolated MongoDB test database."""
    original_db_name = settings.MONGODB_DATABASE
    test_db_name = f"{original_db_name}_test"
    settings.MONGODB_DATABASE = test_db_name

    async def _prepare_clean_test_db():
        db = get_database()
        await db.client.drop_database(test_db_name)
        await ensure_indexes(db)

        await db[USERS_COLLECTION].insert_many(
            [
                build_user_doc(
                    full_name="Test Admin",
                    email=TEST_ADMIN_EMAIL,
                    hashed_password=hash_password(TEST_ADMIN_PASSWORD),
                    role="admin",
                    is_active=True,
                    is_verified=True,
                    first_login=False,
                ),
                build_user_doc(
                    full_name="Test Reviewer",
                    email=TEST_REVIEWER_EMAIL,
                    hashed_password=hash_password(TEST_REVIEWER_PASSWORD),
                    role="reviewer",
                    is_active=True,
                    is_verified=True,
                    first_login=False,
                    reviewer_profile={
                        "employee_id": "T001",
                        "department": "Claims Review",
                        "is_active": True,
                    },
                ),
            ]
        )

    async def _cleanup_test_db():
        db = get_database()
        await db.client.drop_database(test_db_name)

    with TestClient(app) as test_client:
        test_client.portal.call(_prepare_clean_test_db)
        yield test_client
        test_client.portal.call(_cleanup_test_db)

    settings.MONGODB_DATABASE = original_db_name


@pytest.fixture(scope="session")
def admin_token(client: TestClient) -> str:
    """Return a JWT token for the test admin."""
    response = client.post(
        "/api/auth/login",
        json={
            "email": TEST_ADMIN_EMAIL,
            "password": TEST_ADMIN_PASSWORD,
            "role": "admin",
        },
    )
    assert response.status_code == 200, response.text
    return response.json()["access_token"]


@pytest.fixture(scope="session")
def auth_headers(admin_token: str) -> dict:
    """Return auth headers for the test admin."""
    return {"Authorization": f"Bearer {admin_token}"}


@pytest.fixture(scope="session")
def reviewer_token(client: TestClient) -> str:
    """Return a JWT token for the test reviewer (with CAPTCHA + OTP)."""
    from unittest.mock import patch

    captured = {}

    def _capture_otp(to_email, full_name, otp_code):
        captured["otp"] = otp_code
        return True

    cap_res = client.get("/api/auth/captcha")
    assert cap_res.status_code == 200
    captcha_id = cap_res.json()["captcha_id"]
    question = cap_res.json()["question"]
    # Question format: "What is A + B?"
    parts = question.replace("What is ", "").replace("?", "").split("+")
    answer = str(int(parts[0].strip()) + int(parts[1].strip()))

    with patch("app.shared.backend.email_service.EmailService.send_otp_email", side_effect=_capture_otp):
        login_res = client.post(
            "/api/auth/login",
            json={
                "email": TEST_REVIEWER_EMAIL,
                "password": TEST_REVIEWER_PASSWORD,
                "role": "reviewer",
                "captcha_id": captcha_id,
                "captcha_answer": answer,
            },
        )
    assert login_res.status_code == 200, login_res.text
    data = login_res.json()
    if data.get("require_otp"):
        otp_res = client.post(
            "/api/auth/login/verify-otp",
            json={"email": TEST_REVIEWER_EMAIL, "otp_code": captured["otp"]},
        )
        assert otp_res.status_code == 200, otp_res.text
        return otp_res.json()["access_token"]
    return data["access_token"]


@pytest.fixture(scope="session")
def reviewer_headers(reviewer_token: str) -> dict:
    """Return auth headers for the test reviewer."""
    return {"Authorization": f"Bearer {reviewer_token}"}
