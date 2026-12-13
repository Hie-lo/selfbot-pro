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
from core.feature_registry import FEATURES, get_feature
from database import db

_CACHE_MAX_USERS = 500
_CACHE_TTL_SECONDS = 300.0


@dataclass(frozen=True, slots=True)
class _UserEntitlementSnapshot:
    loaded_at: float
    exists: bool
    is_admin: bool
    tier_slug: str
    global_flags: dict[str, bool]
    tier_features: dict[str, bool]
    overrides: dict[str, str]


_MISSING_USER_SNAPSHOT = _UserEntitlementSnapshot(
    loaded_at=0.0,
    exists=False,
    is_admin=False,
    tier_slug="",
    global_flags={},
    tier_features={},
    overrides={},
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
    global_flags = await db.get_global_feature_flags()
    overrides = await db.get_user_feature_overrides(user_id)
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
    )
    _put_cached_snapshot(user_id, snap)
    return snap


def _resolve_from_snapshot(
    snap: _UserEntitlementSnapshot, feature_key: str
) -> dict[str, object]:
    """
    Evaluate entitlement strictly in precedence order (fail-closed):
      1) Unknown feature_key -> False
      2) is_core -> True
      3) Missing user -> False
      4) Admin -> True
      5) Global Kill-Switch (False) -> False
      6) User Override ('allow' -> True, 'deny' -> False)
      7) Tier Template (tier.features.get(feature_key, False))
      8) Fallback -> False
    """
    meta = get_feature(feature_key)
    if meta is None:
        return {"allowed": False, "source": "unknown", "override_mode": None}

    if meta.is_core:
        return {"allowed": True, "source": "core", "override_mode": None}

    if not snap.exists:
        return {"allowed": False, "source": "missing_user", "override_mode": None}

    override_mode = snap.overrides.get(feature_key)

    if snap.is_admin:
        return {"allowed": True, "source": "admin", "override_mode": override_mode}

    if not snap.global_flags.get(feature_key, True):
        return {
            "allowed": False,
            "source": "global_disabled",
            "override_mode": override_mode,
        }

    if override_mode == "allow":
        return {"allowed": True, "source": "override_allow", "override_mode": "allow"}
    if override_mode == "deny":
        return {"allowed": False, "source": "override_deny", "override_mode": "deny"}

    if feature_key in snap.tier_features:
        allowed = bool(snap.tier_features[feature_key])
        return {
            "allowed": allowed,
            "source": "tier" if allowed else "tier_denied",
            "override_mode": None,
        }

    return {"allowed": False, "source": "fallback", "override_mode": None}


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
    """Return detailed resolution payload: {allowed, source, override_mode}."""
    meta = get_feature(feature_key)
    if meta is None:
        return {"allowed": False, "source": "unknown", "override_mode": None}
    if meta.is_core:
        return {"allowed": True, "source": "core", "override_mode": None}
    snap = await _load_snapshot(int(user_id))
    return _resolve_from_snapshot(snap, feature_key)
