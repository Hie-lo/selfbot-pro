"""
موتور اصلی
"""

import asyncio
import logging
from database import db
from core.crypto import decrypt
from core.client_manager import reconnect_client, disconnect_all
from core.plugin_manager import load_plugins_for_user, unload_all

logger = logging.getLogger("engine")

_RECONNECT_CONCURRENCY = 4


async def _reconnect_one(session_row: dict, sem: asyncio.Semaphore) -> bool:
    user_id = session_row["user_id"]
    async with sem:
        try:
            session_string = decrypt(session_row["session_data_enc"])
            client = await reconnect_client(
                user_db_id=user_id,
                session_string=session_string,
            )
            if client:
                await db.update_session_status(user_id, "connected")
                await load_plugins_for_user(user_id, client)
                return True
            await db.update_session_status(user_id, "expired", "Session expired")
            return False
        except Exception as e:
            logger.error(f"Reconnect failed user {user_id}: {e}")
            await db.update_session_status(user_id, "error", str(e)[:200])
            return False


async def startup():
    """اتصال مجدد همزمان با سقف محدود + بارگذاری پلاگین‌ها"""
    logger.info("Starting engine...")
    sessions = await db.get_all_active_sessions()
    if not sessions:
        logger.info("Engine: 0/0 clients connected")
        return

    sem = asyncio.Semaphore(_RECONNECT_CONCURRENCY)
    results = await asyncio.gather(
        *(_reconnect_one(s, sem) for s in sessions),
        return_exceptions=False,
    )
    connected = sum(1 for ok in results if ok)
    logger.info(f"Engine: {connected}/{len(sessions)} clients connected")


async def shutdown():
    """خاموش کردن تمیز"""
    logger.info("Shutting down...")
    await unload_all()
    await disconnect_all()
    await db.close_db()
    logger.info("Engine stopped")
