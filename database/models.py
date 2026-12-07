"""
SQLAlchemy ORM models for SQLite (async via aiosqlite)
"""

import json
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.types import TypeDecorator


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class TZDateTime(TypeDecorator):
    """Stores UTC datetimes and guarantees timezone-aware UTC on read for SQLite."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Any) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    def process_result_value(self, value: datetime | None, dialect: Any) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


class JSONEncodedText(TypeDecorator):
    """Serializes Python dict/list values as compact UTF-8 JSON TEXT for SQLite."""

    impl = Text
    cache_ok = True

    def __init__(self, default_type: type = dict) -> None:
        super().__init__()
        self._default_type = default_type

    def process_bind_param(self, value: Any, dialect: Any) -> str:
        if value is None:
            value = self._default_type()
        elif isinstance(value, str):
            # Validate string is JSON before storing as-is
            json.loads(value)
            return value
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))

    def process_result_value(self, value: str | None, dialect: Any) -> Any:
        if not value:
            return self._default_type()
        if isinstance(value, (dict, list)):
            return value
        try:
            return json.loads(value)
        except (ValueError, TypeError):
            return self._default_type()


class Base(DeclarativeBase):
    pass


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
    first_name: Mapped[str] = mapped_column(String(255), default="", server_default="")
    username: Mapped[str] = mapped_column(String(255), default="", server_default="")
    plan: Mapped[str] = mapped_column(String(20), default="free", server_default="free")
    plan_expires_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    is_banned: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    language: Mapped[str] = mapped_column(String(5), default="fa", server_default="fa")
    created_at: Mapped[datetime] = mapped_column(
        TZDateTime, default=_utc_now, server_default=func.current_timestamp()
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        TZDateTime, default=_utc_now, server_default=func.current_timestamp()
    )


class AccountSession(Base):
    __tablename__ = "account_sessions"
    __table_args__ = (
        Index("idx_sess_user", "user_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    phone_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    session_data_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    api_id_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    api_hash_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_connected: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    last_connected_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="inactive", server_default="inactive")
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TZDateTime, default=_utc_now, server_default=func.current_timestamp()
    )


class FeatureToggle(Base):
    __tablename__ = "feature_toggles"
    __table_args__ = (
        UniqueConstraint("user_id", "feature_name", name="uq_feat_user_name"),
        Index("idx_feat_user", "user_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    feature_name: Mapped[str] = mapped_column(String(50), nullable=False)
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    config_json: Mapped[dict] = mapped_column(
        JSONEncodedText(dict), default=dict, server_default="{}"
    )
    updated_at: Mapped[datetime] = mapped_column(
        TZDateTime, default=_utc_now, onupdate=_utc_now, server_default=func.current_timestamp()
    )


class StorageTarget(Base):
    __tablename__ = "storage_targets"
    __table_args__ = (
        UniqueConstraint("user_id", "feature_name", name="uq_stor_user_name"),
        Index("idx_stor_user", "user_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    feature_name: Mapped[str] = mapped_column(String(50), nullable=False)
    target_type: Mapped[str] = mapped_column(String(20), nullable=False)
    target_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    target_title: Mapped[str] = mapped_column(String(255), default="", server_default="")
    updated_at: Mapped[datetime] = mapped_column(
        TZDateTime, default=_utc_now, onupdate=_utc_now, server_default=func.current_timestamp()
    )


class Banner(Base):
    __tablename__ = "banners"
    __table_args__ = (
        UniqueConstraint("user_id", "chat_id", "source_msg_id", name="uq_ban_user_chat_msg"),
        Index("idx_ban_user", "user_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    source_msg_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    interval_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    created_at: Mapped[datetime] = mapped_column(
        TZDateTime, default=_utc_now, server_default=func.current_timestamp()
    )


class AutoResponseRule(Base):
    __tablename__ = "auto_response_rules"
    __table_args__ = (
        UniqueConstraint("user_id", "target_user_id", name="uq_rule_user_target"),
        Index("idx_rule_user", "user_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    target_user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    trigger_type: Mapped[str] = mapped_column(
        String(20), default="any_message", server_default="any_message"
    )
    trigger_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    response_type: Mapped[str] = mapped_column(
        String(20), default="random_from_list", server_default="random_from_list"
    )
    response_list: Mapped[list] = mapped_column(
        JSONEncodedText(list), default=list, server_default="[]"
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    cooldown_seconds: Mapped[int] = mapped_column(Integer, default=5, server_default="5")
    created_at: Mapped[datetime] = mapped_column(
        TZDateTime, default=_utc_now, server_default=func.current_timestamp()
    )


class SavedMessage(Base):
    __tablename__ = "saved_messages"
    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "source_type",
            "source_chat_id",
            "source_msg_id",
            name="uq_saved_user_source_msg",
        ),
        Index("idx_saved_user", "user_id"),
        Index("idx_saved_type", "source_type"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    source_type: Mapped[str] = mapped_column(String(20), nullable=False)
    source_chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    source_chat_title: Mapped[str] = mapped_column(String(255), default="", server_default="")
    source_msg_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    original_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    edited_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    media_type: Mapped[str | None] = mapped_column(String(50), nullable=True)
    media_path_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    forwarded_to: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    timestamp: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TZDateTime, default=_utc_now, server_default=func.current_timestamp()
    )


class AuditLog(Base):
    __tablename__ = "audit_logs"
    __table_args__ = (
        Index("idx_audit_user", "user_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    action: Mapped[str] = mapped_column(String(50), nullable=False)
    detail: Mapped[str] = mapped_column(Text, default="", server_default="")
    created_at: Mapped[datetime] = mapped_column(
        TZDateTime, default=_utc_now, server_default=func.current_timestamp()
    )


class ChannelMonitorRoute(Base):
    __tablename__ = "channel_monitor_routes"
    __table_args__ = (
        UniqueConstraint("user_id", "source_channel_id", name="uq_cmr_user_source"),
        Index("idx_cmr_user", "user_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    source_channel_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    source_channel_title: Mapped[str] = mapped_column(String(255), default="", server_default="")
    destination_type: Mapped[str] = mapped_column(String(20), nullable=False)
    destination_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    destination_title: Mapped[str] = mapped_column(String(255), default="", server_default="")
    filter_type: Mapped[str] = mapped_column(String(20), default="all", server_default="all")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    created_at: Mapped[datetime] = mapped_column(
        TZDateTime, default=_utc_now, server_default=func.current_timestamp()
    )
