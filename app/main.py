"""
NexClaim – Insurance Claim Pre-Assessment Agent.

Application entry point. Configures FastAPI app, MongoDB Atlas connection
lifecycle, index initialization, default admin/reviewer seed accounts, and routers.
"""

import logging
import os
import sys
from contextlib import asynccontextmanager
from typing import AsyncGenerator

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import DuplicateKeyError

# Configure logging before anything else
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[
        logging.StreamHandler(sys.stdout),
    ],
)
logger = logging.getLogger(__name__)

from app.admin.backend.router import router as admin_router
from app.policyholder.backend.router import router as policyholder_router
from app.reviewer.backend.router import router as reviewer_router
from app.shared.backend.config import settings
from app.shared.backend.database import close_mongo, init_mongo
from app.shared.backend.models import USERS_COLLECTION, build_user_doc
from app.shared.backend.router import router as auth_router
from app.shared.backend.security import hash_password

UPLOAD_DIRS = [
    "app/uploads/claims",
    "app/uploads/medical_documents",
    "app/uploads/policy_repository",
]


def _ensure_upload_directories() -> None:
    """Create required upload directories if they do not exist."""
    for directory in UPLOAD_DIRS:
        os.makedirs(directory, exist_ok=True)
    logger.info("Upload directories ready")


async def _seed_default_accounts(db: AsyncDatabase) -> None:
    """Seed default admin and reviewer accounts if configured and absent."""
    if settings.ADMIN_EMAIL and settings.ADMIN_PASSWORD:
        admin_email = settings.ADMIN_EMAIL.strip().lower()
        existing = await db[USERS_COLLECTION].find_one({"email": admin_email})
        if not existing:
            admin_doc = build_user_doc(
                full_name=settings.ADMIN_NAME,
                email=admin_email,
                hashed_password=hash_password(settings.ADMIN_PASSWORD),
                role="admin",
                is_active=True,
                is_verified=True,
                first_login=False,
            )
            try:
                await db[USERS_COLLECTION].insert_one(admin_doc)
                logger.info("Default admin account seeded")
            except DuplicateKeyError:
                pass

    if settings.REVIEWER_EMAIL and settings.REVIEWER_PASSWORD:
        reviewer_email = settings.REVIEWER_EMAIL.strip().lower()
        existing = await db[USERS_COLLECTION].find_one({"email": reviewer_email})
        if not existing:
            reviewer_doc = build_user_doc(
                full_name=settings.REVIEWER_NAME,
                email=reviewer_email,
                hashed_password=hash_password(settings.REVIEWER_PASSWORD),
                role="reviewer",
                is_active=True,
                is_verified=True,
                first_login=False,
                reviewer_profile={
                    "employee_id": "EMP001",
                    "department": "Claims Review",
                    "is_active": True,
                },
            )
            try:
                await db[USERS_COLLECTION].insert_one(reviewer_doc)
                logger.info("Default reviewer account seeded")
            except DuplicateKeyError:
                pass


# ---------------------------------------------------------------------------
# Application lifespan
# ---------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator:
    """Application startup and shutdown lifecycle manager."""
    logger.info("Starting NexClaim v%s...", settings.APP_VERSION)
    _ensure_upload_directories()
    db = await init_mongo()
    await _seed_default_accounts(db)
    logger.info("NexClaim is ready. Visit http://localhost:8000")
    yield
    await close_mongo()
    logger.info("NexClaim shutting down")


# ---------------------------------------------------------------------------
# FastAPI app
# ---------------------------------------------------------------------------

app = FastAPI(
    title="NexClaim API",
    description="Insurance Claim Pre-Assessment Agent API",
    version=settings.APP_VERSION,
    lifespan=lifespan,
    docs_url="/api/docs",
    redoc_url="/api/redoc",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ---------------------------------------------------------------------------
# Routers
# ---------------------------------------------------------------------------

app.include_router(auth_router)
app.include_router(policyholder_router)
app.include_router(reviewer_router)
app.include_router(admin_router)

# ---------------------------------------------------------------------------
# Static files & frontend routing
# ---------------------------------------------------------------------------

STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
if os.path.isdir(STATIC_DIR):
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

FRONTEND_ROOT = os.path.dirname(__file__)


@app.get("/", include_in_schema=False)
async def serve_landing():
    """Serve the landing page."""
    landing_path = os.path.join(FRONTEND_ROOT, "shared", "frontend", "index.html")
    if os.path.isfile(landing_path):
        return FileResponse(landing_path)
    return {"message": "Landing page not found."}


@app.get("/favicon.ico", include_in_schema=False)
async def serve_favicon():
    """Dummy favicon to prevent 404 errors."""
    return Response(status_code=204)


@app.get("/partner", include_in_schema=False)
async def serve_partner():
    """Serve the partner page."""
    partner_path = os.path.join(FRONTEND_ROOT, "shared", "frontend", "partner.html")
    if os.path.isfile(partner_path):
        return FileResponse(partner_path)
    return {"message": "Partner page not found."}


@app.get("/about", include_in_schema=False)
async def serve_about():
    """Serve the about page."""
    path = os.path.join(FRONTEND_ROOT, "shared", "frontend", "about.html")
    if os.path.isfile(path):
        return FileResponse(path)
    return {"message": "About page not found."}


@app.get("/help", include_in_schema=False)
async def serve_help():
    """Serve the help page."""
    path = os.path.join(FRONTEND_ROOT, "shared", "frontend", "help.html")
    if os.path.isfile(path):
        return FileResponse(path)
    return {"message": "Help page not found."}


@app.get("/contact", include_in_schema=False)
async def serve_contact():
    """Serve the contact page."""
    path = os.path.join(FRONTEND_ROOT, "shared", "frontend", "contact.html")
    if os.path.isfile(path):
        return FileResponse(path)
    return {"message": "Contact page not found."}


@app.get("/policyholder", include_in_schema=False)
async def serve_policyholder_dashboard():
    """Serve the policyholder dashboard."""
    return FileResponse(
        os.path.join(FRONTEND_ROOT, "policyholder", "frontend", "dashboard.html")
    )


@app.get("/reviewer", include_in_schema=False)
async def serve_reviewer_dashboard():
    """Serve the reviewer dashboard."""
    return FileResponse(
        os.path.join(FRONTEND_ROOT, "reviewer", "frontend", "dashboard.html")
    )


@app.get("/admin", include_in_schema=False)
async def serve_admin_dashboard():
    """Serve the admin dashboard."""
    return FileResponse(
        os.path.join(FRONTEND_ROOT, "admin", "frontend", "dashboard.html")
    )


@app.get("/health", tags=["System"])
async def health_check():
    """Application health check endpoint."""
    return {
        "status": "healthy",
        "version": settings.APP_VERSION,
        "app": settings.APP_NAME,
    }
