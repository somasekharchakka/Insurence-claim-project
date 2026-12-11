"""
NexClaim Admin API Tests (MongoDB Atlas).

Tests for policy management, reviewer management, user blocking/unblocking,
and escalated claim handling.
"""

from unittest.mock import patch

from fastapi.testclient import TestClient


class TestAdminDashboard:
    """Tests for admin dashboard endpoint."""

    def test_dashboard_accessible_by_admin(self, client: TestClient, auth_headers: dict):
        response = client.get("/api/admin/dashboard", headers=auth_headers)
        assert response.status_code == 200
        data = response.json()
        assert "total_claims" in data
        assert "total_users" in data

    def test_dashboard_denied_for_reviewer(self, client: TestClient, reviewer_headers: dict):
        response = client.get("/api/admin/dashboard", headers=reviewer_headers)
        assert response.status_code == 403

    def test_dashboard_denied_without_auth(self, client: TestClient):
        response = client.get("/api/admin/dashboard")
        assert response.status_code in [401, 403]


class TestPolicyManagement:
    """Tests for policy CRUD operations."""

    def test_create_policy_manually(self, client: TestClient, auth_headers: dict):
        response = client.post(
            "/api/admin/policies/manual",
            json={
                "policy_number": "TEST-POL-001",
                "policy_name": "Test Health Policy",
                "coverage_limit": 500000.0,
                "covered_diseases": ["Dengue", "Malaria", "Typhoid"],
                "waiting_period_days": 30,
                "is_active": True,
            },
            headers=auth_headers,
        )
        assert response.status_code == 201
        assert isinstance(response.json()["policy_id"], str)

    def test_list_policies(self, client: TestClient, auth_headers: dict):
        response = client.get("/api/admin/policies", headers=auth_headers)
        assert response.status_code == 200
        assert "items" in response.json()

    def test_duplicate_policy_fails(self, client: TestClient, auth_headers: dict):
        policy_data = {
            "policy_number": "UNIQUE-POL-999",
            "policy_name": "Unique Policy",
            "coverage_limit": 100000.0,
            "covered_diseases": ["Fever"],
            "waiting_period_days": 0,
            "is_active": True,
        }
        client.post("/api/admin/policies/manual", json=policy_data, headers=auth_headers)
        response = client.post("/api/admin/policies/manual", json=policy_data, headers=auth_headers)
        assert response.status_code == 409


class TestReviewerManagement:
    """Tests for reviewer account management."""

    def test_create_reviewer(self, client: TestClient, auth_headers: dict):
        with patch("app.shared.backend.email_service.EmailService.send_welcome_email", return_value=True):
            response = client.post(
                "/api/admin/reviewers",
                json={
                    "full_name": "New Reviewer",
                    "email": "new_reviewer_test@nexclaim.com",
                    "password": "Reviewer@New2024",
                    "employee_id": "EMP-100",
                    "department": "Medical Claims",
                },
                headers=auth_headers,
            )
        assert response.status_code == 201

    def test_list_reviewers(self, client: TestClient, auth_headers: dict):
        response = client.get("/api/admin/reviewers", headers=auth_headers)
        assert response.status_code == 200
        assert isinstance(response.json(), list)


class TestUserManagement:
    """Tests for user listing, blocking, and unblocking."""

    def test_list_users(self, client: TestClient, auth_headers: dict):
        response = client.get("/api/admin/users", headers=auth_headers)
        assert response.status_code == 200
        assert "items" in response.json()

    def test_block_and_unblock_user_enforced(self, client: TestClient, auth_headers: dict):
        with patch("app.shared.backend.email_service.EmailService.send_welcome_email", return_value=True):
            create_res = client.post(
                "/api/admin/policyholders",
                json={
                    "full_name": "Block Target",
                    "email": "blocktarget@nexclaim.com",
                    "phone": "9876543219",
                    "password": "BlockTarget@2024",
                },
                headers=auth_headers,
            )
        assert create_res.status_code == 201
        user_id = create_res.json()["policyholder_id"]

        login_res = client.post(
            "/api/auth/login",
            json={
                "email": "blocktarget@nexclaim.com",
                "password": "BlockTarget@2024",
                "role": "policyholder",
            },
        )
        assert login_res.status_code == 200
        target_token = login_res.json()["access_token"]

        block_res = client.post(
            f"/api/admin/users/{user_id}/block",
            json={"reason": "Suspicious activity"},
            headers=auth_headers,
        )
        assert block_res.status_code == 200

        # Blocked user cannot call protected endpoints even with an existing JWT
        me_res = client.get("/api/auth/me", headers={"Authorization": f"Bearer {target_token}"})
        assert me_res.status_code == 403

        # Blocked user cannot log in
        login_blocked = client.post(
            "/api/auth/login",
            json={
                "email": "blocktarget@nexclaim.com",
                "password": "BlockTarget@2024",
                "role": "policyholder",
            },
        )
        assert login_blocked.status_code == 403

        unblock_res = client.post(f"/api/admin/users/{user_id}/unblock", headers=auth_headers)
        assert unblock_res.status_code == 200

        me_after = client.get("/api/auth/me", headers={"Authorization": f"Bearer {target_token}"})
        assert me_after.status_code == 200


class TestEscalatedClaims:
    """Tests for escalated claims management."""

    def test_list_escalated_claims(self, client: TestClient, auth_headers: dict):
        response = client.get("/api/admin/escalated-claims", headers=auth_headers)
        assert response.status_code == 200
        assert isinstance(response.json(), list)
