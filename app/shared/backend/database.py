"""
NexClaim Centralized MongoDB Atlas Database Module.

Uses PyMongo's official asynchronous API (AsyncMongoClient) for all FastAPI
endpoints and services, with startup/shutdown lifecycle management and safe
index initialization.
"""

import logging
from typing import Optional

from pymongo import ASCENDING, DESCENDING, AsyncMongoClient
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import PyMongoError

from app.shared.backend.config import settings
from app.shared.backend.models import (
    AUDIT_LOGS_COLLECTION,
    CAPTCHAS_COLLECTION,
    CLAIMS_COLLECTION,
    NOTIFICATIONS_COLLECTION,
    POLICIES_COLLECTION,
    REVOKED_TOKENS_COLLECTION,
    USERS_COLLECTION,
)

logger = logging.getLogger(__name__)

_client: Optional[AsyncMongoClient] = None
_database: Optional[AsyncDatabase] = None


def _validate_mongo_uri() -> str:
    """Validate that MONGODB_URI is configured and does not contain placeholder text."""
    uri = (settings.MONGODB_URI or "").strip()
    if not uri:
        raise RuntimeError(
            "MONGODB_URI is not configured. Set MONGODB_URI in your .env file."
        )
    if "YOUR_NEW_PASSWORD" in uri:
        raise RuntimeError(
            "MONGODB_URI still contains the 'YOUR_NEW_PASSWORD' placeholder. "
            "Replace it with your MongoDB Atlas password in .env."
        )
    return uri


async def init_mongo(
    uri: Optional[str] = None,
    db_name: Optional[str] = None,
    create_indexes: bool = True,
) -> AsyncDatabase:
    """Initialize the shared AsyncMongoClient, verify connectivity, and ensure indexes."""
    global _client, _database

    mongo_uri = uri or _validate_mongo_uri()
    database_name = db_name or settings.MONGODB_DATABASE

    if _client is not None:
        await close_mongo()

    _client = AsyncMongoClient(
        mongo_uri,
        serverSelectionTimeoutMS=10000,
    )
    _database = _client[database_name]

    await _database.command("ping")
    logger.info("Connected to MongoDB database: %s", database_name)

    if create_indexes:
        await ensure_indexes(_database)

    return _database


async def close_mongo() -> None:
    """Close the shared AsyncMongoClient connection pool."""
    global _client, _database
    if _client is not None:
        await _client.aclose()
        logger.info("MongoDB connection closed")
    _client = None
    _database = None


def get_database() -> AsyncDatabase:
    """Return the active AsyncDatabase instance."""
    if _database is None:
        raise RuntimeError(
            "MongoDB is not initialized. Ensure init_mongo() ran during app startup."
        )
    return _database


async def get_db() -> AsyncDatabase:
    """FastAPI dependency returning the centralized AsyncDatabase handle."""
    if _database is None:
        await init_mongo()
    return get_database()


async def _ensure_unique_index(
    db: AsyncDatabase,
    collection_name: str,
    field_name: str,
    sparse: bool = False,
) -> None:
    """
    Create a unique index only after checking existing data for duplicates.

    Prevents silent failures or partial writes if existing records violate
    uniqueness constraints.
    """
    collection = db[collection_name]
    existing_indexes = await collection.index_information()
    for idx_info in existing_indexes.values():
        keys = idx_info.get("key", [])
        if keys == [(field_name, ASCENDING)] and idx_info.get("unique"):
            return

    pipeline = []
    if sparse:
        pipeline.append({"$match": {field_name: {"$ne": None}}})
    pipeline.extend(
        [
            {"$group": {"_id": f"${field_name}", "count": {"$sum": 1}}},
            {"$match": {"count": {"$gt": 1}}},
            {"$limit": 5},
        ]
    )
    cursor = await collection.aggregate(pipeline)
    duplicates = [doc["_id"] async for doc in cursor]
    if duplicates:
        raise RuntimeError(
            f"Cannot create unique index on {collection_name}.{field_name}; "
            f"duplicate values detected: {duplicates}"
        )

    await collection.create_index(
        [(field_name, ASCENDING)],
        unique=True,
        sparse=sparse,
        name=f"uniq_{collection_name}_{field_name}",
    )


async def ensure_indexes(db: AsyncDatabase) -> None:
    """Create all required unique, lookup, and TTL indexes across collections."""
    try:
        # Unique indexes (checked for duplicates first)
        await _ensure_unique_index(db, USERS_COLLECTION, "email")
        await _ensure_unique_index(db, POLICIES_COLLECTION, "policy_number")
        await _ensure_unique_index(db, CLAIMS_COLLECTION, "claim_number", sparse=True)
        await _ensure_unique_index(db, REVOKED_TOKENS_COLLECTION, "jti")

        # Lookup indexes
        await db[CLAIMS_COLLECTION].create_index(
            [("policyholder_user_id", ASCENDING)],
            name="idx_claims_policyholder_user_id",
        )
        await db[NOTIFICATIONS_COLLECTION].create_index(
            [("user_id", ASCENDING)],
            name="idx_notifications_user_id",
        )
        await db[AUDIT_LOGS_COLLECTION].create_index(
            [("user_id", ASCENDING)],
            name="idx_audit_logs_user_id",
        )
        await db[AUDIT_LOGS_COLLECTION].create_index(
            [("created_at", DESCENDING)],
            name="idx_audit_logs_created_at",
        )

        # TTL indexes
        await db[CAPTCHAS_COLLECTION].create_index(
            [("expires_at", ASCENDING)],
            expireAfterSeconds=0,
            name="ttl_captchas_expires_at",
        )
        await db[REVOKED_TOKENS_COLLECTION].create_index(
            [("expires_at", ASCENDING)],
            expireAfterSeconds=0,
            name="ttl_revoked_tokens_expires_at",
        )
        logger.info("MongoDB indexes verified/created")
    except PyMongoError as exc:
        logger.error("Failed to create MongoDB indexes: %s", exc)
        raise
