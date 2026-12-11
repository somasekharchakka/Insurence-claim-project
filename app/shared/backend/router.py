"""
NexClaim Shared Authentication Router (MongoDB Atlas).

Handles server-side CAPTCHA, registration, OTP verification, login,
server-side logout (token revocation), first-login password change,
user profile, notifications, and contact messages.
"""

import logging
from datetime import datetime, timedelta
from typing import List

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pymongo import DESCENDING
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import DuplicateKeyError

from app.shared.backend.audit_service import log_audit
from app.shared.backend.config import settings
from app.shared.backend.database import get_db
from app.shared.backend.models import (
    CAPTCHAS_COLLECTION,
    CONTACT_MESSAGES_COLLECTION,
    NOTIFICATIONS_COLLECTION,
    POLICIES_COLLECTION,
    REVOKED_TOKENS_COLLECTION,
    USERS_COLLECTION,
    build_contact_message_doc,
    build_notification_doc,
    build_policy_doc,
    build_user_doc,
    parse_object_id,
)
from app.shared.backend.otp_service import otp_service
from app.shared.backend.schemas import (
    CaptchaResponse,
    ContactMessageRequest,
    FirstLoginPasswordChangeRequest,
    LoginRequest,
    LoginResponse,
    MessageResponse,
    NotificationResponse,
    OtpVerifyRequest,
    PolicyholderRegisterRequest,
    UserResponse,
)
from app.shared.backend.security import (
    create_access_token,
    generate_math_captcha,
    get_current_user_payload,
    hash_captcha_answer,
    hash_password,
    validate_password_strength,
    verify_and_consume_captcha,
    verify_password,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/auth", tags=["Authentication"])


# ---------------------------------------------------------------------------
# CAPTCHA
# ---------------------------------------------------------------------------

@router.get("/captcha", response_model=CaptchaResponse, summary="Get math CAPTCHA")
async def get_captcha(db: AsyncDatabase = Depends(get_db)):
    """Generate a math CAPTCHA challenge and store its hashed answer in MongoDB."""
    captcha = generate_math_captcha()
    expires_at = datetime.utcnow() + timedelta(minutes=settings.CAPTCHA_EXPIRE_MINUTES)
    result = await db[CAPTCHAS_COLLECTION].insert_one(
        {
            "answer": hash_captcha_answer(captcha["answer"]),
            "expires_at": expires_at,
        }
    )
    return CaptchaResponse(
        captcha_id=str(result.inserted_id),
        question=captcha["question"],
    )


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

@router.post(
    "/register",
    response_model=MessageResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Register a new policyholder",
)
async def register_policyholder(
    request_data: PolicyholderRegisterRequest,
    request: Request,
    db: AsyncDatabase = Depends(get_db),
):
    """Register a new policyholder account and send OTP for email verification."""
    captcha_ok = await verify_and_consume_captcha(
        db,
        request_data.captcha_id,
        str(request_data.captcha_answer),
    )
    if not captcha_ok:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired CAPTCHA answer",
        )

    normalized_email = request_data.email.strip().lower()
    existing_user = await db[USERS_COLLECTION].find_one({"email": normalized_email})
    if existing_user:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account with this email already exists",
        )

    # Check whether policy exists and is already linked to another policyholder
    policy = await db[POLICIES_COLLECTION].find_one(
        {"policy_number": request_data.policy_number}
    )
    if policy:
        linked = await db[USERS_COLLECTION].find_one(
            {
                "role": "policyholder",
                "policyholder_profile.policy_ids": policy["_id"],
            }
        )
        if linked:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This policy number is already registered",
            )

    if not validate_password_strength(request_data.password):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                "Password must be at least 8 characters with uppercase, "
                "lowercase, digit, and special character"
            ),
        )

    if not policy:
        policy_doc = build_policy_doc(
            policy_number=request_data.policy_number,
            policy_name="Standard Coverage",
        )
        policy_res = await db[POLICIES_COLLECTION].insert_one(policy_doc)
        policy_id = policy_res.inserted_id
    else:
        policy_id = policy["_id"]

    user_doc = build_user_doc(
        full_name=request_data.full_name,
        email=normalized_email,
        phone=request_data.phone,
        hashed_password=hash_password(request_data.password),
        role="policyholder",
        is_active=True,
        is_verified=False,
        first_login=False,
        policyholder_profile={"policy_ids": [policy_id]},
    )

    try:
        user_res = await db[USERS_COLLECTION].insert_one(user_doc)
    except DuplicateKeyError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account with this email already exists",
        ) from exc

    user_doc["_id"] = user_res.inserted_id
    await otp_service.send_otp(db, user_doc)

    await log_audit(
        db,
        user_id=user_res.inserted_id,
        action="POLICYHOLDER_REGISTER",
        resource="users",
        details={"policy_number": request_data.policy_number},
        request=request,
    )

    logger.info("New policyholder registered: user_id=%s", user_res.inserted_id)
    return MessageResponse(
        message="Registration successful. Please verify your email with the OTP sent."
    )


