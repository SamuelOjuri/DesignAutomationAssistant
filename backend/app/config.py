import hashlib
import json
import re
from datetime import datetime, timezone
from typing import Annotated, Literal, Optional

from pydantic import Field, ValidationInfo, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from .gemini_models import ThinkingLevel, validate_thinking_level
from .services.legacy_enquiry import LEGACY_MANIFEST_DIGEST

DESIGN_PROCESSING_PIPELINE_REVISION = "output-v22"

class Settings(BaseSettings):
    # monday
    monday_client_id: str
    monday_client_secret: str
    monday_signing_secret: str
    monday_webhook_shared_secret: Optional[str] = None
    monday_oauth_redirect_uri: Optional[str] = None

    # URLs
    main_app_base_url: str = "https://design-automation-assistant.netlify.app"
    backend_base_url: str = "https://design-automation-assistant-api.onrender.com"
    cors_allowed_origins: Optional[str] = None

    # Backend app session cookies
    app_session_cookie_name: str = "daa_session"
    app_csrf_cookie_name: str = "daa_csrf"
    app_session_cookie_secure: bool = True
    app_session_cookie_samesite: str = "none"
    app_session_cookie_domain: Optional[str] = None
    app_session_max_age_seconds: int = 60 * 60 * 8

    # Supabase / main-app auth
    supabase_jwt_secret: str  # used to validate main app JWTs
    supabase_jwks_url: str

    # Supabase
    supabase_url: str
    supabase_service_role_key: str
    supabase_storage_bucket: str = "raw-monday"
    supabase_storage_max_object_bytes: int = Field(default=50_000_000, ge=1)

    # Gemini
    gemini_api_key: str
    gemini_model: str = "gemini-3.8-flash"
    # Shared across worker processes using the same API key/database. Enable
    # after migration and set these values within the actual provider quota.
    gemini_shared_rate_limit_enabled: bool = False
    gemini_shared_budget_scope: str = "default-project"
    gemini_shared_max_concurrent: int = Field(default=8, ge=1, le=100)
    gemini_shared_requests_per_minute: int = Field(default=60, ge=1)
    gemini_shared_lease_seconds: int = Field(default=900, ge=60, le=3600)
    gemini_shared_wait_seconds: int = Field(default=300, ge=1, le=3600)
    gemini_request_timeout_seconds: int = Field(default=240, ge=10, le=1800)

    # Chat retrieval
    chat_retrieval_max_queries: int = Field(default=2, ge=1, le=2)
    chat_retrieval_max_compound_queries: int = Field(default=3, ge=1, le=3)
    chat_retrieval_candidates_per_query: int = Field(default=8, ge=1, le=8)
    chat_retrieval_max_evidence_chunks: int = Field(default=12, ge=1, le=12)
    chat_retrieval_max_chunks_per_file: int = Field(default=3, ge=1, le=3)
    chat_stream_timeout_seconds: float = Field(default=180, ge=1, le=600)
    chat_stream_probe_enabled: bool = False

    # Postgres
    database_url: str
    # Each API/worker process owns a pool. Spawned extraction children use a
    # smaller pool because cache/admission transactions end before model calls.
    database_pool_size: int = Field(default=2, ge=1, le=50)
    database_max_overflow: int = Field(default=0, ge=0, le=50)
    database_extraction_pool_size: int = Field(default=1, ge=1, le=20)
    database_extraction_max_overflow: int = Field(default=0, ge=0, le=20)
    database_pool_timeout_seconds: float = Field(default=30, ge=1, le=300)
    database_pool_recycle_seconds: int = Field(default=300, ge=1, le=3600)
    database_connect_timeout_seconds: int = Field(default=10, ge=1, le=120)
    # How long a new connection waits for a pooler slot when the pooler reports
    # its client limit. Keep below the pool timeout; 0 fails immediately.
    database_connect_retry_seconds: float = Field(default=20, ge=0, le=120)

    # Auto-sync foundation
    auto_sync_enabled: bool = False
    auto_sync_board_id: str = "1882196103"
    auto_sync_active_group_ids: str = "topics,group_mkpbs35c,group_mkqbx92r"
    auto_sync_excluded_group_ids: str = "group_mkpbd6vy"
    auto_sync_completed_group_id: str = "group_mkpbb3tx"
    auto_sync_retention_days: int = 30
    auto_sync_debounce_seconds: int = 90
    auto_sync_backfill_batch_size: int = 10
    auto_sync_reconciliation_completed_batch_size: int = Field(default=100, ge=1)
    auto_sync_reconciliation_active_interval_seconds: int = Field(default=3600, ge=0)
    auto_sync_reconciliation_lifecycle_interval_seconds: int = Field(default=3600, ge=0)
    auto_sync_reconciliation_unavailable_interval_seconds: int = Field(default=3600, ge=1)
    auto_sync_worker_enabled: bool = False
    auto_sync_reconciliation_enabled: bool = False
    auto_sync_purge_enabled: bool = False
    monday_ingestion_access_token: Optional[str] = None
    monday_api_version: str = "2025-04"
    # Shared backend item availability; never a cache of human authorization.
    monday_item_availability_retry_seconds: list[int] = Field(
        default_factory=lambda: [3600, 21600, 86400, 604800], min_length=1, max_length=16,
    )
    monday_item_availability_inactive_recheck_seconds: int = Field(default=604800, ge=60)
    monday_item_availability_probe_lease_seconds: int = Field(default=120, ge=1, le=3600)

    @field_validator("monday_item_availability_retry_seconds")
    @classmethod
    def _validate_item_availability_retries(cls, values):
        if any(isinstance(value, bool) or value < 1 for value in values) or any(
            before >= after for before, after in zip(values, values[1:])
        ):
            raise ValueError("monday_item_availability_retry_seconds must be positive increasing seconds")
        return values

    # Independent specification processing; active groups require explicit publication.
    performance_specification_enabled: bool = False
    # Roll out specifications independently from legacy design extraction/output.
    # Both this explicit mode and the publisher master switch must permit work.
    performance_specification_mode: Literal["off", "shadow", "allowlist", "enabled"] = "off"
    performance_specification_allowlist_item_ids: Annotated[list[str], NoDecode] = Field(
        default_factory=list
    )
    # V1 grants reviewer authority to every authenticated Monday user with item
    # access. Assigned reviewer roles/user allowlists are a deployment V2 feature.
    performance_specification_review_enabled: bool = False
    performance_specification_review_session_ttl_seconds: int = Field(default=900, ge=60, le=3600)
    performance_specification_review_monday_account_id: Optional[str] = Field(default=None, pattern=r"^[1-9][0-9]*$")
    performance_specification_recheck_seconds: int = Field(default=3600, ge=30)
    performance_specification_column_map: dict[str, dict[str, str]] = Field(default_factory=dict)
    # SalesBoardAutomation's Company-to-Account matching aliases: a sender host
    # mapped to its business domain, and extra requester domains per Account ID.
    performance_specification_requester_domain_aliases: dict[str, str] = Field(
        default_factory=lambda: {"tremcocpgsupport.zendesk.com": "tremcocpg.com"})
    performance_specification_account_domain_aliases: dict[str, list[str]] = Field(
        default_factory=lambda: {"1661824807": ["sigplc.com"]})
    # Optional holding-board source files in addition to embedded email attachments.
    design_processing_source_file_column_ids: list[str] = Field(default_factory=list)

    @field_validator("design_processing_source_file_column_ids")
    @classmethod
    def _validate_source_file_columns(cls, values):
        forbidden = {"file_mkza7y37", "file_mm59rntf", "file_mkpbm883"}
        if any(not isinstance(value, str) or not value.strip() or value.strip() in forbidden for value in values):
            raise ValueError("Source file columns must exclude Email, AI Data and generated matched-project outputs")
        return list(dict.fromkeys(value.strip() for value in values))

    @field_validator("performance_specification_column_map")
    @classmethod
    def _validate_specification_scopes(cls, value):
        if set(value) - {"holding", "project", "drawing"}:
            raise ValueError("Specification column-map scopes must be holding, project or drawing")
        if any(not column_id.strip() for fields in value.values() for column_id in fields.values()):
            raise ValueError("Specification mapped column IDs must not be empty")
        return value

    # Design-processing worker
    design_processing_mode: Literal["off", "shadow", "allowlist", "enabled"] = "off"
    design_processing_worker_enabled: bool = False
    design_processing_reconciliation_enabled: bool = False
    design_processing_board_id: str = "1882196103"
    design_processing_landing_group_id: str = "group_mkpbd6vy"
    design_processing_project_board_id: str = "1825117125"
    design_processing_extraction_model: str = "gemini-3.8-flash"
    design_processing_internal_email_domains: str = "taperedplus.co.uk"
    design_processing_extraction_remote_validation_seconds: int = Field(default=60, ge=1)
    design_processing_thinking_level: ThinkingLevel = "medium"
    design_processing_native_pdf_text_enabled: bool = True
    design_processing_transcription_cache_enabled: bool = True
    design_processing_transcription_cache_ttl_days: int = Field(default=30, ge=1, le=365)
    design_processing_artifact_bucket: str = "design-processing-artifacts"
    design_processing_allowlist_item_ids: Annotated[list[str], NoDecode] = Field(
        default_factory=list
    )
    design_processing_activation_timestamp: Optional[datetime] = None
    design_processing_readiness_initial_interval_seconds: int = Field(default=30, ge=1)
    design_processing_readiness_max_interval_seconds: int = Field(default=3600, ge=1)
    design_processing_readiness_alert_threshold_seconds: int = Field(default=21600, ge=1)
    design_processing_unavailable_recheck_seconds: int = Field(default=3600, ge=1)
    design_processing_excluded_recheck_seconds: int = Field(default=604800, ge=1)
    design_processing_settled_recheck_seconds: int = Field(default=3600, ge=1)
    # How long Storage/Monday outages may retry a publication without spending
    # its normal attempts; 0 counts every failure.
    design_processing_transient_retry_window_seconds: int = Field(default=3600, ge=0, le=86400)

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @field_validator("supabase_url", mode="before")
    def _ensure_supabase_url_trailing_slash(cls, v: str) -> str:
        if isinstance(v, str) and v and not v.endswith("/"):
            return v + "/"
        return v

    @field_validator("app_session_cookie_samesite", mode="before")
    def _normalize_cookie_samesite(cls, v: str) -> str:
        value = (v or "none").lower()
        if value not in {"lax", "strict", "none"}:
            raise ValueError("app_session_cookie_samesite must be lax, strict, or none")
        return value

    @field_validator("design_processing_mode", "performance_specification_mode", mode="before")
    @classmethod
    def _normalize_design_processing_mode(cls, v: str) -> str:
        return str(v).strip().lower()

    @field_validator("design_processing_thinking_level", mode="before")
    @classmethod
    def _normalize_design_processing_thinking_level(cls, v: object) -> str:
        return str(v).strip().lower()

    @field_validator("design_processing_internal_email_domains", mode="before")
    @classmethod
    def _normalize_internal_email_domains(cls, value: object) -> str:
        domains = sorted({domain.strip().lower() for domain in str(value).split(",") if domain.strip()})
        if not domains or any(not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,63}", domain)
                              for domain in domains):
            raise ValueError("Internal email domains must be comma-separated domain names")
        return ",".join(domains)

    @field_validator(
        "design_processing_board_id",
        "design_processing_project_board_id",
        mode="before",
    )
    @classmethod
    def _validate_design_processing_board_id(
        cls,
        v: object,
        info: ValidationInfo,
    ) -> str:
        value = str(v).strip()
        if not value.isdecimal() or int(value) <= 0:
            raise ValueError(f"{info.field_name} must be a positive decimal ID")
        return value

    @field_validator(
        "design_processing_landing_group_id",
        "design_processing_extraction_model",
        "design_processing_artifact_bucket",
        mode="before",
    )
    @classmethod
    def _validate_nonempty_design_processing_value(
        cls,
        v: object,
        info: ValidationInfo,
    ) -> str:
        value = str(v).strip()
        if not value:
            raise ValueError(f"{info.field_name} must not be empty")
        if info.field_name == "design_processing_artifact_bucket" and "/" in value:
            raise ValueError("design_processing_artifact_bucket must be a bucket name")
        return value

    @field_validator("design_processing_allowlist_item_ids", mode="before")
    @classmethod
    def _normalize_design_processing_allowlist(cls, v: object) -> list[str]:
        if v is None or v == "":
            return []
        if isinstance(v, str):
            raw_value = v.strip()
            if not raw_value:
                return []
            if raw_value.startswith("["):
                try:
                    values = json.loads(raw_value)
                except json.JSONDecodeError as exc:
                    raise ValueError(
                        "design_processing_allowlist_item_ids must be CSV or a JSON array"
                    ) from exc
            else:
                values = raw_value.split(",")
        elif isinstance(v, (list, tuple, set)):
            values = v
        else:
            values = [v]

        if not isinstance(values, (list, tuple, set)):
            raise ValueError(
                "design_processing_allowlist_item_ids must be CSV or a JSON array"
            )

        normalized: list[str] = []
        for item_id in values:
            value = str(item_id).strip()
            if not value.isdecimal() or int(value) <= 0:
                raise ValueError(
                    "design_processing_allowlist_item_ids must contain positive decimal IDs"
                )
            if value not in normalized:
                normalized.append(value)
        return normalized

    @field_validator("performance_specification_allowlist_item_ids", mode="before")
    @classmethod
    def _normalize_specification_allowlist(cls, value: object) -> list[str]:
        field_name = "performance_specification_allowlist_item_ids"
        if value is None or value == "":
            return []
        if isinstance(value, str):
            raw_value = value.strip()
            if not raw_value:
                return []
            if raw_value.startswith("["):
                try:
                    values = json.loads(raw_value)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"{field_name} must be CSV or a JSON array") from exc
            else:
                values = raw_value.split(",")
        elif isinstance(value, (list, tuple, set)):
            values = value
        else:
            raise ValueError(f"{field_name} must be CSV or a JSON array")
        if not isinstance(values, (list, tuple, set)):
            raise ValueError(f"{field_name} must be CSV or a JSON array")
        normalized: list[str] = []
        for item_id in values:
            text = str(item_id).strip()
            if isinstance(item_id, bool) or not re.fullmatch(r"[1-9][0-9]*", text):
                raise ValueError(f"{field_name} must contain positive decimal IDs")
            if text not in normalized:
                normalized.append(text)
        return normalized

    @field_validator("design_processing_activation_timestamp")
    @classmethod
    def _normalize_design_processing_activation_timestamp(
        cls,
        v: Optional[datetime],
    ) -> Optional[datetime]:
        if v is None:
            return None
        if v.tzinfo is None or v.utcoffset() is None:
            raise ValueError("design_processing_activation_timestamp must include a timezone")
        return v.astimezone(timezone.utc)

    @model_validator(mode="after")
    def _validate_chat_retrieval_limits(self) -> "Settings":
        if self.chat_retrieval_max_compound_queries < self.chat_retrieval_max_queries:
            raise ValueError(
                "chat_retrieval_max_compound_queries must be greater than or equal "
                "to chat_retrieval_max_queries"
            )
        if self.chat_retrieval_max_chunks_per_file > self.chat_retrieval_max_evidence_chunks:
            raise ValueError(
                "chat_retrieval_max_chunks_per_file must be less than or equal to "
                "chat_retrieval_max_evidence_chunks"
            )
        return self

    @model_validator(mode="after")
    def _validate_specification_rollout(self) -> "Settings":
        if self.performance_specification_mode == "allowlist" and not self.performance_specification_allowlist_item_ids:
            raise ValueError(
                "performance_specification_allowlist_item_ids must not be empty in allowlist mode"
            )
        return self

    @model_validator(mode="after")
    def _validate_design_processing_settings(self) -> "Settings":
        validate_thinking_level(
            self.design_processing_extraction_model,
            self.design_processing_thinking_level,
        )
        if (
            self.design_processing_mode == "allowlist"
            and not self.design_processing_allowlist_item_ids
        ):
            raise ValueError(
                "design_processing_allowlist_item_ids must not be empty in allowlist mode"
            )
        if (
            self.design_processing_readiness_max_interval_seconds
            < self.design_processing_readiness_initial_interval_seconds
        ):
            raise ValueError(
                "design_processing_readiness_max_interval_seconds must be greater than "
                "or equal to design_processing_readiness_initial_interval_seconds"
            )
        if (
            self.design_processing_readiness_alert_threshold_seconds
            < self.design_processing_readiness_initial_interval_seconds
        ):
            raise ValueError(
                "design_processing_readiness_alert_threshold_seconds must be greater than "
                "or equal to design_processing_readiness_initial_interval_seconds"
            )
        return self

    @property
    def design_processing_pipeline_version(self) -> str:
        domain_identity = hashlib.sha256(
            self.design_processing_internal_email_domains.encode("utf-8")).hexdigest()[:12]
        return (
            f"legacy-files-{LEGACY_MANIFEST_DIGEST}:"
            f"model-{self.design_processing_extraction_model}:"
            f"thinking-{self.design_processing_thinking_level}:"
            f"request-domains-{domain_identity}:"
            f"native-pdf-{int(self.design_processing_native_pdf_text_enabled)}:"
            f"{DESIGN_PROCESSING_PIPELINE_REVISION}"
        )

    @property
    def design_processing_pipeline_digest(self) -> str:
        return hashlib.sha256(
            self.design_processing_pipeline_version.encode("utf-8")
        ).hexdigest()

    @property
    def cors_origins(self) -> list[str]:
        if self.cors_allowed_origins:
            return [origin.strip().rstrip("/") for origin in self.cors_allowed_origins.split(",") if origin.strip()]

        return [
            self.main_app_base_url.rstrip("/"),
            "http://localhost:3000",
            "http://127.0.0.1:3000",
        ]

settings = Settings()
