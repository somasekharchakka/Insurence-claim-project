"""
NexClaim Application Configuration.

Loads settings from .env file using pydantic-settings.
All sensitive values must be provided via environment variables.
"""

from functools import lru_cache
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    """Application-wide settings loaded from environment variables."""

    # Application
    APP_NAME: str = "NexClaim"
    APP_VERSION: str = "1.0.0"
    DEBUG: bool = False
    CORS_ORIGINS: str = "http://localhost:8000,http://127.0.0.1:8000"

    # MongoDB Atlas (must be provided via .env / environment variables)
    MONGODB_URI: str = ""
    MONGODB_DATABASE: str = "NexClaim"

    # JWT
    SECRET_KEY: str = ""
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60

    # Email / SMTP
    SMTP_HOST: str = "smtp.gmail.com"
    SMTP_PORT: int = 465
    SMTP_USER: str = ""
    SMTP_PASSWORD: str = ""
    FROM_EMAIL: str = ""
    FROM_NAME: str = "NexClaim"

    # File Upload
    MAX_FILE_SIZE_MB: int = 10
    ALLOWED_EXTENSIONS: str = "pdf,jpg,jpeg,png,tiff"
    CLOUDINARY_URL: str = ""

    # OTP & CAPTCHA
    OTP_EXPIRE_MINUTES: int = 10
    CAPTCHA_EXPIRE_MINUTES: int = 10

    # Seed accounts (override in .env)
    ADMIN_EMAIL: str = ""
    ADMIN_PASSWORD: str = ""
    ADMIN_NAME: str = "System Administrator"
    REVIEWER_EMAIL: str = ""
    REVIEWER_PASSWORD: str = ""
    REVIEWER_NAME: str = "Default Reviewer"

    @property
    def allowed_extensions_list(self) -> list[str]:
        """Return allowed file extensions as a list."""
        return [ext.strip().lower() for ext in self.ALLOWED_EXTENSIONS.split(",")]

    @property
    def max_file_size_bytes(self) -> int:
        """Return max file size in bytes."""
        return self.MAX_FILE_SIZE_MB * 1024 * 1024

    @property
    def cors_origins_list(self) -> list[str]:
        """Return configured CORS origins as a list."""
        return [origin.strip() for origin in self.CORS_ORIGINS.split(",") if origin.strip()]

    class Config:
        env_file = ".env"
        env_file_encoding = "utf-8"
        case_sensitive = True
        extra = "ignore"


@lru_cache()
def get_settings() -> Settings:
    """Return cached application settings."""
    return Settings()


settings = get_settings()
