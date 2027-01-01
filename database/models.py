"""
SQLAlchemy 2.x ORM models for SQLite (aiosqlite).
Includes TZDateTime (UTC-aware ISO-8601), JSONEncodedText, and explicit UNIQUE/partial indexes.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger,
    Boolean,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    desc,
    text as sa_text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.types import TypeDecorator


def utcnow() -> datetime:
    """Return current timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


class TZDateTime(TypeDecorator):
    """Store datetimes as UTC ISO-8601 text in SQLite and return tz-aware UTC datetimes."""

    impl = Text
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if isinstance(value, str):
            value = datetime.fromisoformat(value)
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        else:
            value = value.astimezone(timezone.utc)
        return value.isoformat(timespec="microseconds")

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        if isinstance(value, datetime):
            return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        dt = datetime.fromisoformat(value)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class JSONEncodedText(TypeDecorator):
    """Serialize Python dict/list transparently as JSON text in SQLite."""

    impl = Text
    cache_ok = True

    def __init__(self, default_factory=dict, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._default_factory = default_factory

    def process_bind_param(self, value, dialect):
        if value is None:
            value = self._default_factory()
        if isinstance(value, str):
            return value
        return json.dumps(value, ensure_ascii=False)

    def process_result_value(self, value, dialect):
        if value is None or value == "":
            return self._default_factory()
        if isinstance(value, (dict, list)):
            return value
        try:
            return json.loads(value)
        except (ValueError, TypeError):
            return self._default_factory()


class Base(DeclarativeBase):
    pass


def row_to_dict(obj) -> dict | None:
    """Convert an ORM instance into a plain dict keyed by column name."""
    if obj is None:
        return None
    return {col.name: getattr(obj, col.name) for col in obj.__table__.columns}


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        Index("idx_users_tgid", "telegram_id"),
        Index("idx_users_phone", "phone_hash"),
        Index("idx_users_tier", "tier_slug"),
        Index("idx_users_ref", "referred_by_user_id"),
        Index("ix_users_public_id", "public_id", unique=True),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, unique=True, nullable=False)
    phone_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    phone_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    first_name: Mapped[str | None] = mapped_column(String(255), default="")
    username: Mapped[str | None] = mapped_column(String(255), default="")
    plan: Mapped[str | None] = mapped_column(String(20), default="free")
    plan_expires_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    is_banned: Mapped[bool] = mapped_column(Boolean, default=False)
    has_ai_access: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    has_ai_prompt_access: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    tier_slug: Mapped[str] = mapped_column(String(16), default="starter", server_default="starter")
    loyalty_points: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    activity_points_total: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    activity_points_today: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    activity_points_day: Mapped[str | None] = mapped_column(String(10), nullable=True)
    loyalty_months: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    renewal_streak: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    referral_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    last_renewal_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    ai_tokens: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    activity_tokens_today: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    activity_tokens_day: Mapped[str | None] = mapped_column(String(10), nullable=True)
    highest_rewarded_tier_order: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    has_seen_onboarding: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    trial_used: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0", nullable=False)
    referred_by_user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    referral_rewarded: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0", nullable=False)
    referral_profile_rewarded: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0", nullable=False)
    referral_profile_month: Mapped[str | None] = mapped_column(String(7), nullable=True)
    referral_profile_month_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    public_id: Mapped[str | None] = mapped_column(String(16), nullable=True)
    nickname: Mapped[str | None] = mapped_column(String(32), nullable=True)
    gender: Mapped[str | None] = mapped_column(String(10), nullable=True)
    gender_changes_used: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    gender_changed_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    age: Mapped[int | None] = mapped_column(Integer, nullable=True)
    province: Mapped[str | None] = mapped_column(String(40), nullable=True)
    bio: Mapped[str | None] = mapped_column(String(140), nullable=True)
    photo_file_id: Mapped[str | None] = mapped_column(String(256), nullable=True)
    profile_bonus_claimed: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0", nullable=False)
    renewal_notified_expiry_utc: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    ai_token_shop_day: Mapped[str] = mapped_column(String(10), default="", server_default="")
    ai_token_shop_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    antidelete_pv_notify: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )
    language: Mapped[str | None] = mapped_column(String(5), default="fa")
    created_at: Mapped[datetime | None] = mapped_column(TZDateTime, default=utcnow)
    last_seen_at: Mapped[datetime | None] = mapped_column(TZDateTime, default=utcnow)


