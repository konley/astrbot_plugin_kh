"""Unified SQLite WAL database engine replacing Yunzai Redis + node:sqlite."""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable

from astrbot.api import logger

from .config import PLUGIN_NAME

CURRENT_SCHEMA_VERSION = 6
LOW_DISK_BYTES = 500 * 1024 * 1024  # 500 MiB


def hash_dedupe_key(key: str) -> bytes:
    return hashlib.sha256(key.encode("utf-8")).digest()


def _schema_sql() -> str:
    return """
    CREATE TABLE IF NOT EXISTS identity_records (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        group_id TEXT NOT NULL,
        user_id TEXT NOT NULL,
        record_time TEXT NOT NULL,
        record_ts INTEGER NOT NULL,
        nickname TEXT NOT NULL DEFAULT '',
        card TEXT NOT NULL DEFAULT '',
        title TEXT NOT NULL DEFAULT '',
        role TEXT NOT NULL DEFAULT 'member',
        level INTEGER,
        join_time INTEGER,
        last_sent_time INTEGER,
        headtime INTEGER,
        headtime_gmt TEXT,
        avatar_hash TEXT,
        content_length INTEGER,
        extra_json TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_identity_lookup
        ON identity_records(group_id, user_id, id);
    CREATE INDEX IF NOT EXISTS idx_identity_group
        ON identity_records(group_id, user_id);
    CREATE INDEX IF NOT EXISTS idx_identity_avatar
        ON identity_records(avatar_hash);

    CREATE TABLE IF NOT EXISTS member_remarks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        group_id TEXT NOT NULL,
        user_id TEXT NOT NULL,
        content TEXT NOT NULL,
        created_at INTEGER NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_remarks_lookup
        ON member_remarks(group_id, user_id, id);

    CREATE TABLE IF NOT EXISTS tracked_messages (
        message_id TEXT PRIMARY KEY,
        group_id TEXT NOT NULL,
        requester_id TEXT,
        created_at INTEGER NOT NULL
    ) WITHOUT ROWID;
    CREATE INDEX IF NOT EXISTS idx_tracked_created
        ON tracked_messages(created_at);

    CREATE TABLE IF NOT EXISTS groups (
        group_id INTEGER PRIMARY KEY,
        group_name TEXT,
        first_seen_at INTEGER NOT NULL,
        last_seen_at INTEGER NOT NULL
    );

    CREATE TABLE IF NOT EXISTS users (
        user_id INTEGER PRIMARY KEY,
        latest_nickname TEXT,
        first_seen_at INTEGER NOT NULL,
        last_seen_at INTEGER NOT NULL
    );

    CREATE TABLE IF NOT EXISTS group_members (
        group_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        latest_nickname TEXT,
        latest_card TEXT,
        latest_title TEXT,
        latest_role TEXT,
        first_seen_at INTEGER NOT NULL,
        last_seen_at INTEGER NOT NULL,
        PRIMARY KEY (group_id, user_id)
    );

    CREATE TABLE IF NOT EXISTS messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        dedupe_key TEXT,
        message_id TEXT,
        message_seq INTEGER,
        group_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        self_id INTEGER,
        occurred_at INTEGER NOT NULL,
        local_hour INTEGER NOT NULL,
        local_date INTEGER NOT NULL,
        local_month INTEGER NOT NULL,
        message_type TEXT NOT NULL DEFAULT 'group',
        primary_type TEXT NOT NULL,
        type_mask INTEGER NOT NULL DEFAULT 0,
        card_kind TEXT,
        segment_count INTEGER NOT NULL DEFAULT 0,
        text_chars INTEGER NOT NULL DEFAULT 0,
        text_segment_count INTEGER NOT NULL DEFAULT 0,
        image_count INTEGER NOT NULL DEFAULT 0,
        face_count INTEGER NOT NULL DEFAULT 0,
        emoji_count INTEGER NOT NULL DEFAULT 0,
        at_count INTEGER NOT NULL DEFAULT 0,
        reply_count INTEGER NOT NULL DEFAULT 0,
        video_count INTEGER NOT NULL DEFAULT 0,
        audio_count INTEGER NOT NULL DEFAULT 0,
        file_count INTEGER NOT NULL DEFAULT 0,
        json_count INTEGER NOT NULL DEFAULT 0,
        xml_count INTEGER NOT NULL DEFAULT 0,
        forward_count INTEGER NOT NULL DEFAULT 0,
        other_count INTEGER NOT NULL DEFAULT 0,
        aggregated INTEGER NOT NULL DEFAULT 0,
        created_at INTEGER NOT NULL
    );
    CREATE UNIQUE INDEX IF NOT EXISTS idx_messages_dedupe
        ON messages(dedupe_key);
    CREATE INDEX IF NOT EXISTS idx_messages_user_time
        ON messages(group_id, user_id, occurred_at);
    CREATE INDEX IF NOT EXISTS idx_messages_group_time
        ON messages(group_id, occurred_at);
    CREATE INDEX IF NOT EXISTS idx_messages_hour
        ON messages(group_id, local_hour);
    CREATE INDEX IF NOT EXISTS idx_messages_month
        ON messages(group_id, local_month);
    CREATE INDEX IF NOT EXISTS idx_messages_time
        ON messages(occurred_at);
    CREATE INDEX IF NOT EXISTS idx_stats_unaggregated
        ON messages(id) WHERE aggregated = 0;

    CREATE TABLE IF NOT EXISTS message_texts (
        message_row_id INTEGER PRIMARY KEY
            REFERENCES messages(id) ON DELETE CASCADE,
        group_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        occurred_at INTEGER NOT NULL,
        text TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_texts_member_time
        ON message_texts(group_id, user_id, occurred_at, message_row_id);
    CREATE INDEX IF NOT EXISTS idx_texts_time
        ON message_texts(occurred_at);

    CREATE TABLE IF NOT EXISTS message_mentions (
        message_row_id INTEGER NOT NULL
            REFERENCES messages(id) ON DELETE CASCADE,
        group_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        kind TEXT NOT NULL,
        target_id INTEGER NOT NULL,
        target_message_id TEXT,
        occurred_at INTEGER NOT NULL,
        local_date INTEGER NOT NULL,
        n INTEGER NOT NULL DEFAULT 1,
        PRIMARY KEY (message_row_id, kind, target_id)
    ) WITHOUT ROWID;
    CREATE INDEX IF NOT EXISTS idx_mentions_pair
        ON message_mentions(group_id, user_id, target_id, occurred_at);
    CREATE INDEX IF NOT EXISTS idx_mentions_target
        ON message_mentions(group_id, target_id, user_id, occurred_at);
    CREATE INDEX IF NOT EXISTS idx_mentions_time
        ON message_mentions(occurred_at);

    CREATE TABLE IF NOT EXISTS stats_coverage (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        group_id INTEGER NOT NULL,
        kind TEXT NOT NULL,
        from_at INTEGER NOT NULL,
        to_at INTEGER NOT NULL,
        source TEXT NOT NULL DEFAULT 'backfill',
        updated_at INTEGER NOT NULL,
        CHECK(from_at < to_at)
    );
    CREATE INDEX IF NOT EXISTS idx_stats_coverage_lookup
        ON stats_coverage(group_id, kind, from_at, to_at);

    CREATE TABLE IF NOT EXISTS stats_live_session (
        group_id INTEGER NOT NULL,
        kind TEXT NOT NULL,
        self_id TEXT NOT NULL,
        started_at INTEGER NOT NULL,
        last_safe_at INTEGER NOT NULL,
        PRIMARY KEY (group_id, kind, self_id)
    );

    CREATE TABLE IF NOT EXISTS history_floor (
        group_id INTEGER PRIMARY KEY,
        floor_at INTEGER NOT NULL,
        reason TEXT,
        updated_at INTEGER NOT NULL
    );

    CREATE TABLE IF NOT EXISTS gap_scan (
        group_id INTEGER NOT NULL,
        to_at INTEGER NOT NULL,
        anchor_seq INTEGER,
        updated_at INTEGER NOT NULL,
        PRIMARY KEY (group_id, to_at)
    );

    CREATE TABLE IF NOT EXISTS auto_backfill_queue (
        group_id INTEGER PRIMARY KEY,
        position INTEGER NOT NULL
    );

    CREATE TABLE IF NOT EXISTS recalled_messages (
        dedupe_key TEXT PRIMARY KEY,
        created_at INTEGER NOT NULL DEFAULT 0
    ) WITHOUT ROWID;

    CREATE TABLE IF NOT EXISTS manual_backfill (
        group_id INTEGER NOT NULL,
        self_id TEXT NOT NULL,
        kind TEXT NOT NULL DEFAULT 'metrics',
        days INTEGER NOT NULL,
        lower_at INTEGER NOT NULL,
        upper_at INTEGER NOT NULL,
        seq TEXT,
        PRIMARY KEY (group_id, self_id, kind, days)
    );

    CREATE TABLE IF NOT EXISTS history_policy (
        group_id INTEGER PRIMARY KEY,
        enabled INTEGER NOT NULL,
        resume_at INTEGER NOT NULL
    );

    CREATE TABLE IF NOT EXISTS history_depth (
        group_id INTEGER PRIMARY KEY,
        days INTEGER NOT NULL
    );

    CREATE TABLE IF NOT EXISTS stats_maintenance (
        name TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS stats_archived_ids (
        hash BLOB PRIMARY KEY,
        created_at INTEGER NOT NULL DEFAULT 0
    ) WITHOUT ROWID;
    CREATE INDEX IF NOT EXISTS idx_stats_archived_created
        ON stats_archived_ids(created_at);

    CREATE TABLE IF NOT EXISTS stats_daily (
        group_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        bucket INTEGER NOT NULL,
        messages INTEGER NOT NULL DEFAULT 0,
        chars INTEGER NOT NULL DEFAULT 0,
        images INTEGER NOT NULL DEFAULT 0,
        faces INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (group_id, user_id, bucket)
    ) WITHOUT ROWID;

    CREATE TABLE IF NOT EXISTS stats_hourly (
        group_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        bucket INTEGER NOT NULL,
        messages INTEGER NOT NULL DEFAULT 0,
        chars INTEGER NOT NULL DEFAULT 0,
        images INTEGER NOT NULL DEFAULT 0,
        faces INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (group_id, user_id, bucket)
    ) WITHOUT ROWID;
    """


