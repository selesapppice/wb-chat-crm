from __future__ import annotations

from datetime import date, datetime, timezone

from sqlalchemy import Boolean, CheckConstraint, Date, DateTime, Float, ForeignKey, ForeignKeyConstraint, Index, Integer, String, Text, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .database import Base
from .return_links import CHAT_RID_SQL, MARKET_ID_SQL, RAW_RID_SQL


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class LocalDataMigration(Base):
    __tablename__ = "local_data_migrations"
    name: Mapped[str] = mapped_column(String(100), primary_key=True)


class Account(Base):
    __tablename__ = "accounts"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    name: Mapped[str] = mapped_column(String(160), unique=True)
    token_env: Mapped[str] = mapped_column(String(80))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    sync_cursor: Mapped[str | None] = mapped_column(String(500), nullable=True)
    status: Mapped[str] = mapped_column(String(30), default="not_configured")
    last_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    chats: Mapped[list["Chat"]] = relationship(back_populates="account", cascade="all, delete-orphan")


class CabinetRegistration(Base):
    """Local identity from the manager. A logged-in AdsPower session has its own binding."""
    __tablename__ = "cabinet_registrations"

    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True)
    supplier_id: Mapped[str] = mapped_column(String(36), unique=True)
    adspower_profile_id: Mapped[str | None] = mapped_column(String(80, collation="NOCASE"), unique=True, nullable=True)
    adspower_entity_name: Mapped[str | None] = mapped_column(String(160), nullable=True)
    adspower_profile_version: Mapped[int] = mapped_column(Integer, default=0)
    confirmed_profile_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    registered_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CabinetReadBinding(Base):
    """Explicit official API identity for an existing cabinet; never an AdsPower pairing."""
    __tablename__ = "cabinet_read_bindings"
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True)
    supplier_id: Mapped[str] = mapped_column(String(36), unique=True)
    registered_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CabinetReadActivation(Base):
    """Owner opt-in for official reads on a previously inactive legacy account."""
    __tablename__ = "cabinet_read_activations"
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CabinetWritePermission(Base):
    __tablename__ = "cabinet_write_permissions"

    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True)
    kind: Mapped[str] = mapped_column(String(12), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CabinetWritePermissionEvent(Base):
    __tablename__ = "cabinet_write_permission_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True)
    kind: Mapped[str] = mapped_column(String(12))
    enabled: Mapped[bool] = mapped_column(Boolean)
    actor_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class User(Base):
    """Local CRM employee identity, separate from a WB seller account."""

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    login: Mapped[str] = mapped_column(String(48), unique=True, index=True)
    display_name: Mapped[str] = mapped_column(String(120))
    password_salt: Mapped[str] = mapped_column(String(64))
    password_hash: Mapped[str] = mapped_column(String(128))
    visible_accounts_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    two_factor_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    role: Mapped[str] = mapped_column(String(16))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class UserAccessEvent(Base):
    __tablename__ = "user_access_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    actor_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    subject_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    action: Mapped[str] = mapped_column(String(32))
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class CrmOwner(Base):
    """The single CRM owner. Assigned at first setup or by a server-side one-time claim, never by login name."""

    __tablename__ = "crm_owner"
    __table_args__ = (CheckConstraint("singleton = 1", name="ck_crm_owner_singleton"),)

    singleton: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), unique=True)
    claimed_via: Mapped[str] = mapped_column(String(16))
    claimed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class UserAccessProfile(Base):
    """Explicit work permissions granted by the owner. Without a row the legacy role preset applies."""

    __tablename__ = "user_access_profiles"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    permissions_json: Mapped[str] = mapped_column(Text)
    version: Mapped[int] = mapped_column(Integer, default=1)
    updated_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class OwnerTelegramFactor(Base):
    """Owner sign-in codes through a Telegram bot. Only the encrypted bot token is stored."""

    __tablename__ = "owner_telegram_factors"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    chat_id: Mapped[str] = mapped_column(String(32))
    token_ciphertext: Mapped[str] = mapped_column(Text)
    recovery_json: Mapped[str] = mapped_column(Text, default="[]")
    send_blocked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    activated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class OwnerCodeChallenge(Base):
    """One Telegram code attempt. Only a salted scrypt hash of the code is kept."""

    __tablename__ = "owner_code_challenges"

    id: Mapped[str] = mapped_column(String(48), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    purpose: Mapped[str] = mapped_column(String(12))
    status: Mapped[str] = mapped_column(String(12))
    salt: Mapped[str] = mapped_column(String(32))
    code_hash: Mapped[str] = mapped_column(String(64))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    session_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    pending_chat_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    pending_token_ciphertext: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class UserSession(Base):
    """Only a hash of the browser session token is persisted."""

    __tablename__ = "user_sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class EcomosBinding(Base):
    __tablename__ = "ecomos_bindings"
    __table_args__ = (
        UniqueConstraint("team_id", "ecomos_user_id"),
        UniqueConstraint("team_id", "user_id"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    team_id: Mapped[int] = mapped_column(Integer)
    ecomos_user_id: Mapped[int] = mapped_column(Integer)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class EcomosSession(Base):
    __tablename__ = "ecomos_sessions"
    token_hash: Mapped[str] = mapped_column(ForeignKey("user_sessions.token_hash", ondelete="CASCADE"),
                                            primary_key=True)
    binding_id: Mapped[int] = mapped_column(ForeignKey("ecomos_bindings.id", ondelete="CASCADE"), index=True)


class EcomosAttempt(Base):
    __tablename__ = "ecomos_attempts"
    browser_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    state: Mapped[str] = mapped_column(String(43))
    code_verifier: Mapped[str] = mapped_column(String(43))
    team_id: Mapped[int] = mapped_column(Integer)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class Chat(Base):
    __tablename__ = "chats"
    __table_args__ = (
        UniqueConstraint("account_id", "wb_chat_id", name="uq_chat_account_wb"),
        Index("ix_chats_account_updated", "account_id", "updated_at"),
        Index("ix_chat_account_card_rid", "account_id", text(CHAT_RID_SQL)),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), index=True)
    wb_chat_id: Mapped[str] = mapped_column(String(180))
    reply_sign: Mapped[str | None] = mapped_column(String(500), nullable=True)
    buyer_name: Mapped[str] = mapped_column(String(180), default="Покупатель")
    article: Mapped[str | None] = mapped_column(String(80), nullable=True)
    seller_article: Mapped[str | None] = mapped_column(String(120), nullable=True)
    product: Mapped[str | None] = mapped_column(String(300), nullable=True)
    preview: Mapped[str] = mapped_column(Text, default="")
    unread: Mapped[int] = mapped_column(Integer, default=0)
    workflow_status: Mapped[str] = mapped_column(String(40), default="Новый")
    review_status: Mapped[str | None] = mapped_column(String(60), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    raw_json: Mapped[str] = mapped_column(Text, default="{}")
    is_demo: Mapped[bool] = mapped_column(Boolean, default=False)

    account: Mapped[Account] = relationship(back_populates="chats")
    messages: Mapped[list["Message"]] = relationship(
        back_populates="chat",
        cascade="all, delete-orphan",
        order_by="Message.occurred_at",
    )


class Message(Base):
    __tablename__ = "messages"
    __table_args__ = (
        UniqueConstraint("account_id", "wb_event_id", name="uq_message_account_event"),
        Index("ix_messages_chat_time", "chat_id", "occurred_at"),
        Index("ix_messages_account_buyer_time", "account_id", "sender", "occurred_at", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), index=True)
    chat_id: Mapped[int] = mapped_column(ForeignKey("chats.id", ondelete="CASCADE"), index=True)
    wb_event_id: Mapped[str] = mapped_column(String(200))
    sender: Mapped[str] = mapped_column(String(20))
    text: Mapped[str] = mapped_column(Text, default="")
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    attachment_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    delivery_status: Mapped[str] = mapped_column(String(30), default="received")
    actor_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    raw_json: Mapped[str] = mapped_column(Text, default="{}")

    chat: Mapped[Chat] = relationship(back_populates="messages")


class ChatSendReceipt(Base):
    __tablename__ = "chat_send_receipts"

    account_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    wb_chat_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    request_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    actor_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    text_sha256: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(24), default="pending")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
    message_id: Mapped[int | None] = mapped_column(ForeignKey("messages.id", ondelete="SET NULL"), nullable=True)


class PersonalChatRead(Base):
    __tablename__ = "personal_chat_reads"
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    chat_id: Mapped[int] = mapped_column(ForeignKey("chats.id", ondelete="CASCADE"), primary_key=True, index=True)
    offset_count: Mapped[int] = mapped_column(Integer)


class ChatReadCoverageStart(Base):
    __tablename__ = "chat_read_coverage_starts"

    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ChatUnreadInterval(Base):
    __tablename__ = "chat_unread_intervals"
    __table_args__ = (
        Index("ix_chat_unread_interval_account_time", "account_id", "opened_at"),
        Index("uq_chat_unread_interval_open", "chat_id", unique=True, sqlite_where=text("closed_at IS NULL"),
              postgresql_where=text("closed_at IS NULL")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"))
    chat_id: Mapped[int] = mapped_column(ForeignKey("chats.id", ondelete="CASCADE"))
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reader_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)


class SyncLog(Base):
    __tablename__ = "sync_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String(30), default="running")
    chats_received: Mapped[int] = mapped_column(Integer, default=0)
    events_received: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class ProductSnapshot(Base):
    """Cached product details and price for opening the card without a WB request."""

    __tablename__ = "product_snapshots"
    __table_args__ = (
        UniqueConstraint("account_id", "nm_id", name="uq_product_snapshot_account_nm"),
        Index("ix_product_snapshots_account_refreshed", "account_id", "refreshed_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), index=True)
    nm_id: Mapped[str] = mapped_column(String(80), index=True)
    card_json: Mapped[str] = mapped_column(Text, default="{}")
    price_json: Mapped[str] = mapped_column(Text, default="null")
    source: Mapped[str] = mapped_column(String(30), default="wb")
    refreshed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)


class OrderSnapshot(Base):
    """Order details linked to a chat through goodCard.rid."""

    __tablename__ = "order_snapshots"
    __table_args__ = (
        UniqueConstraint("account_id", "rid", name="uq_order_snapshot_account_rid"),
        Index("ix_order_snapshots_account_refreshed", "account_id", "refreshed_at"),
        Index("ix_order_account_market_id", "account_id", "order_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), index=True)
    chat_id: Mapped[int | None] = mapped_column(ForeignKey("chats.id", ondelete="SET NULL"), index=True, nullable=True)
    rid: Mapped[str] = mapped_column(String(180), index=True)
    order_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    nm_id: Mapped[str | None] = mapped_column(String(80), index=True, nullable=True)
    order_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    currency: Mapped[str | None] = mapped_column(String(12), nullable=True)
    order_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str | None] = mapped_column(String(100), nullable=True)
    sale_model: Mapped[str | None] = mapped_column(String(40), nullable=True)
    warehouse: Mapped[str | None] = mapped_column(String(180), nullable=True)
    office: Mapped[str | None] = mapped_column(String(180), nullable=True)
    need_refund: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    raw_json: Mapped[str] = mapped_column(Text, default="{}")
    source: Mapped[str] = mapped_column(String(30), default="chat")
    refreshed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)


class ReviewSnapshot(Base):
    """Current review and the first version observed by the CRM."""

    __tablename__ = "review_snapshots"
    __table_args__ = (
        UniqueConstraint("account_id", "feedback_id", name="uq_review_snapshot_account_feedback"),
        Index("ix_review_snapshots_account_rid", "account_id", "rid"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), index=True)
    feedback_id: Mapped[str] = mapped_column(String(180), index=True)
    rid: Mapped[str | None] = mapped_column(String(180), index=True, nullable=True)
    nm_id: Mapped[str | None] = mapped_column(String(80), index=True, nullable=True)
    status: Mapped[str | None] = mapped_column(String(100), nullable=True)
    status_code: Mapped[str] = mapped_column(String(40), default="unknown")
    status_raw: Mapped[str | None] = mapped_column(String(200), nullable=True)
    status_source: Mapped[str | None] = mapped_column(String(30), nullable=True)
    status_explicit: Mapped[bool] = mapped_column(Boolean, default=False)
    status_observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    rating: Mapped[int | None] = mapped_column(Integer, nullable=True)
    original_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    original_pros: Mapped[str | None] = mapped_column(Text, nullable=True)
    original_cons: Mapped[str | None] = mapped_column(Text, nullable=True)
    current_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    current_pros: Mapped[str | None] = mapped_column(Text, nullable=True)
    current_cons: Mapped[str | None] = mapped_column(Text, nullable=True)
    media_json: Mapped[str] = mapped_column(Text, default="{}")
    seller_answer_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    seller_answer_status: Mapped[str | None] = mapped_column(String(100), nullable=True)
    seller_answer_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    review_created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    raw_json: Mapped[str] = mapped_column(Text, default="{}")


class ReplyDraft(Base):
    """Local draft scoped to employee, WB cabinet, and verified review/question."""

    __tablename__ = "reply_drafts"
    __table_args__ = (
        UniqueConstraint("account_id", "kind", "source_id", "owner_key", name="uq_reply_draft_account_kind_source_owner"),
        Index("ix_reply_drafts_account_kind_owner", "account_id", "kind", "owner_key"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(16))
    source_id: Mapped[str] = mapped_column(String(180))
    owner_key: Mapped[str] = mapped_column(String(64), default="pre_setup")
    text: Mapped[str] = mapped_column(Text, default="")
    updated_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ReplyActionLog(Base):
    """One manual WB reply attempt per review/question, shared by all employees."""

    __tablename__ = "reply_action_logs"
    __table_args__ = (
        UniqueConstraint("account_id", "kind", "source_id", name="uq_reply_action_account_kind_source"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(16))
    source_id: Mapped[str] = mapped_column(String(180))
    audience: Mapped[str] = mapped_column(String(12), default="public", server_default="public")
    actor_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    text_sha256: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(32), default="pending")
    error: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ReviewVersion(Base):
    __tablename__ = "review_versions"
    __table_args__ = (
        UniqueConstraint("review_id", "content_hash", name="uq_review_version_hash"),
        Index("ix_review_versions_review_captured", "review_id", "captured_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    review_id: Mapped[int] = mapped_column(ForeignKey("review_snapshots.id", ondelete="CASCADE"), index=True)
    content_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[str | None] = mapped_column(String(100), nullable=True)
    status_raw: Mapped[str | None] = mapped_column(String(200), nullable=True)
    source: Mapped[str] = mapped_column(String(30), default="official")
    rating: Mapped[int | None] = mapped_column(Integer, nullable=True)
    text: Mapped[str | None] = mapped_column(Text, nullable=True)
    pros: Mapped[str | None] = mapped_column(Text, nullable=True)
    cons: Mapped[str | None] = mapped_column(Text, nullable=True)
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ReviewRatingAssessment(Base):
    """First negative event and the most recent rating examined for this review."""

    __tablename__ = "review_rating_assessments"

    review_id: Mapped[int] = mapped_column(ForeignKey("review_snapshots.id", ondelete="CASCADE"), primary_key=True)
    last_rating: Mapped[int] = mapped_column(Integer)
    last_observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    negative_rating: Mapped[int | None] = mapped_column(Integer, nullable=True)
    applied_threshold: Mapped[int | None] = mapped_column(Integer, nullable=True)
    negative_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    date_basis: Mapped[str | None] = mapped_column(String(32), nullable=True)


class InternalWbAccountBinding(Base):
    __tablename__ = "internal_wb_account_bindings"
    __table_args__ = (UniqueConstraint("supplier_id", name="uq_internal_wb_supplier"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), unique=True)
    supplier_id: Mapped[str] = mapped_column(String(120), index=True)
    confirmed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class InternalWbBridgeSession(Base):
    """Last service signal per confirmed attachment, independent of captured business data."""

    __tablename__ = "internal_wb_bridge_sessions"

    binding_id: Mapped[int] = mapped_column(ForeignKey("internal_wb_account_bindings.id", ondelete="CASCADE"), primary_key=True)
    session_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    sequence: Mapped[int] = mapped_column(Integer)
    connected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_heartbeat_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    detached_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    invalidated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class OrderFeedSnapshot(Base):
    """Account-scoped rows observed in the seller cabinet order feed.

    These IDs have not been proven to match chat RIDs. The seller price unit is
    also unconfirmed, so it remains a raw value rather than a ruble amount.
    """

    __tablename__ = "order_feed_snapshots"
    __table_args__ = (
        UniqueConstraint("account_id", "feed_order_id", name="uq_order_feed_account_order"),
        Index("ix_order_feed_account_observed", "account_id", "observed_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), index=True)
    feed_order_id: Mapped[str] = mapped_column(String(180))
    status_raw: Mapped[str | None] = mapped_column(String(80), nullable=True)
    cancel_type_raw: Mapped[str | None] = mapped_column(String(80), nullable=True)
    created_raw: Mapped[str | None] = mapped_column(String(80), nullable=True)
    updated_raw: Mapped[str | None] = mapped_column(String(80), nullable=True)
    is_mp: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    is_b2b: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    seller_price_raw: Mapped[float | None] = mapped_column(Float, nullable=True)
    warehouse_title: Mapped[str | None] = mapped_column(String(180), nullable=True)
    delivery_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    delivery_hours: Mapped[int | None] = mapped_column(Integer, nullable=True)
    product_id_raw: Mapped[str | None] = mapped_column(String(80), nullable=True)
    product_name: Mapped[str | None] = mapped_column(String(300), nullable=True)
    vendor_code: Mapped[str | None] = mapped_column(String(120), nullable=True)
    brand_name: Mapped[str | None] = mapped_column(String(180), nullable=True)
    subject_name: Mapped[str | None] = mapped_column(String(180), nullable=True)
    product_photo_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    feedback_rating_raw: Mapped[float | None] = mapped_column(Float, nullable=True)
    product_rating_raw: Mapped[float | None] = mapped_column(Float, nullable=True)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SellerProductDetail(Base):
    """Whitelisted cabinet facts, never purchase-price evidence."""
    __tablename__ = "seller_product_details"
    __table_args__ = (Index("ix_seller_product_observed", "account_id", "observed_at"),)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True)
    nm_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), primary_key=True)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    facts_json: Mapped[str] = mapped_column(Text)


class SellerProductMetricsHistory(Base):
    """Last successful observation for each exact WB funnel period."""
    __tablename__ = "seller_product_metrics_history"
    __table_args__ = (Index("ix_seller_metrics_period", "account_id", "period_start", "period_end"),)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True)
    nm_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    period_start: Mapped[date] = mapped_column(Date, primary_key=True)
    period_end: Mapped[date] = mapped_column(Date, primary_key=True)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    facts_json: Mapped[str] = mapped_column(Text)


class SellerProductFeedbackReport(Base):
    """Last fully reconciled product star distribution from Seller."""
    __tablename__ = "seller_product_feedback_reports"
    __table_args__ = (Index("ix_product_feedback_observed", "account_id", "observed_at"),)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True)
    nm_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    period_from: Mapped[date] = mapped_column(Date)
    period_to: Mapped[date] = mapped_column(Date)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    facts_json: Mapped[str] = mapped_column(Text)


class SalesReportOperation(Base):
    """Account-scoped sale/return evidence, including purchases without chats."""
    __tablename__ = "sales_report_operations"
    __table_args__ = (
        Index("ix_sales_report_order", "account_id", "rid", "nm_id"),
        Index("ix_sales_report_updated", "account_id", "observed_at"),
    )
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True)
    report_id: Mapped[str] = mapped_column(String(32), primary_key=True, default="", server_default="")
    rrd_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    rid: Mapped[str] = mapped_column(String(180))
    nm_id: Mapped[str] = mapped_column(String(80))
    operation: Mapped[str] = mapped_column(String(10))
    order_date: Mapped[date | None] = mapped_column(Date)
    event_date: Mapped[date | None] = mapped_column(Date)
    amount: Mapped[str | None] = mapped_column(String(32))
    retail_price_with_disc: Mapped[str | None] = mapped_column(String(32))
    spp: Mapped[str | None] = mapped_column(String(16))
    currency: Mapped[str | None] = mapped_column(String(3))
    warehouse: Mapped[str | None] = mapped_column(String(180))
    title: Mapped[str | None] = mapped_column(String(500))
    vendor_code: Mapped[str | None] = mapped_column(String(180))
    brand: Mapped[str | None] = mapped_column(String(180))
    subject: Mapped[str | None] = mapped_column(String(180))
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class OfficialOrderFeedSnapshot(Base):
    """Official Analytics API order stored separately from F12 observations."""

    __tablename__ = "official_order_feed_snapshots"
    __table_args__ = (UniqueConstraint("account_id", "srid", name="uq_official_feed_account_srid"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), index=True)
    srid: Mapped[str] = mapped_column(String(180), index=True)
    nm_id: Mapped[str | None] = mapped_column(String(80), index=True, nullable=True)
    status: Mapped[str | None] = mapped_column(String(80), nullable=True)
    cancel_type: Mapped[str | None] = mapped_column(String(80), nullable=True)
    created_at_wb: Mapped[str | None] = mapped_column(String(80), nullable=True)
    updated_at_wb: Mapped[str | None] = mapped_column(String(80), nullable=True)
    seller_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    currency: Mapped[str | None] = mapped_column(String(3), nullable=True)
    warehouse_name: Mapped[str | None] = mapped_column(String(180), nullable=True)
    is_mp: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    is_b2b: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ItemRatingSnapshot(Base):
    """Aggregate product rating from the WB Analytics API."""

    __tablename__ = "item_rating_snapshots"
    __table_args__ = (UniqueConstraint("account_id", "nm_id", name="uq_item_rating_account_nm"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), index=True)
    nm_id: Mapped[str] = mapped_column(String(80), index=True)
    title: Mapped[str | None] = mapped_column(String(300), nullable=True)
    feedback_rating: Mapped[float | None] = mapped_column(Float, nullable=True)
    feedback_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    five_star: Mapped[int | None] = mapped_column(Integer, nullable=True)
    four_star: Mapped[int | None] = mapped_column(Integer, nullable=True)
    three_star: Mapped[int | None] = mapped_column(Integer, nullable=True)
    two_star: Mapped[int | None] = mapped_column(Integer, nullable=True)
    one_star: Mapped[int | None] = mapped_column(Integer, nullable=True)
    disqualified: Mapped[int | None] = mapped_column(Integer, nullable=True)
    is_shadowed: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    period_start: Mapped[str] = mapped_column(String(10))
    period_end: Mapped[str] = mapped_column(String(10))
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SellerFeedbackSnapshot(Base):
    """Rating 2.0 F/G counters from an AdsPower-authenticated Seller Fetch walk.

    Each row belongs to one confirmed CRM account and WB article. No browser
    session material, response bodies, or buyer data is stored here.
    """

    __tablename__ = "seller_feedback_snapshots"
    __table_args__ = (UniqueConstraint("account_id", "nm_id", name="uq_seller_feedback_account_nm"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), index=True)
    nm_id: Mapped[str] = mapped_column(String(80), index=True)
    total_count: Mapped[int] = mapped_column(Integer)
    counted_count: Mapped[int] = mapped_column(Integer)
    counted_stars_json: Mapped[str | None] = mapped_column(Text)
    pages: Mapped[int] = mapped_column(Integer, default=0)
    complete: Mapped[bool] = mapped_column(Boolean, default=False)
    source: Mapped[str] = mapped_column(String(60), default="seller_internal_fetch")
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SellerFeedbackHistory(Base):
    """Append-only F/G observations for a product, with same-day duplicates removed.

    Rows are aggregate counts only. Multiple different observations in one
    Moscow day remain available for audit; readers select the latest per day.
    """

    __tablename__ = "seller_feedback_history"
    __table_args__ = (
        UniqueConstraint("account_id", "nm_id", "observed_day", "total_count", "counted_count",
                         name="uq_seller_feedback_history_day_counts"),
        Index("ix_seller_feedback_history_account_article_day", "account_id", "nm_id", "observed_day"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), index=True)
    nm_id: Mapped[str] = mapped_column(String(80), index=True)
    observed_day: Mapped[str] = mapped_column(String(10), index=True)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    total_count: Mapped[int] = mapped_column(Integer)
    counted_count: Mapped[int] = mapped_column(Integer)
    counted_stars_json: Mapped[str | None] = mapped_column(Text)
    pages: Mapped[int] = mapped_column(Integer, default=0)
    source: Mapped[str] = mapped_column(String(60), default="seller_internal_fetch")


class InternalWbObservation(Base):
    __tablename__ = "internal_wb_observations"
    __table_args__ = (UniqueConstraint("account_id", "event_hash", name="uq_internal_wb_event_hash"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_id: Mapped[str] = mapped_column(String(80), index=True)
    event_hash: Mapped[str] = mapped_column(String(64), index=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), index=True)
    supplier_id: Mapped[str] = mapped_column(String(120), index=True)
    source_key: Mapped[str] = mapped_column(String(80), default="discovery")
    host: Mapped[str] = mapped_column(String(200))
    path: Mapped[str] = mapped_column(String(500))
    method: Mapped[str] = mapped_column(String(10))
    request_json: Mapped[str] = mapped_column(Text, default="{}")
    response_json: Mapped[str] = mapped_column(Text, default="{}")
    response_size: Mapped[int] = mapped_column(Integer, default=0)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    schema_version: Mapped[int] = mapped_column(Integer, default=1)


class InternalWbEndpointSchema(Base):
    __tablename__ = "internal_wb_endpoint_schemas"
    __table_args__ = (UniqueConstraint("host", "path", "method", name="uq_internal_wb_endpoint"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    host: Mapped[str] = mapped_column(String(200))
    path: Mapped[str] = mapped_column(String(500))
    method: Mapped[str] = mapped_column(String(10))
    observed_keys_json: Mapped[str] = mapped_column(Text, default="[]")
    sample_count: Mapped[int] = mapped_column(Integer, default=0)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ReplyTemplate(Base):
    __tablename__ = "reply_templates"
    __table_args__ = (
        UniqueConstraint("creator_id", "client_key", name="uq_reply_template_creator_key"),
        Index("ix_reply_template_scope_account", "scope", "account_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    scope: Mapped[str] = mapped_column(String(12))
    kind: Mapped[str] = mapped_column(String(12), default="chat", server_default="chat")
    account_id: Mapped[str | None] = mapped_column(ForeignKey("accounts.id"), nullable=True)
    creator_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    client_key: Mapped[str] = mapped_column(String(96))
    title: Mapped[str] = mapped_column(String(40))
    text: Mapped[str] = mapped_column(String(1000))


class ChatNote(Base):
    __tablename__ = "chat_notes"
    __table_args__ = (UniqueConstraint("account_id", "chat_id", name="uq_chat_note_account_chat"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), index=True)
    chat_id: Mapped[int] = mapped_column(ForeignKey("chats.id", ondelete="CASCADE"), index=True)
    text: Mapped[str] = mapped_column(Text, default="")
    author: Mapped[str | None] = mapped_column(String(120), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ManagerReport(Base):
    """Internal staff report for a chat. Reports are never sent to WB."""

    __tablename__ = "manager_reports"
    __table_args__ = (
        Index("ix_manager_reports_account_date", "account_id", "report_date"),
        Index("ix_manager_reports_chat_updated", "chat_id", "updated_at"),
        UniqueConstraint("account_id", "chat_id", name="uq_manager_report_account_chat"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), index=True)
    chat_id: Mapped[int] = mapped_column(ForeignKey("chats.id", ondelete="CASCADE"), index=True)
    nm_id: Mapped[str | None] = mapped_column(String(80), index=True, nullable=True)
    product_name: Mapped[str | None] = mapped_column(String(300), nullable=True)
    employee_name: Mapped[str] = mapped_column(String(120), default="")
    author_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    report_date: Mapped[date] = mapped_column(Date, default=lambda: utcnow().date())
    return_channel: Mapped[str] = mapped_column(String(20), default="none")
    return_request_number: Mapped[str | None] = mapped_column(String(180), nullable=True)
    return_phone: Mapped[str | None] = mapped_column(String(40), nullable=True)
    amount_kopecks: Mapped[int | None] = mapped_column(Integer, nullable=True)
    comment: Mapped[str] = mapped_column(Text, default="")
    negative_result: Mapped[str] = mapped_column(String(40), default="unresolved")
    replacement_feedback_id: Mapped[str | None] = mapped_column(String(180), nullable=True)
    review_feedback_id: Mapped[str | None] = mapped_column(String(180), nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="draft")
    follow_up_handled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    follow_up_message_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    follow_up_received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    follow_up_pending: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    excluded_from_statistics: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ManagerReportOperation(Base):
    """One manually confirmed financial fact in a report.

    A stable client key makes retrying a create request idempotent. Historical
    rows imported from the old single-operation fields keep their date unknown.
    """

    __tablename__ = "manager_report_operations"
    __table_args__ = (
        UniqueConstraint("report_id", "client_key", name="uq_report_operation_client_key"),
        Index("ix_report_operation_account_date", "account_id", "operation_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    report_id: Mapped[int] = mapped_column(ForeignKey("manager_reports.id", ondelete="CASCADE"), index=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), index=True)
    client_key: Mapped[str] = mapped_column(String(100))
    operation_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    operation_type: Mapped[str] = mapped_column(String(40))
    amount_kopecks: Mapped[int] = mapped_column(Integer)
    return_request_number: Mapped[str | None] = mapped_column(String(180), nullable=True)
    order_rid: Mapped[str | None] = mapped_column(String(180), nullable=True)
    review_feedback_id: Mapped[str | None] = mapped_column(String(180), nullable=True)
    return_phone: Mapped[str | None] = mapped_column(String(40), nullable=True)
    purpose: Mapped[str | None] = mapped_column(Text, nullable=True)
    source: Mapped[str] = mapped_column(String(30), default="manual")
    voided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class DailyReportSchedule(Base):
    __tablename__ = "daily_report_schedule"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    local_time: Mapped[str] = mapped_column(String(5))
    timezone_name: Mapped[str] = mapped_column(String(80))
    next_day: Mapped[date] = mapped_column(Date)
    version: Mapped[int] = mapped_column(Integer, default=1)


class DailyReportSnapshot(Base):
    __tablename__ = "daily_report_snapshots"
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    scheduled_for: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    generated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    timezone_name: Mapped[str] = mapped_column(String(80))
    facts_json: Mapped[str] = mapped_column(Text)


class ReportPeriodNote(Base):
    """One staff member's narrative addition to an exact filtered period."""

    __tablename__ = "report_period_notes"
    __table_args__ = (
        UniqueConstraint("start_date", "end_date", "account_scope", "employee_filter",
                         "article_filter", "author_id", name="uq_period_note_author_scope"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    start_date: Mapped[date] = mapped_column(Date)
    end_date: Mapped[date] = mapped_column(Date)
    account_scope: Mapped[str] = mapped_column(String(40))
    employee_filter: Mapped[str] = mapped_column(String(120), default="")
    article_filter: Mapped[str] = mapped_column(String(80), default="")
    author_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    author_name: Mapped[str] = mapped_column(String(120))
    text: Mapped[str] = mapped_column(Text)
    version: Mapped[int] = mapped_column(Integer, default=1)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ManagerReportRevision(Base):
    """Append-only audit of report and operation changes; phone values omitted."""

    __tablename__ = "manager_report_revisions"
    __table_args__ = (
        UniqueConstraint("report_id", "event_key", name="uq_report_revision_event_key"),
        Index("ix_report_revision_account_report", "account_id", "report_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    report_id: Mapped[int] = mapped_column(ForeignKey("manager_reports.id", ondelete="CASCADE"), index=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), index=True)
    operation_id: Mapped[int | None] = mapped_column(ForeignKey("manager_report_operations.id", ondelete="SET NULL"), nullable=True)
    event_key: Mapped[str | None] = mapped_column(String(100), nullable=True)
    event: Mapped[str] = mapped_column(String(40))
    changes_json: Mapped[str] = mapped_column(Text, default="{}")
    actor_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    actor_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ReturnSnapshot(Base):
    __tablename__ = "return_snapshots"
    __table_args__ = (
        UniqueConstraint("account_id", "request_number", name="uq_return_snapshot_account_number"),
        Index("ix_return_snapshots_account_rid", "account_id", "rid"),
        Index("ix_return_account_raw_rid", "account_id", text(RAW_RID_SQL)),
        Index("ix_return_account_market_id", "account_id", text(MARKET_ID_SQL)),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), index=True)
    request_number: Mapped[str] = mapped_column(String(180), index=True)
    rid: Mapped[str | None] = mapped_column(String(180), index=True, nullable=True)
    status: Mapped[str | None] = mapped_column(String(100), nullable=True)
    source: Mapped[str] = mapped_column(String(40), default="official")
    read_only: Mapped[bool] = mapped_column(Boolean, default=False)
    raw_json: Mapped[str] = mapped_column(Text, default="{}")
    refreshed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ReturnHistorySnapshot(Base):
    """Return recorded in the WB sales report.

    An exact srid match identifies the return after the 14-day Returns API
    window closes. The report omits the buyer's reason and the actions
    available on the original claim.
    """

    __tablename__ = "return_history_snapshots"
    __table_args__ = (
        UniqueConstraint("account_id", "sale_id", name="uq_return_history_account_sale"),
        Index("ix_return_history_account_rid", "account_id", "rid"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), index=True)
    sale_id: Mapped[str] = mapped_column(String(180), index=True)
    rid: Mapped[str] = mapped_column(String(180), index=True)
    nm_id: Mapped[str | None] = mapped_column(String(80), index=True, nullable=True)
    event_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    amount: Mapped[float | None] = mapped_column(Float, nullable=True)
    currency: Mapped[str | None] = mapped_column(String(12), nullable=True)
    raw_json: Mapped[str] = mapped_column(Text, default="{}")
    refreshed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ReturnScanProgress(Base):
    """Unfinished, hourly basic-token walk of the two WB return lists."""

    __tablename__ = "return_scan_progress"

    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True)
    progress_json: Mapped[str] = mapped_column(Text)


class ReturnActionLog(Base):
    """Append-only log of attempts to submit a return decision to WB."""

    __tablename__ = "return_action_logs"
    __table_args__ = (
        Index("ix_return_action_logs_account_requested", "account_id", "requested_at"),
        Index("ix_return_action_logs_snapshot", "return_snapshot_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), index=True)
    return_snapshot_id: Mapped[int] = mapped_column(
        ForeignKey("return_snapshots.id", ondelete="CASCADE"), index=True
    )
    request_number: Mapped[str] = mapped_column(String(180), index=True)
    action: Mapped[str] = mapped_column(String(80))
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(30), default="pending")
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    response_json: Mapped[str] = mapped_column(Text, default="{}")
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class CommunicationListSlot(Base):
    """Last reserved list request in WB's shared feedback/question allowance."""

    __tablename__ = "communication_list_slots"

    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True)
    last_source: Mapped[str] = mapped_column(String(20))
    reserved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class SyncState(Base):
    __tablename__ = "sync_state"
    __table_args__ = (UniqueConstraint("account_id", "source", name="uq_sync_state_account_source"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), index=True)
    source: Mapped[str] = mapped_column(String(40), index=True)
    last_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_change_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_result_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_changed: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    cursor: Mapped[str | None] = mapped_column(String(500), nullable=True)
    status: Mapped[str] = mapped_column(String(30), default="idle")
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)


class InfrastructureIncident(Base):
    """Local observations of actionable faults; one active episode per condition."""
    __tablename__ = "infrastructure_incidents"
    __table_args__ = (
        UniqueConstraint("condition_key", "first_seen_at", name="uq_infrastructure_episode"),
        Index("ix_infrastructure_resolved_seen", "resolved_at", "first_seen_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    condition_key: Mapped[str] = mapped_column(String(160), index=True)
    open_key: Mapped[str | None] = mapped_column(String(160), unique=True, nullable=True)
    issue_code: Mapped[str] = mapped_column(String(48))
    component: Mapped[str] = mapped_column(String(48))
    account_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AISetting(Base):
    """Saved operator intent. The AI integration is not connected by this table."""

    __tablename__ = "ai_settings"

    key: Mapped[str] = mapped_column(String(120), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    actor_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)


class AISettingChange(Base):
    """Append-only audit of a meaningful global or cabinet setting change."""

    __tablename__ = "ai_setting_changes"
    __table_args__ = (Index("ix_ai_setting_changes_changed_at", "changed_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    key: Mapped[str] = mapped_column(String(120), index=True)
    scope: Mapped[str] = mapped_column(String(20))
    account_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    agent: Mapped[str] = mapped_column(String(40))
    before_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False)
    after_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False)
    actor_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    actor_name: Mapped[str] = mapped_column(String(120))
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AIUnavailablePolicyChange(Base):
    __tablename__ = "ai_unavailable_policy_changes"

    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String(120), index=True)
    scope: Mapped[str] = mapped_column(String(20))
    account_id: Mapped[str | None] = mapped_column(String(80))
    agent: Mapped[str] = mapped_column(String(40))
    before_mode: Mapped[str | None] = mapped_column(String(16))
    after_mode: Mapped[str | None] = mapped_column(String(16))
    actor_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    actor_name: Mapped[str] = mapped_column(String(120))
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AIWorkItem(Base):
    """Local handoff, never a remote generation or WB delivery receipt."""
    __tablename__ = "ai_work_items"
    __table_args__ = (
        Index("uq_ai_work_open", "account_id", "agent", "source_id", unique=True,
              sqlite_where=text("resolved_at IS NULL"), postgresql_where=text("resolved_at IS NULL")),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True)
    agent: Mapped[str] = mapped_column(String(40))
    source_id: Mapped[str] = mapped_column(String(180))
    initial_status: Mapped[str] = mapped_column(String(32))
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    resolved_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AIWorkRequest(Base):
    __tablename__ = "ai_work_requests"
    request_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    actor_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    item_id: Mapped[int] = mapped_column(ForeignKey("ai_work_items.id"))


class ReturnDeadlineChange(Base):
    """Department-wide warning threshold. An empty table or null minutes disables highlighting."""
    __tablename__ = "return_deadline_changes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    actor_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class NegativeThresholdChange(Base):
    """Append-only effective threshold for one WB cabinet (default before first row: 3)."""

    __tablename__ = "negative_threshold_changes"
    __table_args__ = (Index("ix_negative_threshold_account_effective", "account_id", "effective_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), index=True)
    previous_threshold: Mapped[int] = mapped_column(Integer)
    threshold: Mapped[int] = mapped_column(Integer)
    effective_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    actor_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    actor_name: Mapped[str] = mapped_column(String(120))


class NegativeReason(Base):
    """Manager-defined reason that cannot be edited after creation."""

    __tablename__ = "negative_reasons"

    code: Mapped[str] = mapped_column(String(40), primary_key=True)
    label: Mapped[str] = mapped_column(String(120))
    scope: Mapped[str] = mapped_column(String(16))
    category_key: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_by_name: Mapped[str] = mapped_column(String(120))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class NegativeReviewClassification(Base):
    """Current manual reasons for one exact review inside one WB cabinet."""

    __tablename__ = "negative_review_classifications"
    __table_args__ = (ForeignKeyConstraint(
        ["account_id", "feedback_id"],
        ["review_snapshots.account_id", "review_snapshots.feedback_id"],
        ondelete="CASCADE",
    ),)

    account_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    feedback_id: Mapped[str] = mapped_column(String(180), primary_key=True)
    category_key: Mapped[str | None] = mapped_column(String(120), nullable=True)
    reason_codes_json: Mapped[str] = mapped_column(Text, default="[]")
    primary_reason_code: Mapped[str | None] = mapped_column(String(40), nullable=True)
    version: Mapped[int] = mapped_column(Integer, default=0)
    updated_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    updated_by_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class NegativeReviewClassificationRevision(Base):
    """Append-only history of employee corrections to a review's reasons."""

    __tablename__ = "negative_review_classification_revisions"
    __table_args__ = (Index("ix_negative_classification_revision_review", "account_id", "feedback_id", "id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), index=True)
    feedback_id: Mapped[str] = mapped_column(String(180), index=True)
    before_json: Mapped[str] = mapped_column(Text, default="{}")
    after_json: Mapped[str] = mapped_column(Text, default="{}")
    actor_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    actor_name: Mapped[str] = mapped_column(String(120))
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
