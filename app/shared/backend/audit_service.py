"""
NexClaim Audit Logging Service.

Records security and business audit events in the `audit_logs` MongoDB collection.
"""

import logging
from typing import Any, Dict, Optional

from bson import ObjectId
from fastapi import Request
from pymongo.asynchronous.database import AsyncDatabase

from app.shared.backend.models import (
    AUDIT_LOGS_COLLECTION,
    build_audit_log_doc,
)

logger = logging.getLogger(__name__)


async def log_audit(
    db: AsyncDatabase,
    *,
    user_id: Optional[ObjectId],
    action: str,
    resource: str,
    details: Optional[Dict[str, Any]] = None,
    request: Optional[Request] = None,
) -> None:
    """Insert an audit log entry without failing the parent request on error."""
    ip_address = request.client.host if (request and request.client) else None
    doc = build_audit_log_doc(
        user_id=user_id,
        action=action,
        resource=resource,
        details=details,
        ip_address=ip_address,
    )
    try:
        await db[AUDIT_LOGS_COLLECTION].insert_one(doc)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to write audit log (%s): %s", action, exc)
