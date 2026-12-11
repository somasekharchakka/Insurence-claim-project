"""
NexClaim Security Module.

Handles JWT token creation/verification, token revocation checks,
bcrypt password hashing, cryptographic OTP & CAPTCHA generation,
server-side CAPTCHA validation, and role-based access control.
"""

import hashlib
import hmac
import logging
import secrets
import string
import uuid
from datetime import datetime, timedelta
from typing import Optional

import bcrypt
from bson import ObjectId
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jose import JWTError, jwt
from pymongo.asynchronous.database import AsyncDatabase

from app.shared.backend.config import settings
from app.shared.backend.database import get_db
from app.shared.backend.models import (
    CAPTCHAS_COLLECTION,
    REVOKED_TOKENS_COLLECTION,
    USERS_COLLECTION,
    parse_object_id,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Password hashing
# ---------------------------------------------------------------------------


def hash_password(password: str) -> str:
    """Hash a plain-text password or OTP using salted bcrypt."""
    salt = bcrypt.gensalt()
    hashed = bcrypt.hashpw(password.encode("utf-8"), salt)
    return hashed.decode("utf-8")


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verify a plain-text password or OTP against a bcrypt hash."""
    return bcrypt.checkpw(
        plain_password.encode("utf-8"),
        hashed_password.encode("utf-8"),
    )


def validate_password_strength(password: str) -> bool:
    """Validate password meets minimum strength requirements."""
    has_upper = any(c.isupper() for c in password)
    has_lower = any(c.islower() for c in password)
    has_digit = any(c.isdigit() for c in password)
    has_special = any(c in "@$!%*?&_-#" for c in password)
    return len(password) >= 8 and has_upper and has_lower and has_digit and has_special


# ---------------------------------------------------------------------------
# JWT
# ---------------------------------------------------------------------------


def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    """Create a signed JWT access token with unique jti and expiration."""
    if not settings.SECRET_KEY:
        raise RuntimeError("SECRET_KEY must be configured in environment variables")
    to_encode = data.copy()
    now = datetime.utcnow()
    expire = now + (
        expires_delta or timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    )
    to_encode["exp"] = expire
    to_encode["iat"] = now
    to_encode["jti"] = uuid.uuid4().hex
    return jwt.encode(to_encode, settings.SECRET_KEY, algorithm=settings.ALGORITHM)


def decode_access_token(token: str) -> dict:
    """Decode and validate a JWT access token signature and expiration."""
    try:
        payload = jwt.decode(
            token,
            settings.SECRET_KEY,
            algorithms=[settings.ALGORITHM],
        )
        if not payload.get("sub") or not payload.get("jti"):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid token payload",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return payload
    except JWTError as exc:
        logger.warning("JWT validation failed: %s", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc


# ---------------------------------------------------------------------------
# OTP & CAPTCHA
# ---------------------------------------------------------------------------

OTP_LENGTH = 6


def generate_otp() -> str:
    """Generate a cryptographically secure 6-digit numeric OTP."""
    return "".join(secrets.choice(string.digits) for _ in range(OTP_LENGTH))


def generate_math_captcha() -> dict:
    """Generate a math CAPTCHA challenge using a cryptographic RNG."""
    a = secrets.randbelow(20) + 1
    b = secrets.randbelow(20) + 1
    return {"question": f"What is {a} + {b}?", "answer": str(a + b)}


def hash_captcha_answer(answer: str) -> str:
    """Create a salted SHA-256 hash of a CAPTCHA answer."""
    salt = secrets.token_hex(16)
    normalized = str(answer).strip()
    digest = hashlib.sha256(f"{salt}:{normalized}".encode("utf-8")).hexdigest()
    return f"{salt}${digest}"


def verify_captcha_answer(answer: str, stored_hash: str) -> bool:
    """Verify a CAPTCHA answer against its salted SHA-256 hash."""
    if not stored_hash or "$" not in stored_hash:
        return False
    salt, expected_digest = stored_hash.split("$", 1)
    normalized = str(answer).strip()
    actual_digest = hashlib.sha256(f"{salt}:{normalized}".encode("utf-8")).hexdigest()
    return hmac.compare_digest(actual_digest, expected_digest)


async def verify_and_consume_captcha(
    db: AsyncDatabase,
    captcha_id: Optional[str],
    captcha_answer: Optional[str],
) -> bool:
    """Validate CAPTCHA against MongoDB and consume it (single-use)."""
    if not captcha_id or captcha_answer is None or not str(captcha_answer).strip():
        return False
    if not ObjectId.is_valid(captcha_id):
        return False

    oid = ObjectId(captcha_id)
    doc = await db[CAPTCHAS_COLLECTION].find_one_and_delete({"_id": oid})
    if not doc:
        return False
    expires_at = doc.get("expires_at")
    if not expires_at or datetime.utcnow() > expires_at:
        return False
    return verify_captcha_answer(str(captcha_answer), doc.get("answer", ""))


# ---------------------------------------------------------------------------
# HTTP Bearer & RBAC dependencies
# ---------------------------------------------------------------------------

security_scheme = HTTPBearer()


async def get_current_user_payload(
    credentials: HTTPAuthorizationCredentials = Depends(security_scheme),
    db: AsyncDatabase = Depends(get_db),
) -> dict:
    """
    FastAPI dependency: decode JWT, check token revocation, and verify
    that the user exists, is active, and is not blocked in MongoDB.
    """
    payload = decode_access_token(credentials.credentials)

    revoked = await db[REVOKED_TOKENS_COLLECTION].find_one({"jti": payload["jti"]})
    if revoked:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token has been revoked",
            headers={"WWW-Authenticate": "Bearer"},
        )

    user_oid = parse_object_id(payload["sub"], "user_id")
    user = await db[USERS_COLLECTION].find_one({"_id": user_oid})
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User account not found",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not user.get("is_active", True):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account is deactivated",
        )

    block_status = user.get("block_status") or {}
    if block_status.get("is_blocked"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your account has been blocked. Please contact support.",
        )

    payload["role"] = user.get("role", payload.get("role"))
    payload["first_login"] = bool(user.get("first_login", False))
    return payload


def require_role(*allowed_roles: str):
    """FastAPI dependency factory: enforce role-based access control."""

    async def role_checker(
        payload: dict = Depends(get_current_user_payload),
    ) -> dict:
        if payload.get("first_login"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Password change required before accessing this resource",
            )
        role = payload.get("role")
        if role not in allowed_roles:
            logger.warning(
                "Unauthorized access attempt for role=%s (required=%s)",
                role,
                allowed_roles,
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Access denied. Required role: {', '.join(allowed_roles)}",
            )
        return payload

    return role_checker
