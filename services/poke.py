"""Poke quick-lookup state machine with dual cooldown and recall-unlock."""

from __future__ import annotations

import asyncio
import base64
import time
import uuid
from collections import deque
from typing import Any

from astrbot.api import logger

from ..core.config import PLUGIN_NAME, KhConfig
from ..core.db import KhDatabase
from ..core.onebot import get_group_info, get_group_member_info, send_group_msg
from ..core.policy import is_poke_group_eligible, is_user_blacklisted
from ..core.tracker import MessageTracker

from .history_renderer import HistoryRenderer


class PokeService:
    def __init__(
        self,
        cfg: KhConfig,
        db: KhDatabase,
        history_renderer: HistoryRenderer,
        tracker: MessageTracker,
    ) -> None:
        self.cfg = cfg
        self.db = db
        self.history_renderer = history_renderer
        self.tracker = tracker
        self._msg_counts: dict[str, int] = {}
        self._seen_mids: dict[str, deque[str]] = {}
        self._target_cd: dict[tuple[str, str], dict[str, Any]] = {}
        self._poker_cd: dict[tuple[str, str], float] = {}
        self._inflight: set[tuple[str, str]] = set()
        self._recall_tasks: set[asyncio.Task[None]] = set()

    def count_group_message(self, group_id: str | int, message_id: str | int | None) -> None:
        gid = str(group_id)
        if message_id is not None:
            mid = str(message_id)
            seen = self._seen_mids.setdefault(gid, deque(maxlen=500))
            if mid in seen:
                return
            seen.append(mid)
        self._msg_counts[gid] = self._msg_counts.get(gid, 0) + 1

    def cancel_tasks(self) -> None:
        for task in list(self._recall_tasks):
            task.cancel()
        self._recall_tasks.clear()

    def _compute_indices(self, total: int) -> list[int]:
        earliest = self.cfg.poke_earliest_count
        latest = self.cfg.poke_latest_count
        if total <= 0:
            return []
        idxs = set(range(min(earliest, total)))
        if latest > 0:
            idxs.update(range(max(0, total - latest), total))
        return sorted(idxs)

    def _try_reserve(self, gid: str, poker: str, target: str) -> dict[str, Any] | None:
        key = (gid, target)
        if key in self._inflight:
            return None
        now = time.monotonic()
        cd_sec = self.cfg.poke_cooldown_seconds
        cd_msgs = self.cfg.poke_cooldown_messages
        msg_now = self._msg_counts.get(gid, 0)

        t_state = self._target_cd.get(key)
        if t_state:
            elapsed = now - float(t_state["at"])
            msgs_passed = msg_now - int(t_state["msg_count"])
            if (cd_sec > 0 and elapsed < cd_sec) or (cd_msgs > 0 and msgs_passed < cd_msgs):
                return None

        p_last = self._poker_cd.get((gid, poker))
        if p_last is not None and cd_sec > 0 and (now - p_last) < cd_sec:
            return None

        self._inflight.add(key)
        return {
            "key": key,
            "poker_key": (gid, poker),
            "prev_target": t_state,
            "prev_poker": p_last,
            "token": uuid.uuid4().hex,
            "at": now,
            "msg_count": msg_now,
        }

    def _commit(self, reservation: dict[str, Any]) -> None:
        self._target_cd[reservation["key"]] = {
            "at": reservation["at"],
            "msg_count": reservation["msg_count"],
            "token": reservation["token"],
        }
        self._poker_cd[reservation["poker_key"]] = reservation["at"]
        self._inflight.discard(reservation["key"])

    def _rollback(self, reservation: dict[str, Any]) -> None:
        self._inflight.discard(reservation["key"])

    def mark_recalled(self, gid: str, target: str, token: str) -> None:
        state = self._target_cd.get((gid, target))
        if state and state.get("token") == token:
            self._target_cd.pop((gid, target), None)

    async def handle_poke(self, bot: Any, raw_event: dict[str, Any]) -> bool:
        gid = str(raw_event.get("group_id") or "")
        poker = str(raw_event.get("user_id") or "")
        target = str(raw_event.get("target_id") or "")
        self_id = str(raw_event.get("self_id") or "")
        if not gid or not poker or not target:
            return False
        if not is_poke_group_eligible(gid, self.cfg):
            return False
        if target == self_id or poker == self_id:
            return False
        if is_user_blacklisted(target, self.cfg):
            return False

        reservation = self._try_reserve(gid, poker, target)
        if reservation is None:
            return False
        try:
            history = self.db.get_history(gid, target)
            if not history:
                self._rollback(reservation)
                return False
            indices = self._compute_indices(len(history))
            if not indices:
                self._rollback(reservation)
                return False
            ginfo = await get_group_info(bot, gid)
            gname = str((ginfo or {}).get("group_name") or self.db.group_display_name(gid))
            member = await get_group_member_info(bot, gid, target, no_cache=False) or {
                "user_id": target
            }
            png = await self.history_renderer.render(
                group_id=gid,
                group_name=gname,
                member=member,
                full_history=history,
                history_indices=indices,
                include_system_messages=False,
                render_scale=self.cfg.poke_render_scale,
                show_timeline=True,
            )
            if not png:
                self._rollback(reservation)
                return False
            b64 = base64.b64encode(png).decode("ascii")
            resp = await send_group_msg(
                bot, gid, [{"type": "image", "data": {"file": f"base64://{b64}"}}]
            )
            if not resp:
                self._rollback(reservation)
                return False
            self._commit(reservation)
            mid = self.tracker.record_response(resp, gid, requester_id=poker)
            recall_sec = self.cfg.poke_recall_seconds
            if mid and recall_sec > 0:
                task = asyncio.create_task(
                    self._auto_recall(bot, gid, target, mid, reservation["token"], recall_sec)
                )
                self._recall_tasks.add(task)
                task.add_done_callback(self._recall_tasks.discard)
            return True
        except Exception as err:
            self._rollback(reservation)
            logger.warning(f"[{PLUGIN_NAME}] poke lookup failed gid={gid} target={target}: {err}")
            return False

    async def _auto_recall(
        self, bot: Any, gid: str, target: str, mid: str, token: str, delay_sec: int
    ) -> None:
        try:
            await asyncio.sleep(delay_sec)
            ok = await self.tracker.recall(bot, mid)
            if ok:
                self.mark_recalled(gid, target, token)
        except asyncio.CancelledError:
            pass
        except Exception:
            pass
