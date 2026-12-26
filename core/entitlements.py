"""
Fail-closed Feature Entitlement Engine with bounded in-memory LRU+TTL cache.

Canonical user identifier everywhere in this module is `user_id: int` = `users.id`
(SQLite primary key), NEVER `telegram_id`.
"""

from __future__ import annotations

import time
from collections import OrderedDict
from dataclasses import dataclass

from config import ADMIN_TELEGRAM_ID
from core.feature_registry import FEATURES, get_feature, list_controllable_features
from database import db

_CACHE_MAX_USERS = 500
_CACHE_TTL_SECONDS = 300.0
_ADMIN_ONLY_FEATURES: frozenset[str] = frozenset({"emoji_id"})


@dataclass(frozen=True, slots=True)
class _UserEntitlementSnapshot:
    loaded_at: float
    exists: bool
    is_admin: bool
    tier_slug: str
    global_flags: dict[str, tuple[bool, bool, int]]
    tier_features: dict[str, bool]
    overrides: dict[str, str]
    purchased_features: frozenset[str]


_MISSING_USER_SNAPSHOT = _UserEntitlementSnapshot(
    loaded_at=0.0,
    exists=False,
    is_admin=False,
    tier_slug="",
    global_flags={},
    tier_features={},
    overrides={},
    purchased_features=frozenset(),
)

_CACHE: OrderedDict[int, _UserEntitlementSnapshot] = OrderedDict()


def invalidate_user(user_id: int) -> None:
    """Evict a single user's cached entitlement snapshot (keyed by users.id)."""
    _CACHE.pop(int(user_id), None)


def invalidate_all() -> None:
    """Clear the entire entitlement cache."""
    _CACHE.clear()


def _on_entitlement_change(user_id: int | None) -> None:
    if user_id is None:
        invalidate_all()
    else:
        invalidate_user(user_id)


db.register_entitlement_invalidator(_on_entitlement_change)


def _get_cached_snapshot(user_id: int) -> _UserEntitlementSnapshot | None:
    snap = _CACHE.get(user_id)
    if snap is None:
        return None
    if (time.monotonic() - snap.loaded_at) > _CACHE_TTL_SECONDS:
        _CACHE.pop(user_id, None)
        return None
    _CACHE.move_to_end(user_id)
    return snap


def _put_cached_snapshot(user_id: int, snap: _UserEntitlementSnapshot) -> None:
    _CACHE[user_id] = snap
    _CACHE.move_to_end(user_id)
    while len(_CACHE) > _CACHE_MAX_USERS:
        _CACHE.popitem(last=False)


async def _load_snapshot(user_id: int) -> _UserEntitlementSnapshot:
    cached = _get_cached_snapshot(user_id)
    if cached is not None:
        return cached

    user = await db.get_user_by_db_id(user_id)
    if user is None:
        return _MISSING_USER_SNAPSHOT

    is_admin = bool(
        ADMIN_TELEGRAM_ID
        and user.get("telegram_id") is not None
        and int(user["telegram_id"]) == int(ADMIN_TELEGRAM_ID)
    )
    raw_flags = await db.list_global_feature_flags_full()
    global_flags: dict[str, tuple[bool, bool, int]] = {
        str(k): (
            bool(v.get("enabled", True)),
            bool(v.get("is_point_locked", False)),
            int(v.get("unlock_point_cost") or 0),
        )
        for k, v in raw_flags.items()
    }
    overrides = await db.get_user_feature_overrides(user_id)
    purchased = frozenset(await db.get_user_purchased_features(user_id))
    tier_slug = str(user.get("tier_slug") or "")
    tier = await db.get_tier(tier_slug) if tier_slug else None
    raw_tier_features = tier.get("features") if isinstance(tier, dict) else {}
    tier_features = (
        {str(k): bool(v) for k, v in raw_tier_features.items()}
        if isinstance(raw_tier_features, dict)
        else {}
    )

    snap = _UserEntitlementSnapshot(
        loaded_at=time.monotonic(),
        exists=True,
        is_admin=is_admin,
        tier_slug=tier_slug,
        global_flags=global_flags,
        tier_features=tier_features,
        overrides=overrides,
        purchased_features=purchased,
    )
    _put_cached_snapshot(user_id, snap)
    return snap


