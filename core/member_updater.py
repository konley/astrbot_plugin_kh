"""Member identity diffing, per-member serialization, and batch group snapshot updater."""

from __future__ import annotations

import asyncio
import time
from typing import Any

from astrbot.api import logger

from .avatars import AvatarStore
from .config import GHOST_HEADTIME_MS, PLUGIN_NAME, TZ_OFFSET_SEC, KhConfig
from .db import KhDatabase
from .onebot import get_group_member_info, get_group_member_list
from .policy import is_group_allowed_for_record, is_user_blacklisted


def format_record_time(ts_sec: int | None = None) -> str:
    t = int(ts_sec if ts_sec is not None else time.time())
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(t + TZ_OFFSET_SEC))


class MemberUpdater:
    """Handles live single-member updates and full-group snapshot updates."""

    def __init__(self, cfg: KhConfig, db: KhDatabase, avatars: AvatarStore) -> None:
        self.cfg = cfg
        self.db = db
        self.avatars = avatars
        self._member_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self.op_lock = asyncio.Lock()
        self.active_op: str | None = None

    def _get_member_lock(self, gid: str, uid: str) -> asyncio.Lock:
        if len(self._member_locks) > 20000:
            self._member_locks.clear()
        key = (gid, uid)
        lock = self._member_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._member_locks[key] = lock
        return lock

    async def process_member_update(
        self,
        group_id: str | int,
        member_info: dict[str, Any],
        *,
        bot: Any = None,
        force_live_fetch: bool = False,
        allow_blacklisted_group: bool = False,
        ignore_user_blacklist: bool = False,
    ) -> dict[str, Any]:
        """Compare member snapshot against DB and append a new identity record if changed."""
        gid = str(group_id)
        uid = str(member_info.get("user_id") or "").strip()
        if not uid:
            return {"updated": False, "changes": [], "is_new": False}
        if not allow_blacklisted_group and not is_group_allowed_for_record(gid, self.cfg):
            return {"updated": False, "changes": [], "is_new": False}
        if not ignore_user_blacklist and is_user_blacklisted(uid, self.cfg):
            return {"updated": False, "changes": [], "is_new": False}

        lock = self._get_member_lock(gid, uid)
        async with lock:
            info = dict(member_info)
            if force_live_fetch and bot is not None:
                live = await get_group_member_info(bot, gid, uid, no_cache=True)
                if live:
                    info.update(live)

            nickname = str(info.get("nickname") or "")
            card = str(info.get("card") or "")
            title = str(info.get("title") or "")
            role = str(info.get("role") or "member")
            level_raw = info.get("level")
            try:
                level = int(level_raw) if level_raw is not None and str(level_raw) != "" else None
            except (TypeError, ValueError):
                level = None
            join_time = int(info.get("join_time") or 0) or None
            last_sent_time = int(info.get("last_sent_time") or 0) or None

            latest = self.db.get_latest_record(gid, uid)
            fetched = await self.avatars.fetch_avatar(uid, size=0, timeout_sec=10.0)
            avatar_hash: str | None = None
            headtime: int | None = None
            headtime_gmt: str | None = None
            content_len: int | None = None
            avatar_changed = False

            if fetched:
                is_ghost = fetched["is_ghost"]
                if is_ghost:
                    headtime = GHOST_HEADTIME_MS
                    headtime_gmt = fetched["headtime_gmt"]
                    if latest:
                        avatar_hash = latest.get("avatar_hash")
                        content_len = latest.get("content_length")
                else:
                    headtime = fetched["headtime"]
                    headtime_gmt = fetched["headtime_gmt"]
                    content_len = fetched["content_length"]
                    new_hash = fetched["sha256"]
                    if latest is None or latest.get("avatar_hash") != new_hash:
                        avatar_hash = await asyncio.to_thread(
                            self.avatars.save_avatar_bytes, fetched["bytes"]
                        )
                        if latest is not None:
                            avatar_changed = True
                    else:
                        avatar_hash = new_hash
            elif latest is not None:
                avatar_hash = latest.get("avatar_hash")
                headtime = latest.get("headtime")
                headtime_gmt = latest.get("headtime_gmt")
                content_len = latest.get("content_length")

            now_ts = int(time.time())
            changes: list[str] = []
            if latest is None:
                record = {
                    "nickname": nickname,
                    "card": card,
                    "title": title,
                    "role": role,
                    "level": level,
                    "join_time": join_time,
                    "last_sent_time": last_sent_time,
                    "headtime": headtime,
                    "headtimeGMT": headtime_gmt,
                    "avatar_hash": avatar_hash,
                    "contentLength": content_len,
                    "record_ts": now_ts,
                    "recordTime": format_record_time(now_ts),
                }
                self.db.append_identity_record(
                    gid, uid, record, self.cfg.max_save_length
                )
                return {
                    "updated": True,
                    "is_new": True,
                    "changes": ["new"],
                    "record": record,
                }

            if str(latest.get("nickname") or "") != nickname:
                changes.append("nickname")
            if str(latest.get("card") or "") != card:
                changes.append("card")
            if str(latest.get("title") or "") != title:
                changes.append("title")
            if str(latest.get("role") or "member") != role:
                changes.append("role")
            if avatar_changed:
                changes.append("avatar")

            if not changes:
                if last_sent_time:
                    self.db.bump_last_sent_time(gid, uid, last_sent_time)
                return {"updated": False, "is_new": False, "changes": []}

            record = {
                "nickname": nickname,
                "card": card,
                "title": title,
                "role": role,
                "level": level if level is not None else latest.get("level"),
                "join_time": join_time or latest.get("join_time"),
                "last_sent_time": last_sent_time or latest.get("last_sent_time"),
                "headtime": headtime if headtime is not None else latest.get("headtime"),
                "headtimeGMT": headtime_gmt or latest.get("headtime_gmt"),
                "avatar_hash": avatar_hash or latest.get("avatar_hash"),
                "contentLength": content_len
                if content_len is not None
                else latest.get("content_length"),
                "record_ts": now_ts,
                "recordTime": format_record_time(now_ts),
            }
            self.db.append_identity_record(gid, uid, record, self.cfg.max_save_length)
            return {
                "updated": True,
                "is_new": False,
                "changes": changes,
                "record": record,
            }

    async def update_group_members(
        self,
        bot: Any,
        group_id: str | int,
        *,
        manual: bool = False,
        concurrency: int = 4,
    ) -> dict[str, Any]:
        """Fetch and update all members in a group with bounded concurrency."""
        gid = str(group_id)
        if self.op_lock.locked():
            return {"busy": True, "op": self.active_op or "unknown"}
        async with self.op_lock:
            self.active_op = f"update:{gid}"
            try:
                members = await get_group_member_list(bot, gid, no_cache=True)
                if not members:
                    return {"total": 0, "updated": 0, "new": 0, "skipped": 0, "failed": 0}
                sem = asyncio.Semaphore(max(1, min(8, concurrency)))
                stats = {
                    "total": len(members),
                    "updated": 0,
                    "new": 0,
                    "skipped": 0,
                    "failed": 0,
                }

                async def _one(m: dict[str, Any]) -> None:
                    uid = str(m.get("user_id") or "")
                    if not uid or is_user_blacklisted(uid, self.cfg):
                        stats["skipped"] += 1
                        return
                    async with sem:
                        try:
                            res = await self.process_member_update(
                                gid,
                                m,
                                bot=bot,
                                force_live_fetch=False,
                                allow_blacklisted_group=manual,
                            )
                            if res.get("is_new"):
                                stats["new"] += 1
                            elif res.get("updated"):
                                stats["updated"] += 1
                            else:
                                stats["skipped"] += 1
                        except Exception as err:
                            stats["failed"] += 1
                            logger.debug(
                                f"[{PLUGIN_NAME}] update member {gid}/{uid} failed: {err}"
                            )

                await asyncio.gather(*(_one(m) for m in members))
                logger.info(
                    f"[{PLUGIN_NAME}] group update gid={gid} total={stats['total']} "
                    f"new={stats['new']} updated={stats['updated']} failed={stats['failed']}"
                )
                return stats
            finally:
                self.active_op = None