# ---------------------------------------------------------------------------
# OTP Verification
# ---------------------------------------------------------------------------

@router.post("/verify-otp", response_model=MessageResponse, summary="Verify email OTP")
async def verify_otp(
    request_data: OtpVerifyRequest,
    request: Request,
    db: AsyncDatabase = Depends(get_db),
):
    """Verify a user's email address using the OTP code."""
    normalized_email = request_data.email.strip().lower()
    user = await db[USERS_COLLECTION].find_one({"email": normalized_email})
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    if user.get("is_verified"):
        return MessageResponse(message="Email is already verified")

    if not await otp_service.verify_otp(db, user, request_data.otp_code):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired OTP code",
        )

    await log_audit(
        db,
        user_id=user["_id"],
        action="EMAIL_OTP_VERIFIED",
        resource="users",
        request=request,
    )
    return MessageResponse(message="Email verified successfully. You can now log in.")


@router.post("/resend-otp", response_model=MessageResponse, summary="Resend OTP")
async def resend_otp(
    email: str,
    db: AsyncDatabase = Depends(get_db),
):
    """Resend OTP to a user's email address."""
    normalized_email = email.strip().lower()
    user = await db[USERS_COLLECTION].find_one({"email": normalized_email})
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    if user.get("is_verified"):
        return MessageResponse(message="Email is already verified")
    await otp_service.send_otp(db, user)
    return MessageResponse(message="OTP resent to your email address")


# ---------------------------------------------------------------------------
# Login & Logout
# ---------------------------------------------------------------------------

@router.post("/login", response_model=LoginResponse, summary="User login")
async def login(
    request_data: LoginRequest,
    request: Request,
    db: AsyncDatabase = Depends(get_db),
):
    """Authenticate a user and return a JWT access token or OTP requirement."""
    normalized_email = request_data.email.strip().lower()
    user = await db[USERS_COLLECTION].find_one({"email": normalized_email})
    if not user or not verify_password(request_data.password, user.get("hashed_password", "")):
        await log_audit(
            db,
            user_id=user["_id"] if user else None,
            action="LOGIN_FAILED",
            resource="auth",
            details={"reason": "invalid_credentials"},
            request=request,
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password",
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

    role_name = user.get("role", "unknown")
    if role_name != request_data.role:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"You do not have access to the {request_data.role} portal.",
        )

    if role_name == "reviewer":
        captcha_ok = await verify_and_consume_captcha(
            db,
            request_data.captcha_id,
            request_data.captcha_answer,
        )
        if not captcha_ok:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid or expired CAPTCHA answer",
            )

    first_login = bool(user.get("first_login", False))
    if role_name in ("policyholder", "reviewer") and not first_login:
        await otp_service.send_otp(db, user)
        await log_audit(
            db,
            user_id=user["_id"],
            action="LOGIN_OTP_REQUIRED",
            resource="auth",
            details={"role": role_name},
            request=request,
        )
        return LoginResponse(require_otp=True, email=user["email"])

    token_data = {
        "sub": str(user["_id"]),
        "email": user["email"],
        "role": role_name,
    }
    access_token = create_access_token(data=token_data)

    await log_audit(
        db,
        user_id=user["_id"],
        action="LOGIN_SUCCESS",
        resource="auth",
        details={"role": role_name, "first_login": first_login},
        request=request,
    )
    logger.info("User logged in: user_id=%s (role=%s)", user["_id"], role_name)
    return LoginResponse(
        access_token=access_token,
        role=role_name,
        user_id=str(user["_id"]),
        full_name=user["full_name"],
        first_login=first_login,
    )


