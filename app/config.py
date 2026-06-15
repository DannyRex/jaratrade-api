"""Runtime configuration via environment variables."""
from __future__ import annotations

from functools import lru_cache
from typing import List

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", case_sensitive=False, extra="ignore")

    # General
    app_name: str = "Jaratrade API"
    environment: str = Field(default="development")
    debug: bool = Field(default=True)

    # Database
    database_url: str = Field(default="sqlite:///./jaratrade.db")

    # JWT
    jwt_secret: str = Field(default="dev-secret-change-me-in-production-please-change-this")
    jwt_algorithm: str = "HS256"
    jwt_access_ttl_minutes: int = 60 * 24 * 7  # 7 days

    # Fernet (used for legacy-compatible encrypted-id helpers - optional)
    fernet_key: str = Field(default="")

    # CORS
    cors_origins: List[str] = Field(default_factory=lambda: [
        "http://localhost:3000",
        "http://localhost:3030",
        "https://jaratrade.com",
    ])
    # Optional regex matched against the request `Origin` header. Used for
    # Vercel preview deployments whose subdomains change per build (e.g.
    # `^https://jaratrade-v2-.*\.vercel\.app$`). Leave empty in production -
    # exact-match cors_origins is stricter and avoids accidental wildcard
    # exposure. Set to a sensible pattern on dev/staging only.
    cors_origin_regex: str = Field(default="")

    # Cloudinary
    cloudinary_cloud_name: str = Field(default="")
    cloudinary_api_key: str = Field(default="")
    cloudinary_api_secret: str = Field(default="")

    # Flutterwave
    flw_public_key: str = Field(default="")
    flw_secret_key: str = Field(default="")
    flw_encrypt_key: str = Field(default="")
    flw_commission_subaccount_id: str = Field(default="")
    # Shared secret echoed back in the `verif-hash` header on every webhook.
    # Set to the same string you put in Flutterwave's dashboard under
    # Settings -> Webhooks. Leave empty in dev to disable signature checks.
    flw_webhook_secret: str = Field(default="")
    # Currency to denominate the FLW charge in. Leave empty to charge in the
    # order's native currency (NGN). Set to "GBP" to convert and charge in
    # GBP - UK-issuing banks frequently reject NGN charges as exotic-
    # currency / high-risk, but accept the same merchant in GBP. Seller's
    # NGN subaccount still receives NGN at FLW's settlement rate; only the
    # buyer-facing charge currency changes.
    flw_charge_currency: str = Field(default="")
    # Percentage buffer added to the FX-converted amount so settlement-time
    # rate drift can't leave the seller short. 1% is conservative; raise to
    # 2-3% in volatile FX windows.
    flw_charge_currency_buffer_pct: float = Field(default=1.0)

    # Email (transactional). Not required for dev.
    smtp_host: str = Field(default="")
    smtp_port: int = Field(default=587)
    smtp_user: str = Field(default="")
    smtp_password: str = Field(default="")
    smtp_from: str = Field(default="no-reply@jaratrade.com")

    # Public site (used in email links etc.)
    site_url: str = Field(default="http://localhost:3030")

    # Platform fees
    free_commission_pct: float = Field(default=2.0)
    premium_commission_pct: float = Field(default=1.5)

    # Observability
    sentry_dsn: str = Field(default="")
    sentry_traces_sample_rate: float = Field(default=0.1)
    sentry_profiles_sample_rate: float = Field(default=0.0)
    otel_service_name: str = Field(default="jaratrade-api")
    otel_exporter_otlp_endpoint: str = Field(default="")
    # Comma-separated `key=value` pairs (e.g. `api-key=...`)
    otel_exporter_otlp_headers: str = Field(default="")
    # Set to true to force the dev console exporter even when an OTLP endpoint is configured
    otel_console_exporter: bool = Field(default=False)
    # Toggle for the FastAPI OpenTelemetry instrumentation specifically. The
    # ASGI wrapper this instrumentor installs has interfered with Starlette's
    # CORS-preflight short-circuit in the past (preflight OPTIONS got
    # 500-ed and the browser blocked every cross-origin request from the
    # frontend). Leave true in prod where traces are useful; set false on
    # any environment hitting that bug until the upstream pin is sorted.
    otel_instrument_fastapi: bool = Field(default=True)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
