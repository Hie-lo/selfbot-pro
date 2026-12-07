"""
SQLite operations with SQLAlchemy async (aiosqlite)
"""

import logging
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import delete, event, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from config import DB_DSN
from database.models import (
    AccountSession,
    AuditLog,
    AutoResponseRule,
    Banner,
    Base,
    ChannelMonitorRoute,
    FeatureToggle,
    SavedMessage,
    StorageTarget,
    User,
)

logger = logging.getLogger("database")

_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None

_ALLOWED_USER_UPDATE_FIELDS = frozenset({
    "phone_enc",
    "phone_hash",
    "first_name",
    "username",
    "plan",
    "plan_expires_at",
    "is_active",
    "is_banned",
    "language",
    "last_seen_at",
})


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _configure_sqlite_connection(dbapi_conn: Any, _connection_record: Any) -> None:
    cursor = dbapi_conn.cursor()
    cursor.execute("PRAGMA foreign_keys = ON")
    cursor.execute("PRAGMA journal_mode = WAL")
    cursor.execute("PRAGMA synchronous = NORMAL")
    cursor.execute("PRAGMA busy_timeout = 5000")
    cursor.execute("PRAGMA temp_store = MEMORY")
    cursor.execute("PRAGMA cache_size = -4000")  # ~4 MB page cache
    cursor.close()


def _to_dict(obj: Base) -> dict[str, Any]:
    return {col.key: getattr(obj, col.key) for col in obj.__table__.columns}


