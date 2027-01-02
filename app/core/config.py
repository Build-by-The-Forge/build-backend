import ipaddress
import os
import secrets
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, ValidationInfo, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.learning_memory_gate import memory_allowed

# Environments where a missing or weak signing key must stop startup.
STRICT_ENVIRONMENTS = frozenset({"staging", "production"})
MIN_JWT_SECRET_BYTES = 32
MIN_SERVICE_SECRET_BYTES = 32
DEVELOPMENT_AI_SERVICE_URL = "http://localhost:8001"
# Values that have appeared in either repository or in the M3 design's test
# vectors. None of them may sign service requests in staging/production.
KNOWN_DEVELOPMENT_SERVICE_SECRETS = frozenset(
    {
        "dev-secret",
        "build-internal-service-secret",
        "build-ai-dev-secret-key",
        "build-ai-dev-webhook-secret",
        "test-only-backend-to-ai-secret-0123456789abcdef",
        "test-only-ai-to-backend-secret-fedcba9876543210",
    }
)


class Settings(BaseSettings):
    app_environment: str = Field(default="development")
    postgres_url: str = Field(default_factory=lambda: os.getenv("POSTGRES_URL", ""))
    redis_url: str = Field(default="redis://localhost:6379/0")
    debug: bool = Field(default=False)
    request_timeout_seconds: int = Field(default=30)

    # AI Service Settings
    # Required outside development/testing, where it defaults to localhost.
    ai_service_url: str = Field(default="")
    # BUILD Service Signature v1: one secret per direction, each with an
    # optional previous secret accepted (never used to sign) during rotation.
    # No defaults: required in staging/production, random per process in
    # testing, absent in development unless set.
    backend_to_ai_secret: str | None = Field(default=None)
    backend_to_ai_secret_previous: str | None = Field(default=None)
    ai_to_backend_secret: str | None = Field(default=None)
    ai_to_backend_secret_previous: str | None = Field(default=None)
    # Connect/read timeout (seconds) of the Redis replay store that guards
    # signed AI-service callbacks. A timeout fails closed (503); it never
    # admits the request. Default 0.5; allowed 0.05-5.0. Raise it only on
    # measured evidence from the deployment (see M3-08 follow-up report).
    service_replay_timeout_seconds: float = Field(default=0.5, ge=0.05, le=5.0)
    ai_service_timeout_seconds: int = Field(default=60)
    ai_service_max_retries: int = Field(default=3)
    # The stateless AI Tutor route (M3-F, R1). Off by default: it is enabled
    # per environment (AI_TUTOR_ENABLED) once the provider, the budgets and the
    # entitlement for the audience are approved. While off, the route answers
    # as if it did not exist, after the caller's authentication.
    ai_tutor_enabled: bool = Field(default=False)

    # P3-6 worker loops. Dispatch is bounded to ten seconds by the gateway;
    # these limits guard the database row lock and process shutdown as well.
    worker_dispatch_interval_seconds: int = Field(default=2, ge=1, le=300)
    worker_dispatch_batch: int = Field(default=20, ge=1, le=1000)
    # Design §4: the job's row lock is held across one bounded dispatch call.
    worker_dispatch_timeout_seconds: int = Field(default=10, ge=1, le=30)
    worker_retry_interval_seconds: int = Field(default=10, ge=1, le=3600)
    worker_retry_batch: int = Field(default=50, ge=1, le=1000)
    worker_retry_base_seconds: int = Field(default=30, ge=1, le=3600)
    worker_retry_cap_seconds: int = Field(default=900, ge=1, le=86400)
    worker_recoverer_interval_seconds: int = Field(default=60, ge=1, le=3600)
    worker_recoverer_batch: int = Field(default=20, ge=1, le=1000)
    worker_stuck_processing_seconds: int = Field(default=600, ge=1, le=86400)
    worker_stuck_stage_seconds: int = Field(default=1800, ge=1, le=604800)
    worker_max_in_flight_seconds: int = Field(default=3600, ge=1, le=604800)
    worker_orphan_grace_seconds: int = Field(default=86400, ge=3600, le=31536000)
    worker_orphan_sweep_interval_seconds: int = Field(default=3600, ge=60, le=604800)
    worker_attempt_finalizer_interval_seconds: int = Field(default=30, ge=1, le=3600)
    worker_attempt_finalizer_batch: int = Field(default=100, ge=1, le=1000)
    # The scope-assignment dispatcher (M3-D PR 5): how often it runs, how many
    # rows a pass delivers, and the per-call bound while a row is locked.
    worker_scope_interval_seconds: int = Field(default=5, ge=1, le=3600)
    # The most documents one operator classification run may decide (M3-D PR 5).
    content_classification_max_per_run: int = Field(default=200, ge=1, le=1000)
    worker_scope_batch: int = Field(default=50, ge=1, le=1000)
    worker_scope_timeout_seconds: int = Field(default=10, ge=1, le=25)
    worker_shutdown_grace_seconds: int = Field(default=25, ge=1, le=120)

    # Access-token signing (HS256). The current key signs; the previous key,
    # if set, is still accepted for verification during a rotation.
    auth_jwt_secret: str | None = Field(default=None)
    auth_jwt_kid: str = Field(default="primary")
    auth_jwt_previous_secret: str | None = Field(default=None)
    auth_jwt_previous_kid: str | None = Field(default=None)
    auth_jwt_issuer: str = Field(default="build-backend")
    auth_jwt_audience: str = Field(default="build-api")
    auth_access_token_ttl_seconds: int = Field(default=900)
    # Registrations are normally completed only by the worker. Inline is for test suites
    # that have no worker, and it's refused wherever the timing could matter.
    registration_inline_for_tests: bool = Field(default=False)
    worker_registration_interval_seconds: int = Field(default=1, ge=1, le=60)
    # Absolute session lifetime: no refresh can extend a session past this.
    auth_session_absolute_ttl_seconds: int = Field(default=30 * 24 * 3600)
    # Idle lifetime of a refresh token; each rotation starts a new window.
    auth_refresh_idle_ttl_seconds: int = Field(default=14 * 24 * 3600)
    auth_password_reset_ttl_seconds: int = Field(default=3600)
    auth_email_verification_ttl_seconds: int = Field(default=24 * 3600)
    # What the auth rate limiter does when Redis is unreachable: "local" keeps
    # enforcing limits with per-process counters, "closed" refuses requests
    # with 503. There is deliberately no fail-open option.
    auth_rate_limit_failure_mode: Literal["local", "closed"] = Field(default="local")
    # Development only: also append outgoing email (with its one-time codes)
    # to this JSONL file. Ignored in staging/production.
    email_outbox_path: str | None = Field(default=None)
    # Learning memory, reads and writes (app/core/learning_memory_gate.py).
    # Refused at startup while the production gate is closed, except in
    # development and testing outside the production image.
    learning_memory_enabled: bool = Field(default=False)
    # Largest request body any route accepts (413 above it). JSON only today:
    # asset bytes never pass through the API.
    max_request_body_bytes: int = Field(default=1024 * 1024, ge=1024, le=100 * 1024 * 1024)
    # Browser origins allowed to call the API, comma separated. Empty means no
    # CORS headers at all, so browsers refuse cross-origin calls (M6).
    cors_allowed_origins: str = Field(default="")
    # Interactive docs and the OpenAPI document; off in staging/production
    # unless explicitly enabled.
    api_docs_enabled: bool | None = Field(default=None)
    # Reverse proxies (IPs or CIDRs, comma separated) whose X-Forwarded-For
    # is believed. Empty: the direct peer is the client (M6).
    trusted_proxies: str = Field(default="")

    # S3-compatible object storage for uploaded documents (Phase 3, D1).
    # Optional until the upload path uses it: nothing reads these yet, and
    # startup does not require them. The endpoint is empty for a provider's
    # default endpoint; SeaweedFS (local, CI) needs it and path addressing.
    # The secret is a SecretStr so it never appears in a settings repr or log.
    object_storage_endpoint_url: str = Field(default="")
    object_storage_region: str = Field(default="us-east-1")
    object_storage_bucket: str = Field(default="")
    object_storage_access_key_id: str | None = Field(default=None)
    object_storage_secret_access_key: SecretStr | None = Field(default=None)
    object_storage_addressing_style: Literal["path", "virtual"] = Field(default="path")
    object_storage_connect_timeout_seconds: float = Field(default=3.0, gt=0, le=30)
    object_storage_read_timeout_seconds: float = Field(default=30.0, gt=0, le=300)
    object_storage_max_attempts: int = Field(default=3, ge=1, le=10)
    # Document uploads (P3-1 PR 2, docs/p3-1-pr2-upload-design.md). The size
    # limit applies to the upload route only; every other route keeps
    # max_request_body_bytes. Out-of-range values fail validation at startup.
    max_upload_bytes: int = Field(default=25 * 1024 * 1024, ge=1024, le=100 * 1024 * 1024)
    # Student uploads (M3-D ruling 6): starting values, per student and tenant.
    content_student_uploads_per_day: int = Field(default=50, ge=1, le=1000)
    content_student_stored_bytes: int = Field(default=500 * 1024 * 1024, ge=1024, le=100 * 1024 * 1024 * 1024)
    # Per document: each retry costs another AI run.
    content_document_retries_per_day: int = Field(default=10, ge=1, le=100)
    # How long an upload holds its claim on a blob before the sweeper may take it.
    content_blob_claim_seconds: int = Field(default=3600, ge=60, le=86400)
    # Malware scanning (M3-D PR 6): the clamd the worker streams documents to.
    # Without one, documents stay quarantined: the scan fails closed.
    clamav_host: str | None = None
    clamav_port: int = Field(default=3310, ge=1, le=65535)
    scan_timeout_seconds: int = Field(default=30, ge=1, le=300)
    scan_lease_seconds: int = Field(default=120, ge=10, le=3600)
    scan_max_bytes: int = Field(default=25 * 1024 * 1024, ge=1024, le=200 * 1024 * 1024)
    worker_scan_interval_seconds: int = Field(default=2, ge=1, le=300)
    worker_scan_batch: int = Field(default=10, ge=1, le=200)
    upload_read_timeout_seconds: float = Field(default=60.0, gt=0, le=600)

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    @field_validator("app_environment")
    @classmethod
    def validate_environment(cls, value: str) -> str:
        allowed = {"development", "testing", "staging", "production"}
        if value not in allowed:
            raise ValueError(f"app_environment must be one of {sorted(allowed)}")
        return value

    @field_validator("request_timeout_seconds")
    @classmethod
    def validate_timeout(cls, value: int, info: ValidationInfo) -> int:
        if value <= 0:
            raise ValueError("request_timeout_seconds must be greater than 0")
        return value

    @field_validator("ai_service_timeout_seconds")
    @classmethod
    def validate_ai_timeout(cls, value: int, info: ValidationInfo) -> int:
        if value <= 0:
            raise ValueError("ai_service_timeout_seconds must be greater than 0")
        return value

    @model_validator(mode="after")
    def validate_jwt_signing_keys(self) -> "Settings":
        if self.worker_retry_cap_seconds < self.worker_retry_base_seconds:
            raise ValueError("WORKER_RETRY_CAP_SECONDS must be at least WORKER_RETRY_BASE_SECONDS")
        if not self.auth_jwt_secret:
            if self.app_environment in STRICT_ENVIRONMENTS:
                raise ValueError(f"AUTH_JWT_SECRET is required when app_environment is {self.app_environment!r}")
            # No usable default may live in the repository: development and
            # tests get a random per-process key instead.
            self.auth_jwt_secret = secrets.token_urlsafe(48)

        for name, secret in (
            ("AUTH_JWT_SECRET", self.auth_jwt_secret),
            ("AUTH_JWT_PREVIOUS_SECRET", self.auth_jwt_previous_secret),
        ):
            if secret is not None and len(secret.encode("utf-8")) < MIN_JWT_SECRET_BYTES:
                raise ValueError(f"{name} must be at least {MIN_JWT_SECRET_BYTES} bytes")

        if self.auth_jwt_previous_secret is not None:
            if not self.auth_jwt_previous_kid:
                raise ValueError("AUTH_JWT_PREVIOUS_KID is required with AUTH_JWT_PREVIOUS_SECRET")
            if self.auth_jwt_previous_kid == self.auth_jwt_kid:
                raise ValueError("AUTH_JWT_PREVIOUS_KID must differ from AUTH_JWT_KID")

        if self.auth_access_token_ttl_seconds <= 0:
            raise ValueError("auth_access_token_ttl_seconds must be greater than 0")
        if self.auth_session_absolute_ttl_seconds <= 0:
            raise ValueError("auth_session_absolute_ttl_seconds must be greater than 0")
        if self.auth_refresh_idle_ttl_seconds <= 0:
            raise ValueError("auth_refresh_idle_ttl_seconds must be greater than 0")
        if self.auth_password_reset_ttl_seconds <= 0:
            raise ValueError("auth_password_reset_ttl_seconds must be greater than 0")
        if self.auth_email_verification_ttl_seconds <= 0:
            raise ValueError("auth_email_verification_ttl_seconds must be greater than 0")
        return self

    @model_validator(mode="after")
    def validate_learning_memory(self) -> "Settings":
        if self.learning_memory_enabled and not self.learning_memory_allowed:
            raise ValueError(
                "LEARNING_MEMORY_ENABLED is refused while the learning-memory production "
                f"gate is closed (app_environment is {self.app_environment!r})"
            )
        return self

    @model_validator(mode="after")
    def validate_service_boundary(self) -> "Settings":
        strict = self.app_environment in STRICT_ENVIRONMENTS
        if strict and self.registration_inline_for_tests:
            raise ValueError(f"REGISTRATION_INLINE_FOR_TESTS must be off when app_environment is {self.app_environment}")
        if not self.ai_service_url:
            if strict:
                raise ValueError(f"AI_SERVICE_URL is required when app_environment is {self.app_environment!r}")
            self.ai_service_url = DEVELOPMENT_AI_SERVICE_URL
        parts = urlsplit(self.ai_service_url)
        # Requests are signed, and since M3-D so are responses that carry
        # generated or retrieved content (boundary design A.6). Signing isn't
        # encryption, and other responses aren't signed, so outside development
        # the boundary must still run over TLS (ruling E.4).
        allowed = {"https"} if strict else {"http", "https"}
        if parts.scheme not in allowed or not parts.hostname:
            raise ValueError(f"AI_SERVICE_URL must be an absolute {' or '.join(sorted(allowed))} URL")
        if parts.username or parts.password or parts.query or parts.fragment:
            raise ValueError("AI_SERVICE_URL must not carry credentials, a query or a fragment")

        if self.app_environment == "testing":
            # Single-process tests sign and verify with the same settings.
            self.backend_to_ai_secret = self.backend_to_ai_secret or secrets.token_urlsafe(48)
            self.ai_to_backend_secret = self.ai_to_backend_secret or secrets.token_urlsafe(48)

        directions = {
            "BACKEND_TO_AI": (self.backend_to_ai_secret, self.backend_to_ai_secret_previous),
            "AI_TO_BACKEND": (self.ai_to_backend_secret, self.ai_to_backend_secret_previous),
        }
        for prefix, (current, previous) in directions.items():
            if current is None and strict:
                raise ValueError(f"{prefix}_SECRET is required when app_environment is {self.app_environment!r}")
            if previous is not None and current is None:
                raise ValueError(f"{prefix}_SECRET_PREVIOUS requires {prefix}_SECRET")
            for name, value in (
                (f"{prefix}_SECRET", current),
                (f"{prefix}_SECRET_PREVIOUS", previous),
            ):
                if value is None:
                    continue
                if len(value.encode("utf-8")) < MIN_SERVICE_SECRET_BYTES:
                    raise ValueError(f"{name} must be at least {MIN_SERVICE_SECRET_BYTES} bytes")
                if strict and value in KNOWN_DEVELOPMENT_SERVICE_SECRETS:
                    raise ValueError(f"{name} is a known development value")

        # The directions never share a secret, including across a rotation.
        to_ai = {v for v in directions["BACKEND_TO_AI"] if v}
        to_backend = {v for v in directions["AI_TO_BACKEND"] if v}
        if to_ai & to_backend:
            raise ValueError("BACKEND_TO_AI and AI_TO_BACKEND secrets must differ")
        return self

    @model_validator(mode="after")
    def validate_cors_origins(self) -> "Settings":
        strict = self.app_environment in STRICT_ENVIRONMENTS
        for origin in self.cors_origins:
            parts = urlsplit(origin)
            if origin == "*" or "*" in origin:
                raise ValueError("CORS_ALLOWED_ORIGINS must list exact origins, not wildcards")
            schemes = {"https"} if strict else {"http", "https"}
            if parts.scheme not in schemes or not parts.hostname or parts.path not in ("", "/"):
                raise ValueError(f"CORS origin {origin!r} must be a bare {' or '.join(sorted(schemes))} origin")
        return self

    @model_validator(mode="after")
    def validate_scanning(self) -> "Settings":
        if self.scan_max_bytes < self.max_upload_bytes:
            # A document larger than the scanner reads would never be accepted.
            raise ValueError("SCAN_MAX_BYTES must be at least MAX_UPLOAD_BYTES")
        if self.app_environment in STRICT_ENVIRONMENTS and not self.clamav_host:
            raise ValueError(f"CLAMAV_HOST is required when app_environment is {self.app_environment!r}")
        return self

    @field_validator("trusted_proxies")
    @classmethod
    def validate_trusted_proxies(cls, value: str) -> str:
        for item in value.split(","):
            if item.strip():
                try:
                    ipaddress.ip_network(item.strip(), strict=False)
                except ValueError as exc:
                    raise ValueError(f"TRUSTED_PROXIES entry {item.strip()!r} is not an IP or CIDR") from exc
        return value

    @property
    def trusted_proxy_networks(self) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
        return [ipaddress.ip_network(i.strip(), strict=False) for i in self.trusted_proxies.split(",") if i.strip()]

    @property
    def cors_origins(self) -> list[str]:
        return [o.strip().rstrip("/") for o in self.cors_allowed_origins.split(",") if o.strip()]

    @property
    def learning_memory_allowed(self) -> bool:
        return memory_allowed(self.learning_memory_enabled, self.app_environment)

    @property
    def docs_enabled(self) -> bool:
        if self.api_docs_enabled is not None:
            return self.api_docs_enabled
        return self.app_environment not in STRICT_ENVIRONMENTS

    @property
    def ai_to_backend_verification_secrets(self) -> tuple[str, ...]:
        """Secrets accepted on inbound AI-service requests: current, then previous."""
        return tuple(s for s in (self.ai_to_backend_secret, self.ai_to_backend_secret_previous) if s)

    @property
    def jwt_verification_keys(self) -> dict[str, str]:
        """kid -> secret for every key currently accepted for verification."""
        keys = {self.auth_jwt_kid: self.auth_jwt_secret or ""}
        if self.auth_jwt_previous_secret and self.auth_jwt_previous_kid:
            keys[self.auth_jwt_previous_kid] = self.auth_jwt_previous_secret
        return keys

    @property
    def effective_postgres_url(self) -> str:
        if self.app_environment == "testing":
            return "sqlite+aiosqlite:///:memory:"
        return self.postgres_url


settings = Settings()
