"""
NexClaim OTP Service.

Manages OTP generation, hashed storage in MongoDB `users.otp`, and verification.
Never logs plain-text OTP codes.
"""

import logging
from datetime import datetime, timedelta
from typing import Any, Dict

from pymongo.asynchronous.database import AsyncDatabase

from app.shared.backend.config import settings
from app.shared.backend.email_service import email_service
from app.shared.backend.models import USERS_COLLECTION
from app.shared.backend.security import generate_otp, hash_password, verify_password

logger = logging.getLogger(__name__)


class OtpService:
    """Handles OTP lifecycle: generation, delivery, and validation."""

    async def send_otp(self, db: AsyncDatabase, user: Dict[str, Any]) -> None:
        """Generate, hash, persist, and email a new OTP to the user."""
        otp = generate_otp()
        expires_at = datetime.utcnow() + timedelta(minutes=settings.OTP_EXPIRE_MINUTES)
        await db[USERS_COLLECTION].update_one(
            {"_id": user["_id"]},
            {
                "$set": {
                    "otp": {
                        "code_hash": hash_password(otp),
                        "expires_at": expires_at,
                    },
                    "updated_at": datetime.utcnow(),
                }
            },
        )
        logger.info("OTP generated and dispatched for user_id=%s", user["_id"])
        email_service.send_otp_email(user["email"], user["full_name"], otp)

    async def verify_otp(
        self,
        db: AsyncDatabase,
        user: Dict[str, Any],
        otp_code: str,
    ) -> bool:
        """Verify an OTP code against the stored bcrypt hash and check expiry."""
        otp_data = user.get("otp") or {}
        code_hash = otp_data.get("code_hash")
        expires_at = otp_data.get("expires_at")

        if not code_hash or not expires_at:
            logger.warning("OTP verification failed: no OTP on record for user_id=%s", user["_id"])
            return False

        if datetime.utcnow() > expires_at:
            logger.warning("OTP expired for user_id=%s", user["_id"])
            return False

        if not verify_password(otp_code, code_hash):
            logger.warning("OTP mismatch for user_id=%s", user["_id"])
            return False

        await db[USERS_COLLECTION].update_one(
            {"_id": user["_id"]},
            {
                "$set": {
                    "otp": None,
                    "is_verified": True,
                    "updated_at": datetime.utcnow(),
                }
            },
        )
        logger.info("OTP verified successfully for user_id=%s", user["_id"])
        return True


otp_service = OtpService()