def _resolve_from_snapshot(
    snap: _UserEntitlementSnapshot, feature_key: str
) -> dict[str, object]:
    """
    Evaluate entitlement strictly in fail-closed precedence order:
      1) Unknown feature_key -> False
      2) is_core -> True
      3) Missing user -> False
      4) Admin -> True (source='admin')
      5) Global Kill-Switch (enabled=False) -> False (source='global_disabled')
      6) User Override ('allow' -> True, 'deny' -> False)
      7) Tier Template (False -> source='tier', never leaks 'point_locked')
      8) Global Point-Lock (purchased -> True/'purchased', else False/'point_locked')
      9) Otherwise -> True (source='tier')
    """
    meta = get_feature(feature_key)
    if meta is None:
        return {
            "allowed": False,
            "source": "unknown",
            "override_mode": None,
            "unlock_point_cost": 0,
        }

    if meta.is_core:
        return {
            "allowed": True,
            "source": "core",
            "override_mode": None,
            "unlock_point_cost": 0,
        }

    if not snap.exists:
        return {
            "allowed": False,
            "source": "missing_user",
            "override_mode": None,
            "unlock_point_cost": 0,
        }

    override_mode = snap.overrides.get(feature_key)
    gf_enabled, gf_point_locked, gf_cost = snap.global_flags.get(
        feature_key, (True, False, 0)
    )

    if snap.is_admin:
        return {
            "allowed": True,
            "source": "admin",
            "override_mode": override_mode,
            "unlock_point_cost": gf_cost,
        }

    if not gf_enabled:
        return {
            "allowed": False,
            "source": "global_disabled",
            "override_mode": override_mode,
            "unlock_point_cost": gf_cost,
        }

    if override_mode == "allow":
        return {
            "allowed": True,
            "source": "override_allow",
            "override_mode": "allow",
            "unlock_point_cost": gf_cost,
        }
    if override_mode == "deny":
        return {
            "allowed": False,
            "source": "override_deny",
            "override_mode": "deny",
            "unlock_point_cost": gf_cost,
        }

    if not bool(snap.tier_features.get(feature_key, False)):
        return {
            "allowed": False,
            "source": "tier",
            "override_mode": None,
            "unlock_point_cost": gf_cost,
        }

    if gf_point_locked:
        if feature_key in snap.purchased_features:
            return {
                "allowed": True,
                "source": "purchased",
                "override_mode": None,
                "unlock_point_cost": gf_cost,
            }
        return {
            "allowed": False,
            "source": "point_locked",
            "override_mode": None,
            "unlock_point_cost": gf_cost,
        }

    return {
        "allowed": True,
        "source": "tier",
        "override_mode": None,
        "unlock_point_cost": gf_cost,
    }


async def can_access_games_for_free(user: dict | None) -> bool:
    """
    بررسی دسترسی رایگان (فقط برای بخش بازی‌ها) هنگام فعال‌بودن کمپین ادمین.
    کاربران مسدود همیشه رد می‌شوند؛ قابلیت‌های غیربازی هرگز با این فلگ باز نمی‌شوند.
    """
    if user is not None and bool(user.get("is_banned")):
        return False
    return await db.is_free_games_without_session_enabled()


async def is_feature_allowed(user_id: int, feature_key: str) -> bool:
    """Return True iff canonical user `users.id` is entitled to `feature_key`."""
    meta = get_feature(feature_key)
    if meta is None:
        return False
    if meta.is_core:
        return True
    snap = await _load_snapshot(int(user_id))
    return bool(_resolve_from_snapshot(snap, feature_key)["allowed"])


async def get_effective_features(user_id: int) -> set[str]:
    """Return the set of all feature keys allowed for canonical user `users.id`."""
    snap = await _load_snapshot(int(user_id))
    return {
        key
        for key in FEATURES
        if _resolve_from_snapshot(snap, key)["allowed"]
    }


async def get_feature_resolution_detail(
    user_id: int, feature_key: str
) -> dict[str, object]:
    """Return detailed resolution payload: {allowed, source, override_mode, unlock_point_cost}."""
    meta = get_feature(feature_key)
    if meta is None:
        return {
            "allowed": False,
            "source": "unknown",
            "override_mode": None,
            "unlock_point_cost": 0,
        }
    if meta.is_core:
        return {
            "allowed": True,
            "source": "core",
            "override_mode": None,
            "unlock_point_cost": 0,
        }
    snap = await _load_snapshot(int(user_id))
    return _resolve_from_snapshot(snap, feature_key)


async def list_purchasable_features(user_id: int) -> list[dict]:
    """Return controllable non-admin features currently in `point_locked` state for `users.id`."""
    snap = await _load_snapshot(int(user_id))
    if not snap.exists:
        return []
    out: list[dict] = []
    for meta in list_controllable_features():
        if meta.key in _ADMIN_ONLY_FEATURES:
            continue
        detail = _resolve_from_snapshot(snap, meta.key)
        if detail.get("source") == "point_locked":
            out.append({
                "feature_key": meta.key,
                "title_fa": meta.title_fa,
                "unlock_point_cost": int(detail.get("unlock_point_cost") or 0),
            })
    return out
