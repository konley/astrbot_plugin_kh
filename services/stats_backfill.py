"""Safe NapCat/OneBot v11 group message history backfill with anti-risk guard."""

from __future__ import annotations

import asyncio
import json
import random
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from astrbot.api import logger

from ..core.config import PLUGIN_NAME, TZ_OFFSET_SEC, KhConfig
from ..core.db import KhDatabase
from ..core.fulltext import FulltextGate
from ..core.onebot import call_action, get_bot_version_info, get_group_list

from .stats_coverage import coverage_rows, gaps_for, record_coverage, union_gaps
from .stats_event import normalize_group_message
from .stats_recorder import StatsRecorder

_SH_TZ = timezone(timedelta(seconds=TZ_OFFSET_SEC))
_RISK_RE = re.compile(
    r"(风险|风控|频繁|冻结|验证|限制|请稍后|操作过于频繁|too many requests|rate.?limit|blocked|risk)",
    re.IGNORECASE,
)
_ANCHOR_MISSING_RE = re.compile(r"(不存在|not\s*found|not\s*exist)", re.IGNORECASE)
_COOLDOWN_SEC = 2 * 3600
_TIMEOUT_COOLDOWN_SEC = 10 * 60
_AUTO_DAILY_PAGES = 300
_MANUAL_NAPCAT_LADDER = (250, 500, 1000, 2000, 3000)
_MANUAL_NAPCAT_START = 1000
_AUTO_NAPCAT_LADDER = (100, 200, 500)
_AUTO_NAPCAT_START = 500
_DEFAULT_LADDER = (50, 100, 200)
_DEFAULT_START = 100


def _safe_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(str(val).strip())
    except (ValueError, TypeError):
        return None


def _fmt_ts(ts: int | None) -> str:
    if not ts or ts <= 0:
        return "未知"
    return datetime.fromtimestamp(int(ts), tz=_SH_TZ).strftime("%Y-%m-%d %H:%M")


class _AdaptivePageSizer:
    """Steps page_size down on timeout and recovers upward on consecutive clean pages."""

    def __init__(self, ladder: tuple[int, ...], start: int) -> None:
        self.ladder = ladder
        self.idx = ladder.index(start) if start in ladder else 0
        self.max_idx = len(ladder) - 1
        self.good_streak = 0
        self.timeout_hits: dict[int, int] = {}

    @property
    def current(self) -> int:
        return self.ladder[self.idx]

    def on_success(self, gid: int) -> int | None:
        self.good_streak += 1
        needed = 1 if self.current < 1000 else 2
        if self.good_streak >= needed and self.idx < self.max_idx:
            old = self.current
            self.idx += 1
            self.good_streak = 0
            logger.info(
                f"[{PLUGIN_NAME}] backfill gid={gid} page_size recover {old} -> {self.current}"
            )
            return self.current
        return None

    def on_timeout(self, gid: int) -> tuple[bool, int]:
        self.good_streak = 0
        cur = self.current
        hits = self.timeout_hits.get(cur, 0) + 1
        self.timeout_hits[cur] = hits
        if hits >= 2 and self.idx > 0 and self.idx - 1 < self.max_idx:
            self.max_idx = self.idx - 1
            logger.info(
                f"[{PLUGIN_NAME}] backfill gid={gid} cap page_size <= {self.ladder[self.max_idx]} "
                f"after {hits} timeouts at {cur}"
            )
        if self.idx > 0:
            self.idx -= 1
            logger.info(
                f"[{PLUGIN_NAME}] backfill gid={gid} page_size backoff {cur} -> {self.current}"
            )
            return True, self.current
        return False, self.current


