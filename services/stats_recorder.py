"""Batched async SQLite ingestion queue, recall scrubbing, rollups & retention cleanup."""

from __future__ import annotations

import asyncio
import time
from collections import deque
from typing import Any

from astrbot.api import logger

from ..core.config import PLUGIN_NAME, KhConfig
from ..core.db import KhDatabase, hash_dedupe_key
from ..core.fulltext import FulltextGate

from .stats_coverage import heartbeat_live
from .stats_event import shanghai_buckets

_BATCH = 500
_MAX_QUEUE = 10000
_FLUSH_DELAY_SEC = 0.2


class StatsRecorder:
    def __init__(
        self, cfg: KhConfig, db: KhDatabase, fulltext_gate: FulltextGate
    ) -> None:
        self.cfg = cfg
        self.db = db
        self.fulltext_gate = fulltext_gate
        self._queue: deque[dict[str, Any]] = deque()
        self._pending_recalls: set[str] = set()
        self._flush_task: asyncio.Task[None] | None = None
        self._closing = False
        self.dropped_count = 0
        self.seen_bots_per_group: dict[int, set[int]] = {}

    def enqueue(self, item: dict[str, Any], is_live: bool = True) -> bool:
        if self._closing or not self.cfg.message_stats_enabled:
            return False
        if item.get("self_id"):
            gid = int(item["group_id"])
            sid = int(item["self_id"])
            seen = self.seen_bots_per_group.setdefault(gid, set())
            if sid not in seen:
                seen.add(sid)
                if len(seen) > 1:
                    logger.warning(
                        f"[{PLUGIN_NAME}] multiple bot self_ids detected for group {gid}: {sorted(seen)}"
                    )
        if len(self._queue) >= _MAX_QUEUE:
            self.dropped_count += 1
            return False
        self._queue.append(item)
        if is_live and item.get("self_id"):
            # Throttle live heartbeat writes lazily inside flush
            item["_live_hb"] = True
        self._schedule_flush(immediate=len(self._queue) >= _BATCH)
        return True

    def recall(self, group_id: int, message_id: str | int) -> None:
        key = f"mid:{group_id}:{message_id}"
        self._pending_recalls.add(key)
        for item in self._queue:
            if item.get("dedupe_key") == key:
                item["text"] = None
        try:
            now = int(time.time())
            self.db.run_tx(
                lambda c: (
                    c.execute(
                        "INSERT OR IGNORE INTO recalled_messages(dedupe_key, created_at) VALUES (?, ?)",
                        (key, now),
                    ),
                    c.execute(
                        "DELETE FROM message_texts WHERE message_row_id IN (SELECT id FROM messages WHERE dedupe_key = ?)",
                        (key,),
                    ),
                )
            )
        except Exception as err:
            logger.debug(f"[{PLUGIN_NAME}] recall scrub failed for {key}: {err}")

    def _schedule_flush(self, immediate: bool = False) -> None:
        if self._flush_task is not None and not self._flush_task.done():
            return
        delay = 0.0 if immediate else _FLUSH_DELAY_SEC
        self._flush_task = asyncio.create_task(self._delayed_flush(delay))

    async def _delayed_flush(self, delay: float) -> None:
        try:
            if delay > 0:
                await asyncio.sleep(delay)
            await self.flush()
        except asyncio.CancelledError:
            pass

    async def flush(self) -> int:
        if not self._queue:
            return 0
        ok, _ = self.db.check_disk_space()
        if not ok:
            self.db.paused_reason = "磁盘剩余空间不足 500 MiB"
            logger.warning(f"[{PLUGIN_NAME}] stats write paused: low disk space")
            return 0
        batch: list[dict[str, Any]] = []
        while self._queue and len(batch) < _BATCH:
            batch.append(self._queue.popleft())
        if not batch:
            return 0
        inserted = await asyncio.to_thread(self._write_batch, batch)
        if self._queue and not self._closing:
            self._schedule_flush(immediate=len(self._queue) >= _BATCH)
        return inserted

    def _write_batch(self, batch: list[dict[str, Any]]) -> int:
        live_hbs: set[tuple[int, str, str]] = set()
        recalled_now = set(self._pending_recalls)
        self._pending_recalls.difference_update(recalled_now)

        def _tx(c) -> int:
            # Check recalled set in DB for any texts in batch
            existing_recalls: set[str] = set()
            text_keys = [
                it["dedupe_key"] for it in batch if it.get("text") and it.get("dedupe_key")
            ]
            if text_keys:
                ph = ",".join("?" * len(text_keys))
                for r in c.execute(
                    f"SELECT dedupe_key FROM recalled_messages WHERE dedupe_key IN ({ph})",
                    tuple(text_keys),
                ).fetchall():
                    existing_recalls.add(str(r[0]))
            inserted = 0
            for it in batch:
                gid = int(it["group_id"])
                uid = int(it["user_id"])
                ts = int(it["occurred_at"])
                if it.get("group_name"):
                    c.execute(
                        """
                        INSERT INTO groups(group_id, group_name, first_seen_at, last_seen_at)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(group_id) DO UPDATE SET
                            group_name = CASE WHEN excluded.last_seen_at >= last_seen_at
                                THEN COALESCE(excluded.group_name, group_name) ELSE group_name END,
                            first_seen_at = MIN(first_seen_at, excluded.first_seen_at),
                            last_seen_at = MAX(last_seen_at, excluded.last_seen_at)
                        """,
                        (gid, str(it["group_name"]), ts, ts),
                    )
                if it.get("nickname"):
                    c.execute(
                        """
                        INSERT INTO users(user_id, latest_nickname, first_seen_at, last_seen_at)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(user_id) DO UPDATE SET
                            latest_nickname = CASE WHEN excluded.last_seen_at >= last_seen_at
                                THEN COALESCE(excluded.latest_nickname, latest_nickname) ELSE latest_nickname END,
                            first_seen_at = MIN(first_seen_at, excluded.first_seen_at),
                            last_seen_at = MAX(last_seen_at, excluded.last_seen_at)
                        """,
                        (uid, str(it["nickname"]), ts, ts),
                    )
                c.execute(
                    """
                    INSERT INTO group_members(
                        group_id, user_id, latest_nickname, latest_card, latest_title,
                        latest_role, first_seen_at, last_seen_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(group_id, user_id) DO UPDATE SET
                        latest_nickname = CASE WHEN excluded.last_seen_at >= last_seen_at
                            THEN COALESCE(NULLIF(excluded.latest_nickname,''), latest_nickname) ELSE latest_nickname END,
                        latest_card = CASE WHEN excluded.last_seen_at >= last_seen_at
                            THEN excluded.latest_card ELSE latest_card END,
                        latest_title = CASE WHEN excluded.last_seen_at >= last_seen_at
                            THEN excluded.latest_title ELSE latest_title END,
                        latest_role = CASE WHEN excluded.last_seen_at >= last_seen_at
                            THEN excluded.latest_role ELSE latest_role END,
                        first_seen_at = MIN(first_seen_at, excluded.first_seen_at),
                        last_seen_at = MAX(last_seen_at, excluded.last_seen_at)
                    """,
                    (
                        gid,
                        uid,
                        str(it.get("nickname") or ""),
                        str(it.get("card") or ""),
                        str(it.get("title") or ""),
                        str(it.get("role") or "member"),
                        ts,
                        ts,
                    ),
                )

                cur = c.execute(
                    """
                    INSERT OR IGNORE INTO messages (
                        dedupe_key, message_id, message_seq, group_id, user_id, self_id,
                        occurred_at, local_hour, local_date, local_month, message_type,
                        primary_type, type_mask, card_kind, segment_count, text_chars,
                        text_segment_count, image_count, face_count, emoji_count,
                        at_count, reply_count, video_count, audio_count, file_count,
                        json_count, xml_count, forward_count, other_count, aggregated, created_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?)
                    """,
                    (
                        it.get("dedupe_key"),
                        it.get("message_id"),
                        it.get("message_seq"),
                        gid,
                        uid,
                        it.get("self_id"),
                        ts,
                        int(it["local_hour"]),
                        int(it["local_date"]),
                        int(it["local_month"]),
                        str(it.get("message_type") or "group"),
                        str(it.get("primary_type") or "other"),
                        int(it.get("type_mask") or 0),
                        it.get("card_kind"),
                        int(it.get("segment_count") or 0),
                        int(it.get("text_chars") or 0),
                        int(it.get("text_segment_count") or 0),
                        int(it.get("image_count") or 0),
                        int(it.get("face_count") or 0),
                        int(it.get("emoji_count") or 0),
                        int(it.get("at_count") or 0),
                        int(it.get("reply_count") or 0),
                        int(it.get("video_count") or 0),
                        int(it.get("audio_count") or 0),
                        int(it.get("file_count") or 0),
                        int(it.get("json_count") or 0),
                        int(it.get("xml_count") or 0),
                        int(it.get("forward_count") or 0),
                        int(it.get("other_count") or 0),
                        int(it.get("created_at") or time.time()),
                    ),
                )
                row_id = int(cur.lastrowid or 0) if cur.rowcount > 0 else 0
                if row_id == 0 and it.get("dedupe_key"):
                    # Backfill might attach text to an existing metrics row later
                    existing = c.execute(
                        "SELECT id FROM messages WHERE dedupe_key = ?", (it["dedupe_key"],)
                    ).fetchone()
                    if existing and it.get("text"):
                        dk = it["dedupe_key"]
                        if dk not in existing_recalls and dk not in recalled_now:
                            c.execute(
                                "INSERT OR IGNORE INTO message_texts(message_row_id, group_id, user_id, occurred_at, text) VALUES (?, ?, ?, ?, ?)",
                                (int(existing[0]), gid, uid, ts, str(it["text"])),
                            )
                    if it.get("_live_hb") and it.get("self_id"):
                        live_hbs.add((gid, str(it["self_id"]), "metrics"))
                    continue

                inserted += 1
                dk = it.get("dedupe_key")
                if it.get("text") and (not dk or (dk not in existing_recalls and dk not in recalled_now)):
                    c.execute(
                        "INSERT OR IGNORE INTO message_texts(message_row_id, group_id, user_id, occurred_at, text) VALUES (?, ?, ?, ?, ?)",
                        (row_id, gid, uid, ts, str(it["text"])),
                    )
                    if it.get("_live_hb") and it.get("self_id"):
                        live_hbs.add((gid, str(it["self_id"]), "text"))

                for m in it.get("mentions") or []:
                    target_id = int(m.get("target_id") or 0)
                    tmid = m.get("target_message_id")
                    if m["kind"] == "reply" and target_id == 0 and tmid:
                        ref = c.execute(
                            "SELECT user_id FROM messages WHERE dedupe_key = ?",
                            (f"mid:{gid}:{tmid}",),
                        ).fetchone()
                        if ref:
                            target_id = int(ref[0])
                    c.execute(
                        """
                        INSERT OR IGNORE INTO message_mentions(
                            message_row_id, group_id, user_id, kind, target_id,
                            target_message_id, occurred_at, local_date, n
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            row_id,
                            gid,
                            uid,
                            str(m["kind"]),
                            target_id,
                            tmid,
                            ts,
                            int(it["local_date"]),
                            int(m.get("n") or 1),
                        ),
                    )

                if it.get("_live_hb") and it.get("self_id"):
                    live_hbs.add((gid, str(it["self_id"]), "metrics"))
            return inserted

        try:
            inserted = self.db.run_tx(_tx)
            for gid, sid, kind in live_hbs:
                heartbeat_live(self.db, gid, sid, kind=kind)
            return inserted
        except Exception as err:
            logger.warning(f"[{PLUGIN_NAME}] stats write batch failed: {err}")
            return 0

    def rollup_catch_up(self, limit: int = 500) -> int:
        if not self.cfg.message_stats_rollup:
            return 0
        now = int(time.time())
        _, _, hour_cutoff = shanghai_buckets(now - self.cfg.message_stats_hourly_days * 86400)

        def _tx(c) -> int:
            rows = c.execute(
                """
                SELECT id, dedupe_key, group_id, user_id, local_date, local_hour,
                       text_chars, image_count, face_count
                FROM messages WHERE aggregated = 0 ORDER BY id ASC LIMIT ?
                """,
                (limit,),
            ).fetchall()
            if not rows:
                return 0
            for r in rows:
                rid, dk, gid, uid, ldate, lhour, chars, imgs, faces = r
                skip = False
                if dk:
                    h = hash_dedupe_key(str(dk))
                    if c.execute(
                        "SELECT 1 FROM stats_archived_ids WHERE hash = ?", (h,)
                    ).fetchone():
                        skip = True
                if not skip:
                    c.execute(
                        """
                        INSERT INTO stats_daily(group_id, user_id, bucket, messages, chars, images, faces)
                        VALUES (?, ?, ?, 1, ?, ?, ?)
                        ON CONFLICT(group_id, user_id, bucket) DO UPDATE SET
                            messages = messages + 1,
                            chars = chars + excluded.chars,
                            images = images + excluded.images,
                            faces = faces + excluded.faces
                        """,
                        (gid, uid, ldate, chars, imgs, faces),
                    )
                    if int(lhour) >= hour_cutoff:
                        c.execute(
                            """
                            INSERT INTO stats_hourly(group_id, user_id, bucket, messages, chars, images, faces)
                            VALUES (?, ?, ?, 1, ?, ?, ?)
                            ON CONFLICT(group_id, user_id, bucket) DO UPDATE SET
                                messages = messages + 1,
                                chars = chars + excluded.chars,
                                images = images + excluded.images,
                                faces = faces + excluded.faces
                            """,
                            (gid, uid, lhour, chars, imgs, faces),
                        )
                c.execute("UPDATE messages SET aggregated = 1 WHERE id = ?", (rid,))
            c.execute("DELETE FROM stats_hourly WHERE bucket < ?", (hour_cutoff,))
            return len(rows)

        return self.db.run_tx(_tx)

    def run_daily_cleanup(self) -> dict[str, int]:
        now = int(time.time())
        ret_days = self.cfg.message_stats_retention_days
        msg_cutoff = now - ret_days * 86400
        recall_cutoff = now - max(self.cfg.message_stats_text_retention_days, 730) * 86400
        arch_cutoff = now - max(ret_days * 2, 1460) * 86400
        deleted_msgs = 0
        deleted_texts = 0

        if self.cfg.message_stats_rollup:
            self.rollup_catch_up(limit=5000)

        # Archive hashes before deleting expired aggregated messages
        if self.cfg.message_stats_rollup:
            def _archive(c) -> None:
                rows = c.execute(
                    "SELECT dedupe_key FROM messages WHERE occurred_at < ? AND aggregated = 1 AND dedupe_key IS NOT NULL LIMIT 5000",
                    (msg_cutoff,),
                ).fetchall()
                for r in rows:
                    c.execute(
                        "INSERT OR IGNORE INTO stats_archived_ids(hash, created_at) VALUES (?, ?)",
                        (hash_dedupe_key(str(r[0])), now),
                    )
            self.db.run_tx(_archive)

        while True:
            n = self.db.execute(
                "DELETE FROM messages WHERE id IN (SELECT id FROM messages WHERE occurred_at < ? LIMIT 5000)",
                (msg_cutoff,),
            )
            deleted_msgs += n
            if n < 5000:
                break

        text_cutoff = now - self.cfg.message_stats_text_retention_days * 86400
        while True:
            n = self.db.execute(
                "DELETE FROM message_texts WHERE message_row_id IN (SELECT message_row_id FROM message_texts WHERE occurred_at < ? LIMIT 5000)",
                (text_cutoff,),
            )
            deleted_texts += n
            if n < 5000:
                break

        # Enforce per-user-per-group text cap
        cap = self.cfg.message_stats_text_per_user
        pairs = self.db.query(
            "SELECT group_id, user_id, COUNT(*) AS cnt FROM message_texts GROUP BY group_id, user_id HAVING cnt > ?",
            (cap,),
        )
        for p in pairs:
            overflow = int(p["cnt"]) - cap
            deleted_texts += self.db.execute(
                """
                DELETE FROM message_texts WHERE message_row_id IN (
                    SELECT message_row_id FROM message_texts
                    WHERE group_id = ? AND user_id = ?
                    ORDER BY occurred_at ASC, message_row_id ASC LIMIT ?
                )
                """,
                (p["group_id"], p["user_id"], overflow),
            )

        self.db.execute("DELETE FROM recalled_messages WHERE created_at < ?", (recall_cutoff,))
        self.db.execute("DELETE FROM stats_archived_ids WHERE created_at < ?", (arch_cutoff,))
        self.db.prune_tracked_messages(86400)

        # Conditional VACUUM once per day if >10% deleted and disk has >2x DB size
        remaining = int((self.db.query_one("SELECT COUNT(*) AS cnt FROM messages") or {}).get("cnt") or 0)
        last_vac = int(self.db.get_meta("vacuum", "0") or 0)
        if deleted_msgs > max(100, int(remaining * 0.1)) and (now - last_vac) >= 86400:
            db_sz = self.db.db_size_bytes()
            ok, _ = self.db.check_disk_space(extra_bytes=db_sz * 2)
            if ok:
                try:
                    self.db.vacuum_in_place()
                    self.db.set_meta("vacuum", str(now))
                except Exception as err:
                    logger.warning(f"[{PLUGIN_NAME}] VACUUM failed: {err}")

        return {"deleted_messages": deleted_msgs, "deleted_texts": deleted_texts}

    async def close(self) -> None:
        self._closing = True
        if self._flush_task is not None:
            self._flush_task.cancel()
            self._flush_task = None
        await self.flush()