@router.post("/login/verify-otp", response_model=LoginResponse, summary="Verify OTP for login")
async def login_verify_otp(
    request_data: OtpVerifyRequest,
    request: Request,
    db: AsyncDatabase = Depends(get_db),
):
    """Complete OTP login verification and return a signed JWT."""
    normalized_email = request_data.email.strip().lower()
    user = await db[USERS_COLLECTION].find_one({"email": normalized_email})
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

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

    if not await otp_service.verify_otp(db, user, request_data.otp_code):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired OTP code",
        )

    role_name = user.get("role", "unknown")
    token_data = {
        "sub": str(user["_id"]),
        "email": user["email"],
        "role": role_name,
    }
    access_token = create_access_token(data=token_data)

    await log_audit(
        db,
        user_id=user["_id"],
        action="LOGIN_OTP_SUCCESS",
        resource="auth",
        details={"role": role_name},
        request=request,
    )
    logger.info("User completed OTP login: user_id=%s", user["_id"])
    return LoginResponse(
        access_token=access_token,
        role=role_name,
        user_id=str(user["_id"]),
        full_name=user["full_name"],
        first_login=bool(user.get("first_login", False)),
    )


@router.post("/logout", response_model=MessageResponse, summary="Revoke current JWT")
async def logout(
    request: Request,
    payload: dict = Depends(get_current_user_payload),
    db: AsyncDatabase = Depends(get_db),
):
    """Revoke the current JWT token server-side by storing its jti until expiry."""
    jti = payload["jti"]
    exp_ts = payload.get("exp")
    expires_at = (
        datetime.utcfromtimestamp(exp_ts)
        if exp_ts
        else datetime.utcnow() + timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    )
    try:
        await db[REVOKED_TOKENS_COLLECTION].insert_one(
            {"jti": jti, "expires_at": expires_at}
        )
    except DuplicateKeyError:
        pass

    user_oid = parse_object_id(payload["sub"], "user_id")
    await log_audit(
        db,
        user_id=user_oid,
        action="LOGOUT",
        resource="auth",
        request=request,
    )
    return MessageResponse(message="Logged out successfully")


@router.post("/first-login-change-password", response_model=MessageResponse)
async def first_login_change_password(
    request_data: FirstLoginPasswordChangeRequest,
    request: Request,
    payload: dict = Depends(get_current_user_payload),
    db: AsyncDatabase = Depends(get_db),
):
    """Force password change on first login."""
    user_oid = parse_object_id(payload["sub"], "user_id")
    user = await db[USERS_COLLECTION].find_one({"_id": user_oid})
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    if not user.get("first_login"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Password already changed",
        )

    if not validate_password_strength(request_data.new_password):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                "Password must be at least 8 characters with uppercase, "
                "lowercase, digit, and special character"
            ),
        )

    await db[USERS_COLLECTION].update_one(
        {"_id": user_oid},
        {
            "$set": {
                "hashed_password": hash_password(request_data.new_password),
                "first_login": False,
                "updated_at": datetime.utcnow(),
            }
        },
    )

    await otp_service.send_otp(db, user)
    await log_audit(
        db,
        user_id=user_oid,
        action="FIRST_LOGIN_PASSWORD_CHANGED",
        resource="users",
        request=request,
    )
    return MessageResponse(
        message="Password changed successfully. An OTP has been sent to your email for verification."
    )


# ---------------------------------------------------------------------------
# Profile
# ---------------------------------------------------------------------------