class HistoryGuard:
    """Rate limiter, risk circuit breaker, and per-group exponential quarantine."""

    def __init__(self, db: KhDatabase) -> None:
        self.db = db

    def _today_key(self) -> str:
        return datetime.now(tz=_SH_TZ).strftime("%Y%m%d")

    def can_request(self, gid: int, auto: bool = False) -> tuple[bool, str]:
        now = int(time.time())
        cd_until = int(self.db.get_meta("backfill_cooldown_until", "0") or 0)
        if cd_until > now:
            reason = self.db.get_meta("backfill_cooldown_reason", "冷却中") or "冷却中"
            return False, f"全局补录冷却中（剩余 {(cd_until - now) // 60 + 1} 分钟）：{reason}"
        pol = self.db.query_one(
            "SELECT enabled, resume_at FROM history_policy WHERE group_id = ?", (gid,)
        )
        if pol and int(pol["resume_at"]) > now:
            return False, f"该群补录退避中（剩余 {(int(pol['resume_at']) - now) // 60 + 1} 分钟）"
        if auto:
            used = int(self.db.get_meta(f"auto_pages:{self._today_key()}", "0") or 0)
            if used >= _AUTO_DAILY_PAGES:
                return False, f"今日自动补录页数已达上限（{_AUTO_DAILY_PAGES}）"
        return True, ""

    def record_request(self, auto: bool = False) -> None:
        if auto:
            key = f"auto_pages:{self._today_key()}"
            used = int(self.db.get_meta(key, "0") or 0)
            self.db.set_meta(key, str(used + 1))

    def note_success(self, gid: int) -> None:
        self.db.execute("DELETE FROM history_policy WHERE group_id = ?", (gid,))
        self.db.set_meta("backfill_failures", "0")

    def note_error(self, gid: int, err_text: str, is_timeout: bool = False) -> None:
        now = int(time.time())
        if _RISK_RE.search(err_text):
            self.db.set_meta("backfill_cooldown_until", str(now + _COOLDOWN_SEC))
            self.db.set_meta("backfill_cooldown_reason", err_text[:120])
            logger.warning(f"[{PLUGIN_NAME}] backfill risk detected, 2h cooldown: {err_text}")
            return
        if is_timeout:
            fails = int(self.db.get_meta("backfill_failures", "0") or 0) + 1
            self.db.set_meta("backfill_failures", str(fails))
            if fails >= 6:
                self.db.set_meta("backfill_cooldown_until", str(now + _TIMEOUT_COOLDOWN_SEC))
                self.db.set_meta("backfill_cooldown_reason", "连续超时保护")
                self.db.set_meta("backfill_failures", "0")
            return
        # Per-group exponential backoff: 30m * 2^count capped at 3h
        count_key = f"quarantine_count:{gid}"
        cnt = int(self.db.get_meta(count_key, "0") or 0)
        delay = min(3 * 3600, 1800 * (2**cnt))
        self.db.set_meta(count_key, str(cnt + 1))
        self.db.execute(
            """
            INSERT INTO history_policy(group_id, enabled, resume_at) VALUES (?, 1, ?)
            ON CONFLICT(group_id) DO UPDATE SET resume_at = excluded.resume_at
            """,
            (gid, now + delay),
        )

    @staticmethod
    def page_delay_sec() -> float:
        return 60.0 + random.uniform(0.0, 5.0)