class AccountSession(Base):
    __tablename__ = "account_sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    phone_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    session_data_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    api_id_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    api_hash_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_connected: Mapped[bool] = mapped_column(Boolean, default=False)
    last_connected_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    status: Mapped[str | None] = mapped_column(String(20), default="inactive")
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(TZDateTime, default=utcnow)

    __table_args__ = (Index("idx_sess_user", "user_id"),)


class FeatureToggle(Base):
    __tablename__ = "feature_toggles"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    feature_name: Mapped[str] = mapped_column(String(50), nullable=False)
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    config_json: Mapped[dict] = mapped_column(JSONEncodedText(dict), default=dict)
    updated_at: Mapped[datetime | None] = mapped_column(TZDateTime, default=utcnow)

    __table_args__ = (
        UniqueConstraint("user_id", "feature_name", name="uq_feat_user_name"),
        Index("idx_feat_user", "user_id"),
    )


class StorageTarget(Base):
    __tablename__ = "storage_targets"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    feature_name: Mapped[str] = mapped_column(String(50), nullable=False)
    target_type: Mapped[str] = mapped_column(String(20), nullable=False)
    target_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    target_title: Mapped[str | None] = mapped_column(String(255), default="")
    updated_at: Mapped[datetime | None] = mapped_column(TZDateTime, default=utcnow)

    __table_args__ = (
        UniqueConstraint("user_id", "feature_name", name="uq_stor_user_name"),
        Index("idx_stor_user", "user_id"),
    )


class Banner(Base):
    __tablename__ = "banners"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    source_msg_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    interval_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime | None] = mapped_column(TZDateTime, default=utcnow)

    __table_args__ = (
        UniqueConstraint("user_id", "chat_id", "source_msg_id", name="uniq_banner"),
        Index("idx_ban_user", "user_id"),
    )


class AutoResponseRule(Base):
    __tablename__ = "auto_response_rules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    target_user_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    trigger_type: Mapped[str | None] = mapped_column(String(20), default="any_message")
    trigger_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    response_type: Mapped[str | None] = mapped_column(String(20), default="random_from_list")
    response_list: Mapped[list] = mapped_column(JSONEncodedText(list), default=list)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    cooldown_seconds: Mapped[int] = mapped_column(Integer, default=5)
    created_at: Mapped[datetime | None] = mapped_column(TZDateTime, default=utcnow)

    __table_args__ = (
        UniqueConstraint("user_id", "target_user_id", name="uniq_auto_response"),
        Index("idx_rule_user", "user_id"),
    )


class ChannelMonitor(Base):
    """Legacy table preserved for backwards compatibility."""

    __tablename__ = "channel_monitors"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    source_channel_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    source_channel_title: Mapped[str | None] = mapped_column(String(255), default="")
    destination_type: Mapped[str] = mapped_column(String(20), nullable=False)
    destination_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    destination_title: Mapped[str | None] = mapped_column(String(255), default="")
    filter_type: Mapped[str | None] = mapped_column(String(20), default="all")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime | None] = mapped_column(TZDateTime, default=utcnow)

    __table_args__ = (Index("idx_mon_user", "user_id"),)


class SavedMessage(Base):
    __tablename__ = "saved_messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    source_type: Mapped[str] = mapped_column(String(20), nullable=False)
    source_chat_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    source_chat_title: Mapped[str | None] = mapped_column(String(255), default="")
    source_msg_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    original_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    edited_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    media_type: Mapped[str | None] = mapped_column(String(50), nullable=True)
    media_path_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    forwarded_to: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    timestamp: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(TZDateTime, default=utcnow)

    __table_args__ = (
        UniqueConstraint(
            "user_id", "source_type", "source_chat_id", "source_msg_id", name="uniq_saved_msg"
        ),
        Index("idx_saved_user", "user_id"),
        Index("idx_saved_type", "source_type"),
    )


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    action: Mapped[str] = mapped_column(String(50), nullable=False)
    detail: Mapped[str | None] = mapped_column(Text, default="")
    created_at: Mapped[datetime | None] = mapped_column(TZDateTime, default=utcnow)

    __table_args__ = (Index("idx_audit_user", "user_id"),)


