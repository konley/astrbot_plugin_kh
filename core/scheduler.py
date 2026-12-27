"""APScheduler cron jobs tied cleanly to plugin initialize()/terminate()."""

from __future__ import annotations

import asyncio
from datetime import timedelta, timezone
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from astrbot.api import logger

from .avatars import AvatarStore
from .config import PLUGIN_NAME, TZ_OFFSET_SEC, KhConfig
from .member_updater import MemberUpdater
from .onebot import get_aiocqhttp_bot
from .policy import is_group_allowed_for_record

_SH_TZ = timezone(timedelta(seconds=TZ_OFFSET_SEC))


def _parse_cron(expr: str, fallback: str) -> CronTrigger:
    text = (expr or "").strip()
    parts = text.split()
    if len(parts) == 6:
        parts = parts[1:]
    if len(parts) != 5:
        parts = fallback.split()
    parts = ["*" if p == "?" else p for p in parts]
    minute, hour, day, month, dow = parts
    return CronTrigger(
        minute=minute, hour=hour, day=day, month=month, day_of_week=dow, timezone=_SH_TZ
    )


class KhScheduler:
    def __init__(
        self,
        context: Any,
        cfg: KhConfig,
        updater: MemberUpdater,
        avatars: AvatarStore,
        stats_recorder: Any,
        backfill: Any,
    ) -> None:
        self.context = context
        self.cfg = cfg
        self.updater = updater
        self.avatars = avatars
        self.stats_recorder = stats_recorder
        self.backfill = backfill
        self._sched: AsyncIOScheduler | None = None

    def start(self) -> None:
        if self._sched is not None:
            return
        sched = AsyncIOScheduler(timezone=_SH_TZ)
        sched.add_job(
            self._run_auto_update,
            _parse_cron(self.cfg.update_schedule, "30 3 * * *"),
            id="kh_auto_update",
            replace_existing=True,
            max_instances=1,
        )
        sched.add_job(
            self._run_orphan_scan,
            _parse_cron(self.cfg.orphan_scan_schedule, "30 4 * * *"),
            id="kh_orphan_scan",
            replace_existing=True,
            max_instances=1,
        )
        sched.add_job(
            self._run_stats_cleanup,
            _parse_cron("0 5 * * *", "0 5 * * *"),
            id="kh_stats_cleanup",
            replace_existing=True,
            max_instances=1,
        )
        if self.cfg.message_stats_backfill in ("recent", "on"):
            interval_min = 10 if self.cfg.message_stats_backfill == "recent" else 30
            sched.add_job(
                self._run_backfill_tick,
                "interval",
                minutes=interval_min,
                id="kh_auto_backfill",
                replace_existing=True,
                max_instances=1,
            )
        sched.start()
        self._sched = sched
        logger.info(f"[{PLUGIN_NAME}] scheduler started")

    def stop(self) -> None:
        if self._sched is not None:
            try:
                self._sched.shutdown(wait=False)
            except Exception:
                pass
            self._sched = None
            logger.info(f"[{PLUGIN_NAME}] scheduler stopped")

    async def _run_auto_update(self) -> None:
        groups = self.cfg.auto_update_groups
        if not groups:
            return
        bot = get_aiocqhttp_bot(context=self.context)
        if bot is None:
            return
        for gid in groups:
            if not is_group_allowed_for_record(gid, self.cfg):
                continue
            try:
                await self.updater.update_group_members(bot, gid, manual=False)
            except Exception as err:
                logger.warning(f"[{PLUGIN_NAME}] scheduled update gid={gid} failed: {err}")
            await asyncio.sleep(0.5)

    async def _run_orphan_scan(self) -> None:
        try:
            res = await asyncio.to_thread(self.avatars.scan_orphans)
            logger.info(
                f"[{PLUGIN_NAME}] orphan scan done: kept={res['kept']} moved={res['moved']}"
            )
        except Exception as err:
            logger.warning(f"[{PLUGIN_NAME}] scheduled orphan scan failed: {err}")

    async def _run_stats_cleanup(self) -> None:
        try:
            res = await asyncio.to_thread(self.stats_recorder.run_daily_cleanup)
            logger.info(
                f"[{PLUGIN_NAME}] daily stats cleanup: msgs={res['deleted_messages']} texts={res['deleted_texts']}"
            )
        except Exception as err:
            logger.warning(f"[{PLUGIN_NAME}] daily stats cleanup failed: {err}")

    async def _run_backfill_tick(self) -> None:
        bot = get_aiocqhttp_bot(context=self.context)
        if bot is None:
            return
        try:
            await self.backfill.auto_tick(bot)
        except Exception as err:
            logger.warning(f"[{PLUGIN_NAME}] auto backfill tick failed: {err}")
