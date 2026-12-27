"""Bot reply tracking (24h TTL) and permission-checked recall helper."""

from __future__ import annotations

import time
from typing import Any

from .db import KhDatabase
from .onebot import delete_msg, get_group_member_info

_ADMIN_CACHE_TTL = 60.0


class MessageTracker:
    """Tracks messages sent by this plugin so users can recall via emoji or reply."""

    def __init__(self, db: KhDatabase) -> None:
        self.db = db
        self._bot_admin_cache: dict[tuple[str, str], tuple[float, bool]] = {}

    def record(
        self,
        message_id: str | int | None,
        group_id: str | int,
        requester_id: str | int | None = None,
    ) -> None:
        if message_id is None:
            return
        self.db.track_message(message_id, group_id, requester_id)

    def record_response(
        self,
        resp: dict[str, Any] | None,
        group_id: str | int,
        requester_id: str | int | None = None,
    ) -> str | None:
        if not isinstance(resp, dict):
            return None
        mid = resp.get("message_id")
        if mid is None:
            return None
        self.record(mid, group_id, requester_id)
        return str(mid)

    def get(self, message_id: str | int) -> dict[str, Any] | None:
        return self.db.get_tracked_message(message_id)

    async def is_bot_admin(self, bot: Any, group_id: str | int, self_id: str | int) -> bool:
        key = (str(group_id), str(self_id))
        now = time.monotonic()
        cached = self._bot_admin_cache.get(key)
        if cached and (now - cached[0]) < _ADMIN_CACHE_TTL:
            return cached[1]
        info = await get_group_member_info(bot, group_id, self_id, no_cache=False)
        role = str((info or {}).get("role") or "member").lower()
        is_adm = role in ("owner", "admin")
        self._bot_admin_cache[key] = (now, is_adm)
        return is_adm

    async def recall(self, bot: Any, message_id: str | int) -> bool:
        ok = await delete_msg(bot, message_id)
        if ok:
            self.db.execute(
                "DELETE FROM tracked_messages WHERE message_id = ?", (str(message_id),)
            )
        return ok