class BackfillService:
    def __init__(
        self,
        cfg: KhConfig,
        db: KhDatabase,
        recorder: StatsRecorder,
        fulltext_gate: FulltextGate,
    ) -> None:
        self.cfg = cfg
        self.db = db
        self.recorder = recorder
        self.fulltext_gate = fulltext_gate
        self.guard = HistoryGuard(db)
        self._running = False
        self._napcat_cache: dict[int, bool] = {}

    async def _is_napcat(self, bot: Any) -> bool:
        bid = id(bot)
        if bid in self._napcat_cache:
            return self._napcat_cache[bid]
        info = await get_bot_version_info(bot)
        app_name = str(info.get("app_name") or info.get("protocol_name") or "")
        is_nc = bool(re.search(r"napcat", app_name, re.IGNORECASE))
        self._napcat_cache[bid] = is_nc
        return is_nc

    async def _fetch_history_page(
        self, bot: Any, gid: int, seq: int | None, count: int
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {
            "group_id": gid,
            "count": count,
            "reverseOrder": True,
        }
        if seq is not None and seq != 0:
            params["message_seq"] = seq
        if await self._is_napcat(bot):
            params["disable_get_url"] = True
            params["parse_mult_msg"] = False
        res = await asyncio.wait_for(
            call_action(bot, "get_group_msg_history", **params), timeout=20.0
        )
        if isinstance(res, dict):
            msgs = res.get("messages") or (res.get("data") or {}).get("messages") or []
            return msgs if isinstance(msgs, list) else []
        return res if isinstance(res, list) else []

    def _count_messages(self, gid: int) -> int:
        row = self.db.query_one("SELECT COUNT(*) AS cnt FROM messages WHERE group_id = ?", (gid,))
        return int((row or {}).get("cnt") or 0)

    def _note_floor_hit(self, gid: int, floor_at: int) -> bool:
        now = int(time.time())
        prev_cand = int(self.db.get_meta(f"floor_candidate:{gid}", "0") or 0)
        hits = int(self.db.get_meta(f"floor_hits:{gid}", "0") or 0)
        if prev_cand and abs(prev_cand - floor_at) <= 6 * 3600:
            hits += 1
        else:
            hits = 1
        self.db.set_meta(f"floor_candidate:{gid}", str(floor_at))
        self.db.set_meta(f"floor_hits:{gid}", str(hits))
        if hits >= 2:
            confirmed_floor = min(prev_cand or floor_at, floor_at)
            self.db.execute(
                """
                INSERT INTO history_floor(group_id, floor_at, reason, updated_at)
                VALUES (?, ?, 'two-hit-anchor-only', ?)
                ON CONFLICT(group_id) DO UPDATE SET floor_at=excluded.floor_at, updated_at=excluded.updated_at
                """,
                (gid, confirmed_floor, now),
            )
            self.db.set_meta(f"floor_candidate:{gid}", "")
            self.db.set_meta(f"floor_hits:{gid}", "")
            self.db.execute("DELETE FROM gap_scan WHERE group_id = ?", (gid,))
            self.db.set_meta(f"gap_scan_meta:{gid}:0", "")
            self.db.set_meta(f"recovery_anchors:{gid}", "")
            self.db.set_meta(f"recovery_gap:{gid}", "")
            logger.info(
                f"[{PLUGIN_NAME}] backfill gid={gid} confirmed history_floor={_fmt_ts(confirmed_floor)}"
            )
            return True
        logger.info(
            f"[{PLUGIN_NAME}] backfill gid={gid} floor candidate={_fmt_ts(floor_at)} hits={hits}/2"
        )
        return False

    def _save_cursor(
        self, gid: int, to_at: int, anchor: int, order: int | None, at: int
    ) -> None:
        now = int(time.time())
        self.db.execute(
            """
            INSERT INTO gap_scan(group_id, to_at, anchor_seq, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(group_id, to_at) DO UPDATE SET
                anchor_seq = excluded.anchor_seq,
                updated_at = excluded.updated_at
            """,
            (gid, to_at, anchor, now),
        )
        self.db.set_meta(
            f"gap_scan_meta:{gid}:{to_at}",
            json.dumps({"anchor": anchor, "order": order, "at": at}, separators=(",", ":")),
        )

    def _load_cursor(self, gid: int, to_at: int) -> dict[str, Any] | None:
        row = self.db.query_one(
            "SELECT anchor_seq FROM gap_scan WHERE group_id = ? AND to_at = ?", (gid, to_at)
        )
        if not row:
            return None
        anchor = _safe_int(row.get("anchor_seq"))
        if anchor is None or anchor == 0:
            return None
        meta_raw = self.db.get_meta(f"gap_scan_meta:{gid}:{to_at}", "") or ""
        order: int | None = None
        at = 0
        if meta_raw:
            try:
                meta = json.loads(meta_raw)
                if isinstance(meta, dict):
                    order = _safe_int(meta.get("order"))
                    at = _safe_int(meta.get("at")) or 0
            except Exception:
                pass
        return {"anchor": anchor, "order": order, "at": at}

    def _clear_cursor(self, gid: int, to_at: int) -> None:
        self.db.execute("DELETE FROM gap_scan WHERE group_id = ? AND to_at = ?", (gid, to_at))
        self.db.set_meta(f"gap_scan_meta:{gid}:{to_at}", "")

    def _save_recovery_anchors(
        self, gid: int, gap_to: int, entries: list[dict[str, Any]]
    ) -> None:
        if not entries:
            return
        # Sample up to 7 evenly distributed anchors across the oldest-gap page (newest -> oldest).
        ordered = sorted(
            entries,
            key=lambda e: (0, int(e["order"])) if e.get("order") is not None else (1, int(e.get("at") or 0)),
        )
        picked: list[dict[str, Any]] = []
        seen: set[int] = set()
        n = len(ordered)
        for ratio in (0.0, 0.1, 0.25, 0.5, 0.75, 0.9, 1.0):
            item = ordered[min(n - 1, int((n - 1) * ratio))]
            aid = int(item["anchor"])
            if aid not in seen:
                seen.add(aid)
                picked.append(item)
        self.db.set_meta(f"recovery_anchors:{gid}", json.dumps(picked, separators=(",", ":")))
        self.db.set_meta(f"recovery_gap:{gid}", str(gap_to))

    def _load_recovery_anchors(self, gid: int) -> list[dict[str, Any]]:
        raw = self.db.get_meta(f"recovery_anchors:{gid}", "") or ""
        if not raw:
            return []
        try:
            data = json.loads(raw)
        except Exception:
            return []
        out: list[dict[str, Any]] = []
        if isinstance(data, list):
            for e in data:
                if not isinstance(e, dict):
                    continue
                aid = _safe_int(e.get("anchor"))
                if aid is None or aid == 0:
                    continue
                out.append(
                    {
                        "anchor": aid,
                        "order": _safe_int(e.get("order")),
                        "at": _safe_int(e.get("at")) or 0,
                    }
                )
        return out

    def _boundary_cursor_from_messages(
        self, gid: int, gap_to: int
    ) -> dict[str, Any] | None:
        """Bootstrap a resume anchor from the oldest ingested message just above gap_to."""
        row = self.db.query_one(
            """
            SELECT message_id, message_seq, occurred_at
            FROM messages
            WHERE group_id = ? AND occurred_at >= ? AND occurred_at <= ?
              AND message_id IS NOT NULL AND message_seq IS NOT NULL AND message_seq > 0
            ORDER BY message_seq ASC, occurred_at ASC
            LIMIT 1
            """,
            (gid, gap_to, gap_to + 3600),
        )
        if not row:
            return None
        aid = _safe_int(row.get("message_id"))
        order = _safe_int(row.get("message_seq"))
        at = _safe_int(row.get("occurred_at")) or 0
        if aid is None or aid == 0:
            return None
        return {"anchor": aid, "order": order, "at": at, "source": "boundary"}

    def _pick_start_anchors(
        self, gid: int, gap_from: int, gap_to: int, now: int
    ) -> list[dict[str, Any]]:
        """Return ordered fallback start anchors for [gap_from, gap_to]."""
        latest = {"anchor": None, "order": None, "at": now, "source": "latest"}
        if gap_to >= now - 120:
            return [latest]

        def _in_seam(at: int) -> bool:
            return at > 0 and (gap_to - 60) <= at <= (gap_to + 3600)

        cands: list[dict[str, Any]] = []
        seen: set[int] = set()

        def _add(entry: dict[str, Any] | None, source: str) -> None:
            if not entry:
                return
            aid = _safe_int(entry.get("anchor"))
            if aid is None or aid == 0 or aid in seen:
                return
            if not _in_seam(int(entry.get("at") or 0)):
                return
            seen.add(aid)
            cands.append(
                {
                    "anchor": aid,
                    "order": _safe_int(entry.get("order")),
                    "at": int(entry.get("at") or 0),
                    "source": source,
                }
            )

        _add(self._load_cursor(gid, gap_to), "gap_scan")
        _add(self._load_cursor(gid, 0), "global_cursor")
        for rec in self._load_recovery_anchors(gid):
            _add(rec, "recovery")
        _add(self._boundary_cursor_from_messages(gid, gap_to), "boundary")
        cands.append(latest)
        return cands

    async def _make_sizer(self, bot: Any, auto: bool) -> _AdaptivePageSizer:
        if await self._is_napcat(bot):
            if auto:
                return _AdaptivePageSizer(_AUTO_NAPCAT_LADDER, _AUTO_NAPCAT_START)
            return _AdaptivePageSizer(_MANUAL_NAPCAT_LADDER, _MANUAL_NAPCAT_START)
        return _AdaptivePageSizer(_DEFAULT_LADDER, _DEFAULT_START)

    def _compute_gaps(
        self, gid: int, lower_at: int, now: int, *, force: bool
    ) -> list[dict[str, int]]:
        if force:
            return [{"from_at": lower_at, "to_at": now}]
        m_gaps = gaps_for(lower_at, now, coverage_rows(self.db, gid, "metrics", now))
        all_gaps = m_gaps
        if self.fulltext_gate.can_retain_text(gid):
            t_gaps = gaps_for(lower_at, now, coverage_rows(self.db, gid, "text", now))
            all_gaps = union_gaps(m_gaps, t_gaps)
        # Drop tiny trailing tail gaps (<60s right next to now) so immediate reruns skip cleanly.
        filtered = [
            g
            for g in all_gaps
            if not (g["to_at"] >= now - 60 and (g["to_at"] - g["from_at"]) < 60)
        ]
        # Process newest -> oldest so short recent gaps finish first and deep gap resumes cleanly.
        filtered.sort(key=lambda g: g["to_at"], reverse=True)
        return filtered

    async def backfill_group(
        self,
        bot: Any,
        gid: int,
        days: int = 30,
        *,
        auto: bool = False,
        force: bool = False,
        max_pages: int = 50,
    ) -> dict[str, Any]:
        if self._running:
            return {"ok": False, "error": "已有补录任务正在运行，请等待完成。"}
        if not force:
            allowed, reason = self.guard.can_request(gid, auto=auto)
            if not allowed:
                return {"ok": False, "error": reason}
        self._running = True
        try:
            now = int(time.time())
            eff_days = days if days > 0 else self.cfg.message_stats_retention_days
            lower_at = now - eff_days * 86400
            if not force:
                fl = self.db.query_one(
                    "SELECT floor_at FROM history_floor WHERE group_id = ?", (gid,)
                )
                if fl:
                    lower_at = max(lower_at, int(fl["floor_at"]))

            gaps = self._compute_gaps(gid, lower_at, now, force=force)
            if not gaps:
                return {
                    "ok": True,
                    "pages": 0,
                    "messages": 0,
                    "inserted": 0,
                    "resumed": False,
                    "note": "该时段已无空洞",
                }

            sizer = await self._make_sizer(bot, auto=auto)
            pages = 0
            total_msgs = 0
            oldest_seen: int | None = None
            reached_floor = False
            resumed_any = False
            made_request = False
            before_count = self._count_messages(gid)
            logger.info(
                f"[{PLUGIN_NAME}] backfill start gid={gid} days={eff_days} "
                f"force={force} auto={auto} page_size={sizer.current} "
                f"gaps={len(gaps)} lower={_fmt_ts(lower_at)}"
            )

            for gap_idx, gap in enumerate(gaps):
                if pages >= max_pages or reached_floor:
                    break
                gap_from = int(gap["from_at"])
                gap_to = int(gap["to_at"])
                if force:
                    fallback_queue: list[dict[str, Any]] = [
                        {"anchor": None, "order": None, "at": now, "source": "force_latest"}
                    ]
                else:
                    fallback_queue = self._pick_start_anchors(gid, gap_from, gap_to, now)
                start_cand = fallback_queue.pop(0)
                anchor_seq: int | None = start_cand["anchor"]
                before_order: int | None = start_cand["order"]
                latest_page = anchor_seq is None
                if anchor_seq is not None:
                    resumed_any = True
                    logger.info(
                        f"[{PLUGIN_NAME}] backfill gid={gid} gap={gap_idx + 1}/{len(gaps)} "
                        f"resume from {start_cand['source']} anchor={anchor_seq} "
                        f"order={before_order} at={_fmt_ts(start_cand['at'])} "
                        f"target={_fmt_ts(gap_from)}..{_fmt_ts(gap_to)}"
                    )
                else:
                    logger.info(
                        f"[{PLUGIN_NAME}] backfill gid={gid} gap={gap_idx + 1}/{len(gaps)} "
                        f"start latest target={_fmt_ts(gap_from)}..{_fmt_ts(gap_to)}"
                    )

                chain_candidates: list[dict[str, Any]] = []
                is_oldest_gap = gap_idx == len(gaps) - 1

                while pages < max_pages:
                    if made_request:
                        await asyncio.sleep(self.guard.page_delay_sec())
                    if not force:
                        allowed, reason = self.guard.can_request(gid, auto=auto)
                        if not allowed:
                            return {
                                "ok": False,
                                "pages": pages,
                                "messages": total_msgs,
                                "inserted": self._count_messages(gid) - before_count,
                                "oldest_at": oldest_seen,
                                "resumed": resumed_any,
                                "page_size_final": sizer.current,
                                "error": reason,
                            }
                    try:
                        made_request = True
                        self.guard.record_request(auto=auto)
                        msgs = await self._fetch_history_page(
                            bot, gid, anchor_seq, sizer.current
                        )
                    except asyncio.TimeoutError:
                        self.guard.note_error(gid, "timeout", is_timeout=True)
                        can_retry, _new_sz = sizer.on_timeout(gid)
                        if can_retry:
                            continue
                        return {
                            "ok": False,
                            "pages": pages,
                            "messages": total_msgs,
                            "inserted": self._count_messages(gid) - before_count,
                            "oldest_at": oldest_seen,
                            "resumed": resumed_any,
                            "page_size_final": sizer.current,
                            "error": "拉取历史消息超时（已保存断点进度）",
                        }
                    except Exception as err:
                        err_text = str(err)
                        # If a saved/boundary anchor vanished in NapCat, step through fallbacks instead of aborting.
                        if anchor_seq is not None and _ANCHOR_MISSING_RE.search(err_text):
                            nxt_cand: dict[str, Any] | None = None
                            if chain_candidates:
                                nxt_cand = chain_candidates.pop(0)
                            elif fallback_queue:
                                nxt_cand = fallback_queue.pop(0)
                            if nxt_cand is not None:
                                logger.info(
                                    f"[{PLUGIN_NAME}] backfill gid={gid} anchor={anchor_seq} missing, "
                                    f"fallback to {nxt_cand.get('source', 'chain')} anchor={nxt_cand['anchor']}"
                                )
                                anchor_seq = nxt_cand["anchor"]
                                before_order = nxt_cand.get("order")
                                latest_page = anchor_seq is None
                                continue
                        self.guard.note_error(gid, err_text)
                        return {
                            "ok": False,
                            "pages": pages,
                            "messages": total_msgs,
                            "inserted": self._count_messages(gid) - before_count,
                            "oldest_at": oldest_seen,
                            "resumed": resumed_any,
                            "page_size_final": sizer.current,
                            "error": err_text,
                        }

                    pages += 1
                    self.guard.note_success(gid)
                    if not msgs:
                        if latest_page and (now - gap_to) <= 600:
                            record_coverage(self.db, gid, "metrics", gap_from, gap_to, source="empty")
                        self._clear_cursor(gid, gap_to)
                        break

                    # Normalize timestamps and pick the oldest message's anchor.
                    # NapCat's `message_seq` is a signed/hashed 32-bit message_id (NOT monotonic!).
                    # Order by `real_seq` (falling back to timestamp) and pass THAT message's `message_seq`.
                    times: list[int] = []
                    page_entries: list[dict[str, Any]] = []
                    best_key: tuple[int, int] | None = None
                    next_order: int | None = None
                    next_anchor: int | None = None
                    for raw in msgs:
                        if not isinstance(raw, dict):
                            continue
                        raw.setdefault("group_id", gid)
                        raw.setdefault("message_type", "group")
                        item = normalize_group_message(raw, self.cfg, self.fulltext_gate)
                        if item:
                            self.recorder.enqueue(item, is_live=False)
                            total_msgs += 1
                        t = _safe_int(raw.get("time")) or 0
                        if t > 0:
                            times.append(t)
                        raw_real = _safe_int(raw.get("real_seq"))
                        anchor_id = _safe_int(raw.get("message_seq"))
                        if anchor_id is None or anchor_id == 0:
                            continue
                        if raw_real is not None and raw_real > 0:
                            key = (0, raw_real)
                            order_val: int | None = raw_real
                        elif t > 0:
                            key = (1, t)
                            order_val = None
                        else:
                            continue
                        page_entries.append({"anchor": anchor_id, "order": order_val, "at": t})
                        if best_key is None or key < best_key:
                            best_key = key
                            next_order = order_val
                            next_anchor = anchor_id
                    await self.recorder.flush()

                    if not times:
                        break
                    oldest = min(times)
                    newest = max(times)
                    oldest_seen = oldest if oldest_seen is None else min(oldest_seen, oldest)
                    if newest > oldest:
                        record_coverage(self.db, gid, "metrics", oldest, newest, source="backfill")
                        if self.fulltext_gate.can_retain_text(gid):
                            record_coverage(self.db, gid, "text", oldest, newest, source="backfill")

                    logger.info(
                        f"[{PLUGIN_NAME}] backfill gid={gid} page={pages} sz={sizer.current} "
                        f"raw={len(msgs)} next_order={next_order} next_anchor={next_anchor} "
                        f"range={_fmt_ts(oldest)}..{_fmt_ts(newest)}"
                    )
                    sizer.on_success(gid)

                    if newest < gap_from:
                        if latest_page:
                            record_coverage(self.db, gid, "metrics", gap_from, gap_to, source="empty")
                        self._clear_cursor(gid, gap_to)
                        break

                    if oldest <= gap_from:
                        self._clear_cursor(gid, gap_to)
                        if not force and next_anchor is not None and is_oldest_gap:
                            gcur = self._load_cursor(gid, 0)
                            if not gcur or int(gcur.get("at") or 0) == 0 or oldest <= int(gcur["at"]):
                                self._save_cursor(gid, 0, next_anchor, next_order, oldest)
                        break

                    only_anchor = (
                        anchor_seq is not None
                        and len(msgs) == 1
                        and next_anchor == anchor_seq
                        and (next_order is None or before_order is None or next_order == before_order)
                    )
                    if only_anchor:
                        cov = coverage_rows(self.db, gid, "metrics", now)
                        covered_start = min((int(r["from_at"]) for r in cov), default=oldest)
                        if not force and oldest <= covered_start:
                            confirmed = self._note_floor_hit(gid, oldest)
                            if confirmed:
                                reached_floor = True
                        break

                    if next_anchor is None:
                        logger.warning(
                            f"[{PLUGIN_NAME}] backfill gid={gid} page={pages} missing pagination anchor"
                        )
                        return {
                            "ok": False,
                            "pages": pages,
                            "messages": total_msgs,
                            "inserted": self._count_messages(gid) - before_count,
                            "oldest_at": oldest_seen,
                            "resumed": resumed_any,
                            "page_size_final": sizer.current,
                            "error": "历史页缺少有效分页锚点，已中止并保留断点进度",
                        }
                    if (
                        before_order is not None
                        and next_order is not None
                        and next_order >= before_order
                    ) or (next_order is None and next_anchor == anchor_seq):
                        logger.warning(
                            f"[{PLUGIN_NAME}] backfill gid={gid} page={pages} stalled "
                            f"next_order={next_order} before_order={before_order} anchor={next_anchor}"
                        )
                        return {
                            "ok": False,
                            "pages": pages,
                            "messages": total_msgs,
                            "inserted": self._count_messages(gid) - before_count,
                            "oldest_at": oldest_seen,
                            "resumed": resumed_any,
                            "page_size_final": sizer.current,
                            "error": "历史页没有更早的群序号，已中止（未误标为历史尽头）",
                        }

                    # Persist checkpoint cursors & recovery anchors so next run resumes here cleanly.
                    if not force:
                        self._save_cursor(gid, gap_to, next_anchor, next_order, oldest)
                        gcur = self._load_cursor(gid, 0)
                        if not gcur or int(gcur.get("at") or 0) == 0 or oldest <= int(gcur["at"]):
                            self._save_cursor(gid, 0, next_anchor, next_order, oldest)
                        if is_oldest_gap:
                            self._save_recovery_anchors(gid, gap_to, page_entries)
                    chain_candidates = [
                        e
                        for e in sorted(
                            page_entries,
                            key=lambda x: (0, int(x["order"])) if x.get("order") is not None else (1, int(x.get("at") or 0)),
                        )
                        if int(e["anchor"]) != next_anchor
                    ][:10]
                    anchor_seq = next_anchor
                    before_order = next_order
                    latest_page = False

            inserted_total = self._count_messages(gid) - before_count
            rem_gaps = self._compute_gaps(gid, lower_at, now, force=False) if not reached_floor else []
            reached_end = reached_floor or (not rem_gaps)
            note = ""
            if reached_floor:
                note = "已确认到达协议端历史尽头"
            elif not reached_end and pages >= max_pages:
                note = f"已达单次页数上限（{max_pages} 页），断点已保存，下次发指令自动续传"
            elif not reached_end and force:
                note = "强制补录本轮结束"
            logger.info(
                f"[{PLUGIN_NAME}] backfill done gid={gid} pages={pages} "
                f"processed={total_msgs} inserted={inserted_total} "
                f"oldest={_fmt_ts(oldest_seen)} resumed={resumed_any} "
                f"sz={sizer.current} reached_end={reached_end}"
            )
            return {
                "ok": True,
                "pages": pages,
                "messages": total_msgs,
                "inserted": inserted_total,
                "oldest_at": oldest_seen,
                "resumed": resumed_any,
                "page_size_final": sizer.current,
                "reached_end": reached_end,
                "note": note,
            }
        finally:
            self._running = False

    async def auto_tick(self, bot: Any) -> None:
        mode = self.cfg.message_stats_backfill
        if mode not in ("recent", "on") or self._running:
            return
        groups = await get_group_list(bot)
        gids = [int(g["group_id"]) for g in groups if str(g.get("group_id", "")).isdigit()]
        if not gids:
            return
        # Round-robin pick from persistent queue
        rows = self.db.query("SELECT group_id FROM auto_backfill_queue ORDER BY position ASC")
        queued = [int(r["group_id"]) for r in rows if int(r["group_id"]) in gids]
        for gid in gids:
            if gid not in queued:
                queued.append(gid)
        if not queued:
            return
        target = queued[0]
        # Rotate target to back
        reordered = queued[1:] + [target]
        self.db.run_tx(
            lambda c: (
                c.execute("DELETE FROM auto_backfill_queue"),
                c.executemany(
                    "INSERT INTO auto_backfill_queue(group_id, position) VALUES (?, ?)",
                    [(g, i) for i, g in enumerate(reordered)],
                ),
            )
        )
        if str(target) in set(self.cfg.message_stats_exclude_groups):
            return
        days = 3 if mode == "recent" else (self.cfg.message_stats_auto_backfill_days or 30)
        max_pages = 10 if mode == "recent" else 20
        await self.backfill_group(bot, target, days=days, auto=True, max_pages=max_pages)