async def init_db() -> None:
    global _engine, _session_factory
    logger.info("Connecting to SQLite database...")
    _engine = create_async_engine(
        DB_DSN,
        echo=False,
        connect_args={"timeout": 15},
    )
    event.listen(_engine.sync_engine, "connect", _configure_sqlite_connection)
    _session_factory = async_sessionmaker(
        _engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    async with _engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    logger.info("Database ready")


async def close_db() -> None:
    global _engine, _session_factory
    if _engine:
        await _engine.dispose()
        _engine = None
        _session_factory = None
        logger.info("Database closed")


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    if not _session_factory:
        raise RuntimeError("Database not initialized")
    return _session_factory


# ═══════ Users ═══════


async def create_user(
    telegram_id: int, first_name: str = "", username: str = ""
) -> dict[str, Any]:
    factory = get_session_factory()
    now = _utc_now()
    async with factory() as session:
        stmt = (
            sqlite_insert(User)
            .values(
                telegram_id=telegram_id,
                first_name=first_name,
                username=username,
                created_at=now,
                last_seen_at=now,
            )
            .on_conflict_do_update(
                index_elements=[User.telegram_id],
                set_={
                    "first_name": first_name,
                    "username": username,
                    "last_seen_at": now,
                },
            )
            .returning(User)
        )
        row = (await session.execute(stmt)).scalar_one()
        await session.commit()
        return _to_dict(row)


async def get_user(telegram_id: int) -> dict[str, Any] | None:
    factory = get_session_factory()
    async with factory() as session:
        row = (
            await session.execute(
                select(User).where(User.telegram_id == telegram_id)
            )
        ).scalar_one_or_none()
        return _to_dict(row) if row else None


async def update_user(telegram_id: int, **kwargs: Any) -> None:
    if not kwargs:
        return
    invalid = set(kwargs) - _ALLOWED_USER_UPDATE_FIELDS
    if invalid:
        raise ValueError(f"Invalid user fields: {sorted(invalid)}")
    factory = get_session_factory()
    async with factory() as session:
        await session.execute(
            update(User).where(User.telegram_id == telegram_id).values(**kwargs)
        )
        await session.commit()


async def get_all_active_users() -> list[dict[str, Any]]:
    factory = get_session_factory()
    async with factory() as session:
        rows = (
            await session.execute(
                select(User).where(
                    User.is_active.is_(True),
                    User.is_banned.is_(False),
                )
            )
        ).scalars().all()
        return [_to_dict(r) for r in rows]


# ═══════ Sessions ═══════


async def save_session(
    user_id: int,
    phone_hash: str,
    session_data_enc: str,
    api_id_enc: str,
    api_hash_enc: str,
) -> dict[str, Any]:
    factory = get_session_factory()
    now = _utc_now()
    async with factory() as session:
        stmt = (
            sqlite_insert(AccountSession)
            .values(
                user_id=user_id,
                phone_hash=phone_hash,
                session_data_enc=session_data_enc,
                api_id_enc=api_id_enc,
                api_hash_enc=api_hash_enc,
                status="active",
                is_connected=False,
                error_message=None,
                created_at=now,
            )
            .on_conflict_do_update(
                index_elements=[AccountSession.user_id],
                set_={
                    "phone_hash": phone_hash,
                    "session_data_enc": session_data_enc,
                    "api_id_enc": api_id_enc,
                    "api_hash_enc": api_hash_enc,
                    "status": "active",
                    "is_connected": False,
                    "error_message": None,
                },
            )
            .returning(AccountSession)
        )
        row = (await session.execute(stmt)).scalar_one_or_none()
        await session.commit()
        return _to_dict(row) if row else {}


async def get_session(user_id: int) -> dict[str, Any] | None:
    factory = get_session_factory()
    async with factory() as session:
        row = (
            await session.execute(
                select(AccountSession).where(AccountSession.user_id == user_id)
            )
        ).scalar_one_or_none()
        return _to_dict(row) if row else None


async def update_session_status(
    user_id: int, status: str, error_msg: str | None = None
) -> None:
    factory = get_session_factory()
    is_connected = status == "connected"
    values: dict[str, Any] = {
        "status": status,
        "error_message": error_msg,
        "is_connected": is_connected,
    }
    if is_connected:
        values["last_connected_at"] = _utc_now()
    async with factory() as session:
        await session.execute(
            update(AccountSession)
            .where(AccountSession.user_id == user_id)
            .values(**values)
        )
        await session.commit()


async def delete_session(user_id: int) -> None:
    factory = get_session_factory()
    async with factory() as session:
        await session.execute(
            delete(AccountSession).where(AccountSession.user_id == user_id)
        )
        await session.commit()


async def get_all_active_sessions() -> list[dict[str, Any]]:
    factory = get_session_factory()
    async with factory() as session:
        stmt = (
            select(
                AccountSession,
                User.telegram_id,
                User.plan,
                User.plan_expires_at,
                User.is_banned,
            )
            .join(User, AccountSession.user_id == User.id)
            .where(
                AccountSession.status.in_(("active", "connected")),
                User.is_active.is_(True),
                User.is_banned.is_(False),
            )
        )
        rows = (await session.execute(stmt)).all()
        result: list[dict[str, Any]] = []
        for sess_obj, telegram_id, plan, plan_expires_at, is_banned in rows:
            d = _to_dict(sess_obj)
            d["telegram_id"] = telegram_id
            d["plan"] = plan
            d["plan_expires_at"] = plan_expires_at
            d["is_banned"] = is_banned
            result.append(d)
        return result


# ═══════ Features ═══════


async def set_feature(
    user_id: int,
    feature_name: str,
    is_enabled: bool,
    config_json: dict[str, Any] | None = None,
) -> None:
    factory = get_session_factory()
    cfg = config_json if config_json is not None else {}
    now = _utc_now()
    async with factory() as session:
        stmt = (
            sqlite_insert(FeatureToggle)
            .values(
                user_id=user_id,
                feature_name=feature_name,
                is_enabled=is_enabled,
                config_json=cfg,
                updated_at=now,
            )
            .on_conflict_do_update(
                index_elements=[FeatureToggle.user_id, FeatureToggle.feature_name],
                set_={
                    "is_enabled": is_enabled,
                    "config_json": cfg,
                    "updated_at": now,
                },
            )
        )
        await session.execute(stmt)
        await session.commit()


async def get_features(user_id: int) -> list[dict[str, Any]]:
    factory = get_session_factory()
    async with factory() as session:
        rows = (
            await session.execute(
                select(FeatureToggle).where(FeatureToggle.user_id == user_id)
            )
        ).scalars().all()
        return [_to_dict(r) for r in rows]


async def is_feature_enabled(user_id: int, feature_name: str) -> bool:
    factory = get_session_factory()
    async with factory() as session:
        val = (
            await session.execute(
                select(FeatureToggle.is_enabled).where(
                    FeatureToggle.user_id == user_id,
                    FeatureToggle.feature_name == feature_name,
                )
            )
        ).scalar_one_or_none()
        return bool(val)


# ═══════ Storage Targets ═══════


async def set_storage_target(
    user_id: int,
    feature_name: str,
    target_type: str,
    target_id: int,
    target_title: str = "",
) -> None:
    factory = get_session_factory()
    now = _utc_now()
    async with factory() as session:
        stmt = (
            sqlite_insert(StorageTarget)
            .values(
                user_id=user_id,
                feature_name=feature_name,
                target_type=target_type,
                target_id=target_id,
                target_title=target_title,
                updated_at=now,
            )
            .on_conflict_do_update(
                index_elements=[StorageTarget.user_id, StorageTarget.feature_name],
                set_={
                    "target_type": target_type,
                    "target_id": target_id,
                    "target_title": target_title,
                    "updated_at": now,
                },
            )
        )
        await session.execute(stmt)
        await session.commit()


async def get_storage_target(
    user_id: int, feature_name: str
) -> dict[str, Any] | None:
    factory = get_session_factory()
    async with factory() as session:
        row = (
            await session.execute(
                select(StorageTarget).where(
                    StorageTarget.user_id == user_id,
                    StorageTarget.feature_name == feature_name,
                )
            )
        ).scalar_one_or_none()
        return _to_dict(row) if row else None


# ═══════ Audit ═══════


async def audit_log(
    user_id: int | None, action: str, detail: str = ""
) -> None:
    factory = get_session_factory()
    async with factory() as session:
        session.add(AuditLog(user_id=user_id, action=action, detail=detail))
        await session.commit()


# ═══════ Channel Monitor Routes ═══════


async def set_channel_route(
    user_id: int,
    source_channel_id: int,
    source_title: str,
    dest_type: str,
    dest_id: int,
    dest_title: str = "",
    filter_type: str = "all",
) -> None:
    factory = get_session_factory()
    async with factory() as session:
        stmt = (
            sqlite_insert(ChannelMonitorRoute)
            .values(
                user_id=user_id,
                source_channel_id=source_channel_id,
                source_channel_title=source_title,
                destination_type=dest_type,
                destination_id=dest_id,
                destination_title=dest_title,
                filter_type=filter_type,
                created_at=_utc_now(),
            )
            .on_conflict_do_update(
                index_elements=[
                    ChannelMonitorRoute.user_id,
                    ChannelMonitorRoute.source_channel_id,
                ],
                set_={
                    "source_channel_title": source_title,
                    "destination_type": dest_type,
                    "destination_id": dest_id,
                    "destination_title": dest_title,
                    "filter_type": filter_type,
                },
            )
        )
        await session.execute(stmt)
        await session.commit()


async def get_channel_routes(user_id: int) -> list[dict[str, Any]]:
    factory = get_session_factory()
    async with factory() as session:
        rows = (
            await session.execute(
                select(ChannelMonitorRoute).where(
                    ChannelMonitorRoute.user_id == user_id,
                    ChannelMonitorRoute.is_active.is_(True),
                )
            )
        ).scalars().all()
        return [_to_dict(r) for r in rows]


async def delete_channel_route(user_id: int, source_channel_id: int) -> None:
    factory = get_session_factory()
    async with factory() as session:
        await session.execute(
            delete(ChannelMonitorRoute).where(
                ChannelMonitorRoute.user_id == user_id,
                ChannelMonitorRoute.source_channel_id == source_channel_id,
            )
        )
        await session.commit()


async def get_all_channel_routes(user_id: int) -> list[dict[str, Any]]:
    """همه مسیرها شامل غیرفعال‌ها"""
    factory = get_session_factory()
    async with factory() as session:
        rows = (
            await session.execute(
                select(ChannelMonitorRoute)
                .where(ChannelMonitorRoute.user_id == user_id)
                .order_by(ChannelMonitorRoute.created_at)
            )
        ).scalars().all()
        return [_to_dict(r) for r in rows]


async def toggle_channel_route(user_id: int, source_channel_id: int) -> bool:
    """تغییر وضعیت فعال/غیرفعال — خروجی: وضعیت جدید"""
    factory = get_session_factory()
    async with factory() as session:
        val = (
            await session.execute(
                update(ChannelMonitorRoute)
                .where(
                    ChannelMonitorRoute.user_id == user_id,
                    ChannelMonitorRoute.source_channel_id == source_channel_id,
                )
                .values(is_active=~ChannelMonitorRoute.is_active)
                .returning(ChannelMonitorRoute.is_active)
            )
        ).scalar_one_or_none()
        await session.commit()
        return bool(val) if val is not None else False


# ═══════ Banners ═══════


async def save_banner(user_id: int, chat_id: int, msg_id: int, interval: int) -> None:
    factory = get_session_factory()
    async with factory() as session:
        stmt = (
            sqlite_insert(Banner)
            .values(
                user_id=user_id,
                chat_id=chat_id,
                source_msg_id=msg_id,
                interval_seconds=interval,
                is_active=True,
                created_at=_utc_now(),
            )
            .on_conflict_do_update(
                index_elements=[Banner.user_id, Banner.chat_id, Banner.source_msg_id],
                set_={"interval_seconds": interval, "is_active": True},
            )
        )
        await session.execute(stmt)
        await session.commit()


async def get_banners_for_chat(user_id: int, chat_id: int) -> list[dict[str, Any]]:
    factory = get_session_factory()
    async with factory() as session:
        rows = (
            await session.execute(
                select(Banner).where(
                    Banner.user_id == user_id,
                    Banner.chat_id == chat_id,
                    Banner.is_active.is_(True),
                )
            )
        ).scalars().all()
        return [_to_dict(r) for r in rows]


async def get_all_banners(user_id: int) -> list[dict[str, Any]]:
    factory = get_session_factory()
    async with factory() as session:
        rows = (
            await session.execute(
                select(Banner).where(
                    Banner.user_id == user_id,
                    Banner.is_active.is_(True),
                )
            )
        ).scalars().all()
        return [_to_dict(r) for r in rows]


async def clear_banners(user_id: int, chat_id: int) -> None:
    factory = get_session_factory()
    async with factory() as session:
        await session.execute(
            delete(Banner).where(
                Banner.user_id == user_id,
                Banner.chat_id == chat_id,
            )
        )
        await session.commit()


async def deactivate_banner(user_id: int, chat_id: int, msg_id: int) -> None:
    factory = get_session_factory()
    async with factory() as session:
        await session.execute(
            delete(Banner).where(
                Banner.user_id == user_id,
                Banner.chat_id == chat_id,
                Banner.source_msg_id == msg_id,
            )
        )
        await session.commit()


# ═══════ Saved Messages Record ═══════


async def save_message_record(
    user_id: int,
    source_type: str,
    chat_id: int,
    chat_title: str,
    msg_id: int,
    text: str,
    media_type: str | None = None,
    media_path: str | None = None,
) -> bool:
    """
    ذخیره پیام با جلوگیری قطعی از تکراری‌ها.
    خروجی:
      True  = رکورد جدید اضافه شد
      False = رکورد تکراری بود
    """
    factory = get_session_factory()
    now = _utc_now()
    async with factory() as session:
        stmt = (
            sqlite_insert(SavedMessage)
            .values(
                user_id=user_id,
                source_type=source_type,
                source_chat_id=chat_id,
                source_chat_title=chat_title,
                source_msg_id=msg_id,
                original_text=text,
                media_type=media_type,
                media_path_enc=media_path or "",
                timestamp=now,
                created_at=now,
            )
            .on_conflict_do_nothing(
                index_elements=[
                    SavedMessage.user_id,
                    SavedMessage.source_type,
                    SavedMessage.source_chat_id,
                    SavedMessage.source_msg_id,
                ]
            )
            .returning(SavedMessage.id)
        )
        inserted_id = (await session.execute(stmt)).scalar_one_or_none()
        await session.commit()
        return inserted_id is not None


# ═══════ Auto Response Rules ═══════


async def save_auto_response_rule(
    user_id: int, target_user_id: int, response_list: list[str]
) -> None:
    factory = get_session_factory()
    async with factory() as session:
        stmt = (
            sqlite_insert(AutoResponseRule)
            .values(
                user_id=user_id,
                target_user_id=target_user_id,
                response_list=response_list,
                is_active=True,
                created_at=_utc_now(),
            )
            .on_conflict_do_update(
                index_elements=[
                    AutoResponseRule.user_id,
                    AutoResponseRule.target_user_id,
                ],
                set_={"response_list": response_list, "is_active": True},
            )
        )
        await session.execute(stmt)
        await session.commit()


async def get_auto_response_rules(user_id: int) -> list[dict[str, Any]]:
    factory = get_session_factory()
    async with factory() as session:
        rows = (
            await session.execute(
                select(AutoResponseRule).where(
                    AutoResponseRule.user_id == user_id,
                    AutoResponseRule.is_active.is_(True),
                )
            )
        ).scalars().all()
        return [_to_dict(r) for r in rows]


async def delete_auto_response_rule(user_id: int, target_user_id: int) -> None:
    factory = get_session_factory()
    async with factory() as session:
        await session.execute(
            delete(AutoResponseRule).where(
                AutoResponseRule.user_id == user_id,
                AutoResponseRule.target_user_id == target_user_id,
            )
        )
        await session.commit()
