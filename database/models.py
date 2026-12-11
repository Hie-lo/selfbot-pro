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