class KhDatabase:
    """Thread-safe SQLite WAL store with dedicated writer lock and read helpers."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self.needs_repair = False
        self.paused_reason: str | None = None
        self.last_commit_at = 0

    def open(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            if self._conn is not None:
                return
            conn = sqlite3.connect(
                str(self.db_path),
                timeout=5.0,
                isolation_level=None,
                check_same_thread=False,
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if version > CURRENT_SCHEMA_VERSION:
                conn.close()
                raise RuntimeError(
                    f"Database schema version {version} is newer than supported {CURRENT_SCHEMA_VERSION}"
                )
            try:
                conn.executescript(_schema_sql())
                conn.execute(f"PRAGMA user_version={CURRENT_SCHEMA_VERSION}")
            except Exception:
                conn.close()
                raise
            self._conn = conn
            logger.info(f"[{PLUGIN_NAME}] SQLite opened: {self.db_path}")

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self.open()
        assert self._conn is not None
        return self._conn

    def check_disk_space(self, extra_bytes: int = 0) -> tuple[bool, int]:
        try:
            free = shutil.disk_usage(self.db_path.parent).free
            return free >= LOW_DISK_BYTES + extra_bytes, free
        except OSError:
            return True, 0

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
        with self._lock:
            cur = self.conn.execute(sql, tuple(params))
            rows = cur.fetchall()
            return [dict(r) for r in rows]

    def query_one(self, sql: str, params: Iterable[Any] = ()) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute(sql, tuple(params)).fetchone()
            return dict(row) if row is not None else None

    def execute(self, sql: str, params: Iterable[Any] = ()) -> int:
        with self._lock:
            cur = self.conn.execute(sql, tuple(params))
            self.last_commit_at = int(time.time())
            return cur.rowcount

    def execute_lastrowid(self, sql: str, params: Iterable[Any] = ()) -> int:
        with self._lock:
            cur = self.conn.execute(sql, tuple(params))
            self.last_commit_at = int(time.time())
            return int(cur.lastrowid or 0)

    def run_tx(self, fn):
        """Run a callable(conn) inside a BEGIN IMMEDIATE transaction."""
        with self._lock:
            c = self.conn
            c.execute("BEGIN IMMEDIATE")
            try:
                res = fn(c)
                c.execute("COMMIT")
                self.last_commit_at = int(time.time())
                return res
            except Exception:
                try:
                    c.execute("ROLLBACK")
                except Exception:
                    pass
                raise

    def probe_write(self) -> bool:
        """Safely probe writability WITHOUT downgrading user_version."""
        ok, _ = self.check_disk_space()
        if not ok:
            self.paused_reason = "磁盘剩余空间不足 500 MiB"
            return False
        try:
            with self._lock:
                self.conn.execute(
                    "INSERT INTO stats_maintenance(name, value) VALUES ('_probe', ?) "
                    "ON CONFLICT(name) DO UPDATE SET value=excluded.value",
                    (str(int(time.time())),),
                )
                self.paused_reason = None
                return True
        except Exception as err:
            self.paused_reason = str(err)
            return False

    async def aquery(self, sql: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self.query, sql, params)

    async def aquery_one(
        self, sql: str, params: Iterable[Any] = ()
    ) -> dict[str, Any] | None:
        return await asyncio.to_thread(self.query_one, sql, params)

    async def aexecute(self, sql: str, params: Iterable[Any] = ()) -> int:
        return await asyncio.to_thread(self.execute, sql, params)

    # ---------- Maintenance KV ----------

    def get_meta(self, name: str, default: str | None = None) -> str | None:
        row = self.query_one(
            "SELECT value FROM stats_maintenance WHERE name = ?", (name,)
        )
        return str(row["value"]) if row else default

    def set_meta(self, name: str, value: str) -> None:
        self.execute(
            "INSERT INTO stats_maintenance(name, value) VALUES (?, ?) "
            "ON CONFLICT(name) DO UPDATE SET value=excluded.value",
            (name, str(value)),
        )

    def delete_meta(self, name: str) -> None:
        self.execute("DELETE FROM stats_maintenance WHERE name = ?", (name,))

    # ---------- Identity History ----------

    def get_history(self, group_id: str | int, user_id: str | int) -> list[dict[str, Any]]:
        rows = self.query(
            """
            SELECT id, group_id, user_id, record_time, record_ts, nickname, card,
                   title, role, level, join_time, last_sent_time, headtime,
                   headtime_gmt, avatar_hash, content_length, extra_json
            FROM identity_records
            WHERE group_id = ? AND user_id = ?
            ORDER BY id ASC
            """,
            (str(group_id), str(user_id)),
        )
        for r in rows:
            extra = r.pop("extra_json", None)
            if extra:
                try:
                    parsed = json.loads(extra)
                    if isinstance(parsed, dict):
                        for k, v in parsed.items():
                            r.setdefault(k, v)
                except Exception:
                    pass
            # Normalize camelCase compatibility keys used by templates/services
            r["recordTime"] = r["record_time"]
            r["headtimeGMT"] = r["headtime_gmt"]
            r["contentLength"] = r["content_length"]
        return rows

    def get_latest_record(
        self, group_id: str | int, user_id: str | int
    ) -> dict[str, Any] | None:
        row = self.query_one(
            """
            SELECT id, group_id, user_id, record_time, record_ts, nickname, card,
                   title, role, level, join_time, last_sent_time, headtime,
                   headtime_gmt, avatar_hash, content_length, extra_json
            FROM identity_records
            WHERE group_id = ? AND user_id = ?
            ORDER BY id DESC LIMIT 1
            """,
            (str(group_id), str(user_id)),
        )
        if not row:
            return None
        row["recordTime"] = row["record_time"]
        row["headtimeGMT"] = row["headtime_gmt"]
        row["contentLength"] = row["content_length"]
        return row

    def has_member_history(self, group_id: str | int, user_id: str | int) -> bool:
        row = self.query_one(
            "SELECT 1 AS ok FROM identity_records WHERE group_id = ? AND user_id = ? LIMIT 1",
            (str(group_id), str(user_id)),
        )
        return row is not None

    def append_identity_record(
        self,
        group_id: str | int,
        user_id: str | int,
        record: dict[str, Any],
        max_save_length: int,
    ) -> int:
        gid = str(group_id)
        uid = str(user_id)
        now_ts = int(record.get("record_ts") or time.time())
        record_time = str(
            record.get("recordTime")
            or record.get("record_time")
            or time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(now_ts + 8 * 3600))
        )

        def _tx(c: sqlite3.Connection) -> int:
            cur = c.execute(
                """
                INSERT INTO identity_records (
                    group_id, user_id, record_time, record_ts, nickname, card,
                    title, role, level, join_time, last_sent_time, headtime,
                    headtime_gmt, avatar_hash, content_length, extra_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    gid,
                    uid,
                    record_time,
                    now_ts,
                    str(record.get("nickname") or ""),
                    str(record.get("card") or ""),
                    str(record.get("title") or ""),
                    str(record.get("role") or "member"),
                    int(record["level"]) if record.get("level") is not None else None,
                    int(record["join_time"]) if record.get("join_time") else None,
                    int(record["last_sent_time"])
                    if record.get("last_sent_time")
                    else None,
                    int(record["headtime"]) if record.get("headtime") else None,
                    record.get("headtimeGMT") or record.get("headtime_gmt"),
                    record.get("avatar_hash"),
                    int(record["contentLength"])
                    if record.get("contentLength") is not None
                    else (
                        int(record["content_length"])
                        if record.get("content_length") is not None
                        else None
                    ),
                    json.dumps(record.get("extra") or {}, ensure_ascii=False)
                    if record.get("extra")
                    else None,
                ),
            )
            row_id = int(cur.lastrowid or 0)
            # Keep at most max_save_length records (FIFO eviction)
            cnt = c.execute(
                "SELECT COUNT(*) FROM identity_records WHERE group_id = ? AND user_id = ?",
                (gid, uid),
            ).fetchone()[0]
            if cnt > max_save_length:
                overflow = cnt - max_save_length
                c.execute(
                    """
                    DELETE FROM identity_records WHERE id IN (
                        SELECT id FROM identity_records
                        WHERE group_id = ? AND user_id = ?
                        ORDER BY id ASC LIMIT ?
                    )
                    """,
                    (gid, uid, overflow),
                )
            return row_id

        return self.run_tx(_tx)

    def bump_last_sent_time(
        self, group_id: str | int, user_id: str | int, last_sent_time: int
    ) -> None:
        self.execute(
            """
            UPDATE identity_records SET last_sent_time = ?
            WHERE id = (
                SELECT id FROM identity_records
                WHERE group_id = ? AND user_id = ?
                ORDER BY id DESC LIMIT 1
            ) AND (last_sent_time IS NULL OR last_sent_time < ?)
            """,
            (int(last_sent_time), str(group_id), str(user_id), int(last_sent_time)),
        )

    def delete_records_by_indices(
        self, group_id: str | int, user_id: str | int, one_based_indices: list[int]
    ) -> tuple[list[int], list[int]]:
        """Delete 1-based record indices. Returns (deleted_indices, invalid_indices)."""
        gid = str(group_id)
        uid = str(user_id)

        def _tx(c: sqlite3.Connection) -> tuple[list[int], list[int]]:
            rows = c.execute(
                "SELECT id FROM identity_records WHERE group_id = ? AND user_id = ? ORDER BY id ASC",
                (gid, uid),
            ).fetchall()
            deleted: list[int] = []
            invalid: list[int] = []
            ids_to_del: list[int] = []
            for idx in sorted(set(one_based_indices)):
                if 1 <= idx <= len(rows):
                    ids_to_del.append(int(rows[idx - 1][0]))
                    deleted.append(idx)
                else:
                    invalid.append(idx)
            if ids_to_del:
                placeholders = ",".join("?" * len(ids_to_del))
                c.execute(
                    f"DELETE FROM identity_records WHERE id IN ({placeholders})",
                    tuple(ids_to_del),
                )
            return deleted, invalid

        return self.run_tx(_tx)

    def list_group_ids_with_history(self) -> list[str]:
        rows = self.query(
            "SELECT DISTINCT group_id FROM identity_records ORDER BY group_id"
        )
        return [str(r["group_id"]) for r in rows]

    def list_group_member_histories(self, group_id: str | int) -> dict[str, list[dict[str, Any]]]:
        rows = self.query(
            """
            SELECT id, group_id, user_id, record_time, record_ts, nickname, card,
                   title, role, level, join_time, last_sent_time, headtime,
                   headtime_gmt, avatar_hash, content_length
            FROM identity_records
            WHERE group_id = ?
            ORDER BY user_id ASC, id ASC
            """,
            (str(group_id),),
        )
        grouped: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            r["recordTime"] = r["record_time"]
            r["headtimeGMT"] = r["headtime_gmt"]
            r["contentLength"] = r["content_length"]
            grouped.setdefault(str(r["user_id"]), []).append(r)
        return grouped

    def referenced_avatar_hashes(self) -> set[str]:
        rows = self.query(
            "SELECT DISTINCT avatar_hash FROM identity_records WHERE avatar_hash IS NOT NULL AND avatar_hash != ''"
        )
        return {str(r["avatar_hash"]) for r in rows}

    # ---------- Remarks ----------

    def get_remarks(self, group_id: str | int, user_id: str | int) -> list[dict[str, Any]]:
        return self.query(
            """
            SELECT id, content, created_at FROM member_remarks
            WHERE group_id = ? AND user_id = ? ORDER BY id ASC
            """,
            (str(group_id), str(user_id)),
        )

    def add_remark(self, group_id: str | int, user_id: str | int, content: str) -> int:
        return self.execute_lastrowid(
            "INSERT INTO member_remarks(group_id, user_id, content, created_at) VALUES (?, ?, ?, ?)",
            (str(group_id), str(user_id), content.strip(), int(time.time())),
        )

    def delete_remark_by_index(
        self, group_id: str | int, user_id: str | int, one_based_index: int
    ) -> bool:
        rows = self.get_remarks(group_id, user_id)
        if not (1 <= one_based_index <= len(rows)):
            return False
        self.execute(
            "DELETE FROM member_remarks WHERE id = ?", (rows[one_based_index - 1]["id"],)
        )
        return True

    def clear_remarks(self, group_id: str | int, user_id: str | int) -> int:
        return self.execute(
            "DELETE FROM member_remarks WHERE group_id = ? AND user_id = ?",
            (str(group_id), str(user_id)),
        )

    # ---------- Tracked Bot Messages ----------

    def track_message(
        self,
        message_id: str | int,
        group_id: str | int,
        requester_id: str | int | None = None,
    ) -> None:
        mid = str(message_id or "").strip()
        if not mid:
            return
        self.execute(
            """
            INSERT INTO tracked_messages(message_id, group_id, requester_id, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(message_id) DO UPDATE SET
                group_id=excluded.group_id,
                requester_id=excluded.requester_id,
                created_at=excluded.created_at
            """,
            (
                mid,
                str(group_id),
                str(requester_id) if requester_id is not None else None,
                int(time.time()),
            ),
        )

    def get_tracked_message(self, message_id: str | int) -> dict[str, Any] | None:
        mid = str(message_id or "").strip()
        if not mid:
            return None
        row = self.query_one(
            "SELECT message_id, group_id, requester_id, created_at FROM tracked_messages WHERE message_id = ?",
            (mid,),
        )
        if not row:
            return None
        if int(time.time()) - int(row["created_at"]) > 86400:
            self.execute("DELETE FROM tracked_messages WHERE message_id = ?", (mid,))
            return None
        return row

    def prune_tracked_messages(self, max_age_sec: int = 86400) -> int:
        cutoff = int(time.time()) - max_age_sec
        return self.execute(
            "DELETE FROM tracked_messages WHERE created_at < ?", (cutoff,)
        )

    # ---------- Group / Member Name Helpers ----------

    def member_names(self, group_id: int | str) -> dict[str, str]:
        gid_int = None
        try:
            gid_int = int(group_id)
        except (TypeError, ValueError):
            pass
        names: dict[str, str] = {}
        if gid_int is not None:
            for r in self.query(
                "SELECT user_id, latest_card, latest_nickname FROM group_members WHERE group_id = ?",
                (gid_int,),
            ):
                n = r.get("latest_card") or r.get("latest_nickname") or ""
                if n:
                    names[str(r["user_id"])] = str(n)
        for r in self.query(
            """
            SELECT user_id, card, nickname FROM identity_records
            WHERE group_id = ? AND id IN (
                SELECT MAX(id) FROM identity_records WHERE group_id = ? GROUP BY user_id
            )
            """,
            (str(group_id), str(group_id)),
        ):
            uid = str(r["user_id"])
            if uid not in names:
                n = r.get("card") or r.get("nickname") or ""
                if n:
                    names[uid] = str(n)
        return names

    def group_display_name(self, group_id: int | str) -> str:
        try:
            row = self.query_one(
                "SELECT group_name FROM groups WHERE group_id = ?", (int(group_id),)
            )
            if row and row.get("group_name"):
                return str(row["group_name"])
        except (TypeError, ValueError):
            pass
        return str(group_id)

    def db_size_bytes(self) -> int:
        total = 0
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(self.db_path) + suffix)
            try:
                if p.exists():
                    total += p.stat().st_size
            except OSError:
                pass
        return total

    def vacuum_into(self, dest: Path) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            dest.unlink()
        with self._lock:
            escaped = str(dest).replace("'", "''")
            self.conn.execute(f"VACUUM INTO '{escaped}'")

    def vacuum_in_place(self) -> None:
        with self._lock:
            self.conn.execute("VACUUM")