class ChannelMonitorRoute(Base):
    __tablename__ = "channel_monitor_routes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    source_channel_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    source_channel_title: Mapped[str | None] = mapped_column(String(255), default="")
    destination_type: Mapped[str] = mapped_column(String(20), nullable=False)
    destination_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    destination_title: Mapped[str | None] = mapped_column(String(255), default="")
    filter_type: Mapped[str | None] = mapped_column(String(20), default="all")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime | None] = mapped_column(TZDateTime, default=utcnow)

    __table_args__ = (
        UniqueConstraint("user_id", "source_channel_id", name="uq_cmr_user_src"),
        Index("idx_cmr_user", "user_id"),
    )


class SubscriptionRequest(Base):
    __tablename__ = "subscription_requests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    plan_key: Mapped[str] = mapped_column(String(20), nullable=False)
    plan_title: Mapped[str | None] = mapped_column(String(50), default="")
    price: Mapped[int] = mapped_column(BigInteger, default=0)
    days: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(20), default="pending")
    receipt_chat_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    receipt_msg_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    receipt_file_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    admin_msg_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    reviewed_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    reject_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(TZDateTime, default=utcnow)
    reviewed_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)

    __table_args__ = (
        Index("idx_subreq_user", "user_id"),
        Index("idx_subreq_status", "status"),
        Index("idx_subreq_created", "created_at"),
        Index(
            "uniq_subreq_pending",
            "user_id",
            unique=True,
            sqlite_where=sa_text("status = 'pending'"),
        ),
    )


class ForwardJob(Base):
    __tablename__ = "forward_jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    src_kind: Mapped[str | None] = mapped_column(String(10), nullable=True)
    src_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    src_hash: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    src_name: Mapped[str | None] = mapped_column(String(255), default="")
    dst_kind: Mapped[str | None] = mapped_column(String(10), nullable=True)
    dst_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    dst_hash: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    dst_name: Mapped[str | None] = mapped_column(String(255), default="")
    mode: Mapped[str | None] = mapped_column(String(20), default="attributed")
    attributed: Mapped[bool] = mapped_column(Boolean, default=True)
    media_only: Mapped[bool] = mapped_column(Boolean, default=False)
    limit_count: Mapped[int] = mapped_column(Integer, default=0)
    last_msg_id: Mapped[int] = mapped_column(BigInteger, default=0)
    sent: Mapped[int] = mapped_column(Integer, default=0)
    skipped: Mapped[int] = mapped_column(Integer, default=0)
    failed: Mapped[int] = mapped_column(Integer, default=0)
    copied: Mapped[int] = mapped_column(Integer, default=0)
    total: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(20), default="running")
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    chat_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    cache_mode: Mapped[bool] = mapped_column(Boolean, default=False)
    capture_media: Mapped[bool] = mapped_column(Boolean, default=False)
    phase: Mapped[str | None] = mapped_column(String(20), default="send")
    captured: Mapped[int] = mapped_column(Integer, default=0)
    cache_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    capture_cursor: Mapped[int] = mapped_column(BigInteger, default=0)
    src_label: Mapped[str | None] = mapped_column(String(255), default="")
    speed: Mapped[str | None] = mapped_column(String(16), default="balanced")
    created_at: Mapped[datetime | None] = mapped_column(TZDateTime, default=utcnow)
    updated_at: Mapped[datetime | None] = mapped_column(TZDateTime, default=utcnow)

    __table_args__ = (
        Index("idx_fwj_user", "user_id"),
        Index("idx_fwj_status", "status"),
        Index(
            "uniq_fwj_running",
            "user_id",
            unique=True,
            sqlite_where=sa_text("status IN ('running', 'paused')"),
        ),
    )


