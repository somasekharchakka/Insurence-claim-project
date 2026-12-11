"""
NexClaim Notification Service.

Creates in-app notifications in MongoDB and triggers email alerts
for claim lifecycle events.
"""

import logging
from typing import Any, Dict, Optional, Union

from bson import ObjectId
from pymongo.asynchronous.database import AsyncDatabase

from app.shared.backend.email_service import email_service
from app.shared.backend.models import (
    NOTIFICATIONS_COLLECTION,
    build_notification_doc,
)

logger = logging.getLogger(__name__)


class NotificationService:
    """Creates MongoDB notifications and sends email alerts on claim events."""

    async def notify_claim_status(
        self,
        db: AsyncDatabase,
        user: Dict[str, Any],
        claim_id: Union[str, ObjectId],
        status: str,
        message: str,
        reviewer_comments: Optional[str] = None,
        notification_type: str = "INFO",
    ) -> None:
        """Create an in-app notification and send a status email."""
        claim_id_str = str(claim_id)
        await self._create_notification(
            db=db,
            user_id=user["_id"],
            title=f"Claim #{claim_id_str} Status Update: {status.replace('_', ' ')}",
            message=message,
            notification_type=notification_type,
        )
        email_service.send_claim_status_email(
            to_email=user["email"],
            full_name=user["full_name"],
            claim_id=claim_id_str,
            status=status,
            message=message,
            reviewer_comments=reviewer_comments,
        )

    async def notify_reviewer(
        self,
        db: AsyncDatabase,
        reviewer_user: Dict[str, Any],
        claim_id: Union[str, ObjectId],
        action: str,
    ) -> None:
        """Notify a reviewer about a new claim or escalation."""
        claim_id_str = str(claim_id)
        await self._create_notification(
            db=db,
            user_id=reviewer_user["_id"],
            title=f"Action Required: Claim #{claim_id_str}",
            message=action,
            notification_type="WARNING",
        )
        email_service.send_reviewer_notification_email(
            to_email=reviewer_user["email"],
            reviewer_name=reviewer_user["full_name"],
            claim_id=claim_id_str,
            action=action,
        )

    async def notify_admin(
        self,
        db: AsyncDatabase,
        admin_user: Dict[str, Any],
        claim_id: Union[str, ObjectId],
        message: str,
    ) -> None:
        """Notify admin about an escalated claim."""
        claim_id_str = str(claim_id)
        await self._create_notification(
            db=db,
            user_id=admin_user["_id"],
            title=f"Escalated Claim #{claim_id_str} Requires Review",
            message=message,
            notification_type="WARNING",
        )

    @staticmethod
    async def _create_notification(
        db: AsyncDatabase,
        user_id: ObjectId,
        title: str,
        message: str,
        notification_type: str = "INFO",
    ) -> None:
        """Insert a notification document into MongoDB."""
        doc = build_notification_doc(
            user_id=user_id,
            title=title,
            message=message,
            notification_type=notification_type,
        )
        await db[NOTIFICATIONS_COLLECTION].insert_one(doc)
        logger.info("Notification created for user_id=%s: %s", user_id, title)


notification_service = NotificationService()