@router.get("/me", response_model=UserResponse, summary="Get current user profile")
async def get_current_user(
    payload: dict = Depends(get_current_user_payload),
    db: AsyncDatabase = Depends(get_db),
):
    """Return the currently authenticated user's profile."""
    user_oid = parse_object_id(payload["sub"], "user_id")
    user = await db[USERS_COLLECTION].find_one({"_id": user_oid})
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    return UserResponse(
        id=str(user["_id"]),
        full_name=user["full_name"],
        email=user["email"],
        phone=user.get("phone"),
        role=user.get("role", "unknown"),
        is_active=bool(user.get("is_active", True)),
        is_verified=bool(user.get("is_verified", False)),
        created_at=user["created_at"],
    )


# ---------------------------------------------------------------------------
# Notifications
# ---------------------------------------------------------------------------

@router.get("/notifications", response_model=List[NotificationResponse], summary="Get user notifications")
async def get_notifications(
    payload: dict = Depends(get_current_user_payload),
    db: AsyncDatabase = Depends(get_db),
):
    """Return all notifications for the authenticated user."""
    user_oid = parse_object_id(payload["sub"], "user_id")
    cursor = (
        db[NOTIFICATIONS_COLLECTION]
        .find({"user_id": user_oid})
        .sort("created_at", DESCENDING)
        .limit(50)
    )
    notifications = await cursor.to_list(length=50)
    return [
        NotificationResponse(
            id=str(n["_id"]),
            title=n["title"],
            message=n["message"],
            is_read=bool(n.get("is_read", False)),
            notification_type=n.get("notification_type", "INFO"),
            created_at=n["created_at"],
        )
        for n in notifications
    ]


@router.post("/notifications/{notification_id}/read", response_model=MessageResponse)
async def mark_notification_read(
    notification_id: str,
    payload: dict = Depends(get_current_user_payload),
    db: AsyncDatabase = Depends(get_db),
):
    """Mark a notification as read."""
    user_oid = parse_object_id(payload["sub"], "user_id")
    notif_oid = parse_object_id(notification_id, "notification_id")
    result = await db[NOTIFICATIONS_COLLECTION].update_one(
        {"_id": notif_oid, "user_id": user_oid},
        {"$set": {"is_read": True}},
    )
    if result.matched_count == 0:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Notification not found",
        )
    return MessageResponse(message="Notification marked as read")


# ---------------------------------------------------------------------------
# Contact API
# ---------------------------------------------------------------------------

@router.post("/contact", response_model=MessageResponse, summary="Submit a contact message")
async def submit_contact_message(
    request_data: ContactMessageRequest,
    db: AsyncDatabase = Depends(get_db),
):
    """Save a new contact message to MongoDB and notify admins."""
    text = f"{request_data.subject} {request_data.message}".lower()
    priority = "Medium"
    if any(w in text for w in ("urgent", "emergency", "escalate", "reject", "critical", "immediately")):
        priority = "High"
    elif any(w in text for w in ("feedback", "suggestion", "idea")):
        priority = "Low"

    category = "General Enquiry"
    if any(w in text for w in ("claim", "reimbursement", "hospital", "bill")):
        category = "Claim Support"
    elif any(w in text for w in ("policy", "premium", "coverage")):
        category = "Policy Query"
    elif any(w in text for w in ("error", "bug", "login", "password", "technical", "website", "app")):
        category = "Technical Support"
    elif any(w in text for w in ("partner", "partnership", "collaborate", "vendor")):
        category = "Partnership"
    elif any(w in text for w in ("feedback", "suggestion", "improve")):
        category = "Feedback"

    msg_doc = build_contact_message_doc(
        full_name=request_data.full_name,
        email=request_data.email,
        subject=request_data.subject,
        message=request_data.message,
        priority=priority,
        category=category,
    )
    await db[CONTACT_MESSAGES_COLLECTION].insert_one(msg_doc)

    admins = await db[USERS_COLLECTION].find({"role": "admin"}).to_list(length=100)
    if admins:
        notif_docs = [
            build_notification_doc(
                user_id=admin["_id"],
                title="New Contact Message Received",
                message=(
                    f"A new message was received from {request_data.full_name} "
                    f"regarding '{request_data.subject}'."
                ),
                notification_type="INFO",
            )
            for admin in admins
        ]
        await db[NOTIFICATIONS_COLLECTION].insert_many(notif_docs)

    return MessageResponse(
        message="Your message has been sent successfully. We will get back to you soon!"
    )