class ForwardCache(Base):
    __tablename__ = "forward_cache"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("forward_jobs.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    src_msg_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    msg_date: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    text: Mapped[str | None] = mapped_column(Text, nullable=True)
    media_kind: Mapped[str | None] = mapped_column(String(20), default="")
    media_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    media_size: Mapped[int] = mapped_column(BigInteger, default=0)
    doc_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    doc_hash: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    file_ref: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    sender_name: Mapped[str | None] = mapped_column(String(255), default="")
    sender_label: Mapped[str | None] = mapped_column(String(100), default="")
    msg_link: Mapped[str | None] = mapped_column(Text, nullable=True)
    sent_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    send_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    cached_at: Mapped[datetime | None] = mapped_column(TZDateTime, default=utcnow)

    __table_args__ = (
        UniqueConstraint("job_id", "src_msg_id", name="uq_fwc_job_msg"),
        Index("idx_fwc_job", "job_id"),
        Index(
            "idx_fwc_pending",
            "job_id",
            "src_msg_id",
            sqlite_where=sa_text("sent_at IS NULL"),
        ),
    )


class UserDirectory(Base):
    __tablename__ = "user_directory"

    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    tg_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    access_hash: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    first_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    username: Mapped[str | None] = mapped_column(Text, nullable=True)
    phone: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_bot: Mapped[bool] = mapped_column(Boolean, default=False)
    msgs: Mapped[int] = mapped_column(Integer, default=0)
    chat_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    source: Mapped[str | None] = mapped_column(Text, nullable=True)
    kind: Mapped[str | None] = mapped_column(Text, default="pv")
    last_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_msg_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    name_history_json: Mapped[list] = mapped_column(
        JSONEncodedText(list), default=list, server_default="[]", nullable=False
    )
    username_history_json: Mapped[list] = mapped_column(
        JSONEncodedText(list), default=list, server_default="[]", nullable=False
    )
    last_interaction_type: Mapped[str | None] = mapped_column(String(24), nullable=True)
    last_chat_title: Mapped[str | None] = mapped_column(String(160), nullable=True)
    first_seen: Mapped[datetime | None] = mapped_column(TZDateTime, default=utcnow)
    last_seen: Mapped[datetime | None] = mapped_column(TZDateTime, default=utcnow)

    __table_args__ = (
        Index("idx_user_directory_user", "user_id", desc("last_seen")),
        Index("idx_user_directory_name", "user_id", "first_name"),
        Index("idx_user_directory_phone", "user_id", "phone"),
    )


class AiProfile(Base):
    __tablename__ = "ai_profiles"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    target_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    target_name: Mapped[str | None] = mapped_column(String(255), default="")
    relationship: Mapped[str | None] = mapped_column(String(30), default="familiar")
    intimacy: Mapped[int] = mapped_column(Integer, default=3)
    tone_level: Mapped[int] = mapped_column(Integer, default=-1)
    reply_length: Mapped[str | None] = mapped_column(String(20), default="")
    emoji_level: Mapped[str | None] = mapped_column(String(20), default="")
    nickname: Mapped[str | None] = mapped_column(String(80), default="")
    red_lines: Mapped[str | None] = mapped_column(Text, default="")
    notes: Mapped[str | None] = mapped_column(Text, default="")
    auto_mode: Mapped[bool] = mapped_column(Boolean, default=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    idle_seconds: Mapped[int] = mapped_column(Integer, default=-1)
    created_at: Mapped[datetime | None] = mapped_column(TZDateTime, default=utcnow)
    updated_at: Mapped[datetime | None] = mapped_column(TZDateTime, default=utcnow)

    __table_args__ = (
        UniqueConstraint("user_id", "target_id", name="uq_ai_prof_user_target"),
        Index("idx_ai_profiles_user", "user_id"),
    )


class AiMemory(Base):
    __tablename__ = "ai_memory"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    target_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    kind: Mapped[str] = mapped_column(String(10), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    is_out: Mapped[bool] = mapped_column(Boolean, default=True)
    source: Mapped[str | None] = mapped_column(String(120), default="")
    status: Mapped[str | None] = mapped_column(String(12), default="approved")
    pinned: Mapped[bool] = mapped_column(Boolean, default=False)
    importance: Mapped[int] = mapped_column(Integer, default=1)
    msg_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(TZDateTime, default=utcnow)

    __table_args__ = (
        Index("idx_ai_mem_lookup", "user_id", "target_id", "kind", "created_at"),
        Index(
            "idx_ai_mem_pinned",
            "user_id",
            "target_id",
            sqlite_where=sa_text("pinned = 1"),
        ),
        Index(
            "uniq_ai_msg",
            "user_id",
            "target_id",
            "msg_id",
            unique=True,
            sqlite_where=sa_text("kind = 'msg' AND msg_id IS NOT NULL"),
        ),
    )


class SystemSetting(Base):
    __tablename__ = "system_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)


class GlobalFeatureFlag(Base):
    __tablename__ = "global_feature_flags"

    feature_key: Mapped[str] = mapped_column(String(32), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    is_point_locked: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0", nullable=False)
    unlock_point_cost: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)


class LoyaltyTier(Base):
    __tablename__ = "loyalty_tiers"

    slug: Mapped[str] = mapped_column(String(16), primary_key=True)
    title_fa: Mapped[str] = mapped_column(String(64), nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, unique=True)
    min_points: Mapped[int] = mapped_column(Integer, nullable=False)
    price_toman: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    token_reward: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    requires_admin_approval: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="1"
    )
    features_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")


class UserFeatureOverride(Base):
    __tablename__ = "user_feature_overrides"
    __table_args__ = (
        UniqueConstraint("user_id", "feature_key", name="uq_user_feature_override"),
        Index("idx_ufo_user", "user_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    feature_key: Mapped[str] = mapped_column(String(32), nullable=False)
    mode: Mapped[str] = mapped_column(String(8), nullable=False)


class LoyaltyUpgradeRequest(Base):
    __tablename__ = "loyalty_upgrade_requests"
    __table_args__ = (
        Index("idx_lur_user_status", "user_id", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    from_tier: Mapped[str] = mapped_column(String(16), nullable=False)
    to_tier: Mapped[str] = mapped_column(String(16), nullable=False)
    points_snapshot: Mapped[int] = mapped_column(Integer, nullable=False)
    activity_points_snapshot: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0"
    )
    points_reserved: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    created_at: Mapped[float] = mapped_column(Float, nullable=False)
    reviewed_at: Mapped[float | None] = mapped_column(Float, nullable=True)


class UserGameStat(Base):
    __tablename__ = "user_game_stats"
    __table_args__ = (
        UniqueConstraint("user_id", "game_key", name="uq_user_game_stat"),
        Index("idx_ugs_user", "user_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    game_key: Mapped[str] = mapped_column(String(32), nullable=False)
    plays_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    wins_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    last_played_at: Mapped[float | None] = mapped_column(Float, nullable=True)


class UserPurchasedFeature(Base):
    __tablename__ = "user_purchased_features"
    __table_args__ = (
        UniqueConstraint("user_id", "feature_key", name="uq_user_purchased_feature"),
        Index("idx_upf_user", "user_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    feature_key: Mapped[str] = mapped_column(String(32), nullable=False)
    points_spent: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    purchased_at: Mapped[float] = mapped_column(Float, nullable=False)


class UserDailyGameStat(Base):
    __tablename__ = "user_daily_game_stats"
    __table_args__ = (
        UniqueConstraint("user_id", "day_key", name="uq_user_daily_game_stat"),
        Index("idx_udgs_user_day", "user_id", "day_key"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    day_key: Mapped[str] = mapped_column(String(10), nullable=False)
    points_earned: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    games_rewarded: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    host_bonuses_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    bonus_cap: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")


class Reminder(Base):
    __tablename__ = "reminders"
    __table_args__ = (
        Index("idx_reminders_status_next_fire", "status", "next_fire_at_utc"),
        Index("idx_reminders_user_status", "user_id", "status"),
        Index("idx_reminders_user_local_id", "user_id", "local_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    local_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    task_text: Mapped[str] = mapped_column(String(350), nullable=False)
    trigger_at_utc: Mapped[datetime] = mapped_column(TZDateTime, nullable=False)
    pre_alert_at_utc: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    pre_alert_sent: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )
    next_fire_at_utc: Mapped[datetime] = mapped_column(TZDateTime, nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), default="pending", server_default="pending", nullable=False
    )
    created_at_utc: Mapped[datetime] = mapped_column(
        TZDateTime, default=utcnow, nullable=False
    )


class ContentPoolItem(Base):
    __tablename__ = "content_pool_items"
    __table_args__ = (
        Index("idx_cp_items_status_id", "status", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    media_type: Mapped[str] = mapped_column(String(16), nullable=False)
    file_id: Mapped[str | None] = mapped_column(String(256), nullable=True)
    text_html: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(
        String(16), default="queued", server_default="queued", nullable=False, index=True
    )
    target_segment: Mapped[str] = mapped_column(
        String(24), default="all", server_default="all", nullable=False
    )
    created_by: Mapped[int] = mapped_column(BigInteger, nullable=False)
    created_at_utc: Mapped[datetime] = mapped_column(
        TZDateTime, default=utcnow, nullable=False
    )
    queued_at_utc: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    sent_at_utc: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    sent_count: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    failed_count: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    last_error: Mapped[str | None] = mapped_column(String(255), nullable=True)


class ContentPoolConfig(Base):
    __tablename__ = "content_pool_config"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    enabled: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )
    schedule_mode: Mapped[str] = mapped_column(
        String(16), default="fixed", server_default="fixed", nullable=False
    )
    interval_hours: Mapped[int] = mapped_column(
        Integer, default=24, server_default="24", nullable=False
    )
    random_min_hours: Mapped[int] = mapped_column(
        Integer, default=12, server_default="12", nullable=False
    )
    random_max_hours: Mapped[int] = mapped_column(
        Integer, default=36, server_default="36", nullable=False
    )
    quiet_start_hour: Mapped[int] = mapped_column(
        Integer, default=23, server_default="23", nullable=False
    )
    quiet_end_hour: Mapped[int] = mapped_column(
        Integer, default=9, server_default="9", nullable=False
    )
    daily_cap: Mapped[int] = mapped_column(
        Integer, default=1, server_default="1", nullable=False
    )
    default_segment: Mapped[str] = mapped_column(
        String(24), default="all", server_default="all", nullable=False
    )
    next_send_at_utc: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    updated_at_utc: Mapped[datetime] = mapped_column(
        TZDateTime, default=utcnow, nullable=False
    )


class BettingSession(Base):
    __tablename__ = "betting_sessions"
    __table_args__ = (
        Index(
            "uq_active_pve_per_user",
            "host_user_id",
            unique=True,
            sqlite_where=sa_text("mode = 'pve' AND status = 'active'"),
        ),
        Index(
            "uq_open_pvp_lobby_per_host",
            "host_user_id",
            unique=True,
            sqlite_where=sa_text("mode = 'pvp' AND status = 'lobby'"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_key: Mapped[str] = mapped_column(
        String(24), unique=True, index=True, nullable=False
    )
    game_type: Mapped[str] = mapped_column(String(16), nullable=False)
    mode: Mapped[str] = mapped_column(String(8), nullable=False)
    host_user_id: Mapped[int] = mapped_column(BigInteger, index=True, nullable=False)
    inline_message_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(
        String(16), default="lobby", server_default="lobby", index=True, nullable=False
    )
    max_players: Mapped[int] = mapped_column(
        Integer, default=1, server_default="1", nullable=False
    )
    base_stake: Mapped[int] = mapped_column(Integer, nullable=False)
    total_pot: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    rake_percent: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    rake_burned: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    winner_user_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    payout_total: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    created_at_utc: Mapped[datetime] = mapped_column(
        TZDateTime, default=utcnow, nullable=False
    )
    updated_at_utc: Mapped[datetime] = mapped_column(
        TZDateTime, default=utcnow, nullable=False
    )
    settled_at_utc: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)


class BettingEntry(Base):
    __tablename__ = "betting_entries"
    __table_args__ = (
        UniqueConstraint("session_id", "user_id", name="uq_bet_entry_session_user"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("betting_sessions.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    user_id: Mapped[int] = mapped_column(BigInteger, index=True, nullable=False)
    stake_amount: Mapped[int] = mapped_column(Integer, nullable=False)
    payout_amount: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    status: Mapped[str] = mapped_column(
        String(16), default="locked", server_default="locked", nullable=False
    )
    created_at_utc: Mapped[datetime] = mapped_column(
        TZDateTime, default=utcnow, nullable=False
    )
    settled_at_utc: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)


class UserDailyBetStat(Base):
    __tablename__ = "user_daily_bet_stats"
    __table_args__ = (
        UniqueConstraint("user_id", "day_key", name="uq_bet_daily_user_day"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True, nullable=False)
    day_key: Mapped[str] = mapped_column(String(10), nullable=False)
    games_played: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    total_wagered: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    total_payout: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    net_profit: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    rake_paid: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )


class UserMissionProgress(Base):
    __tablename__ = "user_missions"
    __table_args__ = (
        UniqueConstraint("user_id", "mission_key", "period_key", name="uq_user_mission_period"),
        Index("idx_user_missions_user_period", "user_id", "period_key"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    mission_key: Mapped[str] = mapped_column(String(32), nullable=False)
    period_key: Mapped[str] = mapped_column(String(10), nullable=False)
    progress: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    target: Mapped[int] = mapped_column(
        Integer, default=1, server_default="1", nullable=False
    )
    coins_awarded: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    bonus_cap_awarded: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    claimed_at_utc: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    updated_at_utc: Mapped[datetime] = mapped_column(
        TZDateTime, default=utcnow, nullable=False
    )


class MutedUser(Base):
    __tablename__ = "muted_users"
    __table_args__ = (
        UniqueConstraint("user_id", "chat_id", "target_tg_id", name="uq_muted_user_chat_target"),
        Index("idx_muted_users_user_chat", "user_id", "chat_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    chat_id: Mapped[int] = mapped_column(BigInteger, index=True, nullable=False)
    target_tg_id: Mapped[int] = mapped_column(BigInteger, index=True, nullable=False)
    target_label: Mapped[str] = mapped_column(
        String(128), default="", server_default="", nullable=False
    )
    chat_title: Mapped[str] = mapped_column(
        String(128), default="", server_default="", nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow, nullable=False)


class WhisperMessage(Base):
    __tablename__ = "whisper_messages"
    __table_args__ = (
        Index("uq_whisper_messages_public_key", "public_key", unique=True),
        Index("idx_whisper_messages_target_tg", "target_telegram_id"),
        Index("idx_whisper_messages_status_cat", "status", "read_at", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    token: Mapped[str] = mapped_column(String(16), unique=True, index=True, nullable=False)
    public_key: Mapped[str | None] = mapped_column(String(24), nullable=True)
    sender_user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    sender_tg_id: Mapped[int] = mapped_column(BigInteger, index=True, nullable=False)
    sender_username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    sender_name: Mapped[str] = mapped_column(
        String(64), default="", server_default="", nullable=False
    )
    target_tg_id: Mapped[int] = mapped_column(BigInteger, index=True, nullable=False)
    target_telegram_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    target_username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    target_name: Mapped[str] = mapped_column(
        String(64), default="", server_default="", nullable=False
    )
    target_label: Mapped[str] = mapped_column(
        String(64), default="", server_default="", nullable=False
    )
    body: Mapped[str] = mapped_column(Text, nullable=False)
    read_count: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    chat_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    inline_message_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(
        String(16), default="active", server_default="active", nullable=False
    )
    read_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    snoopers_json: Mapped[str] = mapped_column(
        Text, default="[]", server_default="[]", nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        TZDateTime, default=utcnow, index=True, nullable=False
    )


class WhisperRecentRecipient(Base):
    __tablename__ = "whisper_recent_recipients"
    __table_args__ = (
        Index("idx_whisper_recent_sender_upd", "sender_telegram_id", "updated_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    sender_telegram_id: Mapped[int] = mapped_column(BigInteger, index=True, nullable=False)
    target_telegram_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    target_username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    target_name: Mapped[str] = mapped_column(
        String(64), default="", server_default="", nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        TZDateTime, default=utcnow, nullable=False
    )


class JoinerScheduledLeave(Base):
    __tablename__ = "joiner_scheduled_leaves"
    __table_args__ = (
        Index("idx_joiner_leaves_status_at", "status", "leave_at"),
        Index("idx_joiner_leaves_user_peer", "user_id", "peer_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    telegram_id: Mapped[int] = mapped_column(BigInteger, index=True, nullable=False)
    peer_id: Mapped[int] = mapped_column(BigInteger, index=True, nullable=False)
    access_hash: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    peer_type: Mapped[str] = mapped_column(
        String(16), default="channel", server_default="channel", nullable=False
    )
    chat_title: Mapped[str] = mapped_column(
        String(128), default="", server_default="", nullable=False
    )
    source_bot_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    leave_at: Mapped[datetime] = mapped_column(TZDateTime, index=True, nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), default="pending", server_default="pending", index=True, nullable=False
    )
    attempts: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    last_error: Mapped[str | None] = mapped_column(String(256), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TZDateTime, default=utcnow, nullable=False
    )


class ChannelMissionClaim(Base):
    __tablename__ = "channel_mission_claims"
    __table_args__ = (
        UniqueConstraint("user_id", "mission_key", name="uq_channel_mission_claim"),
        Index("idx_cmc_user", "user_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    mission_key: Mapped[str] = mapped_column(String(32), nullable=False)
    channel_id: Mapped[str] = mapped_column(
        String(64), default="", server_default="", nullable=False
    )
    coins_awarded: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    claimed_at_utc: Mapped[datetime] = mapped_column(
        TZDateTime, default=utcnow, nullable=False
    )


class AutoBackupSchedule(Base):
    __tablename__ = "auto_backup_schedules"
    __table_args__ = (
        UniqueConstraint("owner_id", "source_chat_id", name="uq_auto_backup_owner_src"),
        Index("idx_auto_backup_due", "is_active", "next_run_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    source_chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    source_title: Mapped[str] = mapped_column(
        String(255), default="", server_default="", nullable=False
    )
    dest_chat_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    dest_title: Mapped[str] = mapped_column(
        String(255), default="", server_default="", nullable=False
    )
    interval_hours: Mapped[int] = mapped_column(
        Integer, default=24, server_default="24", nullable=False
    )
    filters_json: Mapped[dict] = mapped_column(
        JSONEncodedText(dict),
        default=lambda: {
            "text": True,
            "photos": False,
            "videos": False,
            "gifs": False,
            "stickers": False,
        },
        nullable=False,
    )
    last_msg_id: Mapped[int] = mapped_column(
        BigInteger, default=0, server_default="0", nullable=False
    )
    next_run_at: Mapped[datetime] = mapped_column(
        TZDateTime, default=utcnow, nullable=False
    )
    last_run_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    is_active: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="1", nullable=False
    )
    fail_count: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    last_error: Mapped[str | None] = mapped_column(String(256), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TZDateTime, default=utcnow, nullable=False
    )


class CardChallenge(Base):
    __tablename__ = "card_challenges"
    __table_args__ = (
        UniqueConstraint("owner_id", "partner_id", name="uq_card_challenge_owner_partner"),
        Index("idx_card_challenge_owner_status", "owner_id", "status"),
        Index("idx_card_challenge_partner_status", "partner_id", "status"),
        Index("idx_card_challenge_open_timer", "open_panel_last_updated_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, index=True, nullable=False)
    partner_id: Mapped[int] = mapped_column(BigInteger, index=True, nullable=False)
    owner_name: Mapped[str] = mapped_column(
        String(128), default="", server_default="", nullable=False
    )
    partner_name: Mapped[str] = mapped_column(
        String(128), default="", server_default="", nullable=False
    )
    owner_nickname: Mapped[str | None] = mapped_column(String(32), nullable=True)
    partner_nickname: Mapped[str | None] = mapped_column(String(32), nullable=True)
    mode: Mapped[str] = mapped_column(
        String(16), default="couple", server_default="couple", nullable=False
    )
    status: Mapped[str] = mapped_column(
        String(16), default="pending", server_default="pending", nullable=False
    )
    owner_tickets: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    partner_tickets: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    owner_strikes: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    partner_strikes: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    owner_cards_received: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    partner_cards_received: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    challenge_score: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    last_card_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    owner_last_ticket_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    partner_last_ticket_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    open_panel_offender_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    open_panel_victim_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    open_panel_deadline: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    open_panel_inline_msg_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    open_panel_chat_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    open_panel_msg_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    open_panel_last_updated_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TZDateTime, default=utcnow, nullable=False
    )


class CardQuote(Base):
    __tablename__ = "card_quotes"
    __table_args__ = (
        Index("idx_card_quote_challenge_created", "challenge_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    challenge_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("card_challenges.id", ondelete="CASCADE"), index=True, nullable=False
    )
    giver_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    offender_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    note: Mapped[str] = mapped_column(
        String(160), default="", server_default="", nullable=False
    )
    replied_text: Mapped[str] = mapped_column(
        String(220), default="", server_default="", nullable=False
    )
    consumed_ticket: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        TZDateTime, default=utcnow, nullable=False
    )
