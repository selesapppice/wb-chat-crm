from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    app_mode: str = "demo"
    sync_interval_seconds: int = 20
    chat_snapshot_refresh_minutes: int = 15
    case_sync_interval_seconds: int = 30
    cold_sync_interval_seconds: int = 600
    sync_concurrency: int = 3
    watch_ttl_seconds: int = 120
    product_cache_minutes: int = 360
    feedback_cache_minutes: int = 10
    order_cache_minutes: int = 10
    return_cache_minutes: int = 5
    return_history_cache_minutes: int = 360
    return_history_days: int = 365
    case_sync_batch_size: int = 12
    host: str = "127.0.0.1"
    port: int = 8810
    # Server mode: the HTTPS address employees open, e.g. https://crm.example.ru (served by a local reverse proxy).
    public_origin: str = ""
    crm_sso_secret: SecretStr = Field(default=SecretStr(""), repr=False, exclude=True)
    crm_sso_team_id: int | None = Field(default=None, gt=0, lt=2**63)
    server_secret_key_file: str = ""
    local_secret_directory: str = ""
    database_url: str = f"sqlite:///{(BASE_DIR / 'crm_chats.db').as_posix()}"
    require_existing_database: bool = False
    runtime_temp_directory: str = ""
    background_hold_file: Path | None = None
    backup_enabled: bool = True
    backup_interval_hours: int = 24
    backup_critical_interval_minutes: int = 60
    backup_keep_critical: int = 3
    backup_keep_last: int = 7
    backup_directory: str = ""
    backup_free_reserve_mib: int = 1024
    database_warning_mib: int = 1024
    backup_space_margin_mib: int = 32
    media_cache_directory: str = ""
    media_cache_hours: int = 168
    media_cache_mib: int = 256
    media_cache_reserve_mib: int = 1024
    wb_chat_api_base_url: str = "https://buyer-chat-api.wildberries.ru"
    wb_content_api_base_url: str = "https://content-api.wildberries.ru"
    wb_prices_api_base_url: str = "https://discounts-prices-api.wildberries.ru"
    wb_feedbacks_api_base_url: str = "https://feedbacks-api.wildberries.ru"
    wb_returns_api_base_url: str = "https://returns-api.wildberries.ru"
    wb_marketplace_api_base_url: str = "https://marketplace-api.wildberries.ru"
    wb_statistics_api_base_url: str = "https://statistics-api.wildberries.ru"
    wb_analytics_api_base_url: str = "https://seller-analytics-api.wildberries.ru"
    wb_token_zhelezoglo: str = ""
    wb_token_darashina: str = ""
    wb_token_pobeda: str = ""
    active_accounts: str = "zhelezoglo,darashina"
    allow_send_messages: bool = False
    allow_return_actions: bool = False
    allow_review_answers: bool = False
    allow_question_answers: bool = False
    seller_product_auto_refresh: bool = False
    seller_return_archive_auto_refresh: bool = False
    seller_product_server_refresh: bool = False
    finance_sales_auto_refresh: bool = False
    finance_sales_server_refresh: bool = False
    enable_internal_wb_capture: bool = False
    wb_internal_bridge_secret: str = ""
    internal_wb_discovery: bool = False
    internal_wb_raw_retention_days: int = 30
    internal_wb_max_response_bytes: int = 2_097_152
    internal_wb_allowed_hosts: str = "seller.wildberries.ru,seller-reviews.wildberries.ru,marketplace.wildberries.ru,seller-content.wildberries.ru"
    internal_wb_ingest_batch_size: int = 50
    adspower_api_url: str = "http://local.adspower.net:50325"
    adspower_api_key: str = ""
    adspower_profile_zhelezoglo: str = ""
    adspower_profile_darashina: str = ""
    adspower_profile_pobeda: str = ""
    adspower_entity_zhelezoglo: str = ""
    adspower_entity_darashina: str = ""
    adspower_entity_pobeda: str = ""
    cabinet_directory: dict[str, str] = Field(default_factory=dict)
    adspower_start_headless: bool = False
    pult_analytics_host: str = ""
    pult_analytics_user: str = "user3"
    pult_analytics_key: str = ""
    pult_analytics_known_hosts: str = ""
    pult_analytics_timeout_seconds: int = 30
    pult_analytics_cache_seconds: int = 300

    model_config = SettingsConfigDict(
        env_file=BASE_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @field_validator("background_hold_file")
    @classmethod
    def validate_background_hold_file(cls, value: Path | None) -> Path | None:
        if value is not None and not value.is_absolute():
            raise ValueError("BACKGROUND_HOLD_FILE must be an absolute path")
        return value

    @field_validator("public_origin")
    @classmethod
    def validate_public_origin(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        if value:
            parsed = urlsplit(value)
            if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                    or parsed.password is not None or parsed.path or parsed.query or parsed.fragment):
                raise ValueError("PUBLIC_ORIGIN must be an HTTPS origin without a path or credentials")
            _ = parsed.port
        return value

    @property
    def demo_mode(self) -> bool:
        return self.app_mode.strip().lower() != "live"

    @property
    def message_mode(self) -> str:
        if self.demo_mode:
            return "simulated"
        return "enabled" if self.allow_send_messages else "read_only"

    @property
    def can_send_messages(self) -> bool:
        return self.demo_mode or self.allow_send_messages

    @property
    def active_account_ids(self) -> tuple[str, ...]:
        allowed = {"zhelezoglo", "darashina", "pobeda"}
        selected = tuple(dict.fromkeys(
            item.strip().lower() for item in self.active_accounts.split(",")
            if item.strip().lower() in allowed
        ))
        return selected or ("zhelezoglo", "darashina")


@lru_cache
def get_settings() -> Settings:
    return Settings()
