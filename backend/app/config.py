from functools import lru_cache
from typing import Any
from pydantic import AliasChoices, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

INSECURE_DEFAULT_SECRET_KEY = "change-this-secret-key-in-production-please"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
        populate_by_name=True,
    )

    app_env: str = "development"
    database_url: str = "postgresql://b2b2h_user:password@localhost:5432/b2b2h_db"
    secret_key: str = Field(
        default=INSECURE_DEFAULT_SECRET_KEY,
        validation_alias=AliasChoices("SECRET_KEY", "JWT_SECRET_KEY"),
    )
    algorithm: str = "HS256"
    access_token_expire_minutes: int = 1440

    github_api_url: str = "https://api.github.com"
    github_token: str = ""

    allowed_origins: str = "http://localhost:5173,http://127.0.0.1:5173,http://localhost:3000,https://b2-b2-h.vercel.app,https://b-2-b2-h.vercel.app"
    app_name: str = "B2B2H"
    debug: bool = False

    # Email / SMTP Configuration
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_tls: bool = True
    smtp_ssl: bool = False
    emails_from_email: str = ""
    emails_from_name: str = "B2B2H"
    frontend_url: str = "https://b2-b2-h.vercel.app"
    password_reset_token_expire_minutes: int = 30
    password_reset_cooldown_seconds: int = 60
    enable_demo_reset: bool = True
    demo_reset_cooldown_seconds: int = 10

    @field_validator("database_url", mode="before")
    @classmethod
    def normalize_database_url(cls, value: Any) -> Any:
        if not isinstance(value, str):
            return value
        url = value.strip()
        if url.startswith("postgres://"):
            return "postgresql+psycopg2://" + url[len("postgres://"):]
        if url.startswith("postgresql://"):
            return "postgresql+psycopg2://" + url[len("postgresql://"):]
        return url

    @model_validator(mode="after")
    def validate_production_config(self) -> "Settings":
        if self.app_env.strip().lower() == "production":
            key = (self.secret_key or "").strip()
            if (
                not key
                or key == INSECURE_DEFAULT_SECRET_KEY
                or key.lower().startswith("change-this")
                or len(key) < 32
            ):
                raise ValueError(
                    "Production security validation failed: SECRET_KEY (or JWT_SECRET_KEY) "
                    "must be set to a strong non-default value of at least 32 characters when APP_ENV=production."
                )

            missing = []
            if not self.smtp_host or not self.smtp_host.strip():
                missing.append("SMTP_HOST")
            if not self.smtp_port:
                missing.append("SMTP_PORT")
            if not self.emails_from_email or not self.emails_from_email.strip():
                missing.append("EMAILS_FROM_EMAIL")
            if missing:
                raise ValueError(
                    f"Production email configuration validation failed: missing {', '.join(missing)}. "
                    "Valid SMTP configuration is mandatory when APP_ENV=production."
                )
        return self

    @property
    def cors_origins(self) -> list[str]:
        return [o.strip() for o in self.allowed_origins.split(",") if o.strip()]


@lru_cache()
def get_settings() -> Settings:
    return Settings()


settings = get_settings()