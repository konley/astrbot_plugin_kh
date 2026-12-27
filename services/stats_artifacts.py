"""Maintenance artifacts: backup tar.gz, CSV/JSON export, text purge, and /kh统计."""

from __future__ import annotations

import asyncio
import csv
import io
import json
import tarfile
import time
import uuid
from pathlib import Path
from typing import Any

from ..core.avatars import AvatarStore
from ..core.config import PLUGIN_VERSION, KhConfig
from ..core.db import KhDatabase
from ..core.fulltext import FulltextGate


def _fmt_bytes(num: int) -> str:
    n = float(max(0, num))
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024.0:
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024.0
    return f"{n:.2f} TB"


class StatsArtifactsService:
    def __init__(
        self,
        cfg: KhConfig,
        db: KhDatabase,
        avatars: AvatarStore,
        fulltext_gate: FulltextGate,
    ) -> None:
        self.cfg = cfg
        self.db = db
        self.avatars = avatars
        self.fulltext_gate = fulltext_gate

    def build_statistics_text(self, *, mask: bool = True) -> str:
        heads = self.avatars.heads_disk_usage()
        orphans = self.avatars.list_orphans()
        db_bytes = self.db.db_size_bytes()
        id_groups = self.db.query_one("SELECT COUNT(DISTINCT group_id) AS cnt FROM identity_records")
        id_users = self.db.query_one("SELECT COUNT(DISTINCT group_id || ':' || user_id) AS cnt FROM identity_records")
        id_rows = self.db.query_one("SELECT COUNT(*) AS cnt FROM identity_records")
        msg_rows = self.db.query_one("SELECT COUNT(*) AS cnt FROM messages")
        txt_rows = self.db.query_one("SELECT COUNT(*) AS cnt FROM message_texts")
        lines = [
            f"📊 astrbot_plugin_kh v{PLUGIN_VERSION} 运行统计",
            f"• 身份存档：{int((id_groups or {}).get('cnt') or 0)} 群 / {int((id_users or {}).get('cnt') or 0)} 人次 / {int((id_rows or {}).get('cnt') or 0)} 条记录",
            f"• 头像仓库：{heads['count']} 张（{_fmt_bytes(heads['bytes'])}）",
            f"• 闲置归档：{orphans['count']} 张（{_fmt_bytes(orphans['total_bytes'])}）",
            f"• 数据库体积：{_fmt_bytes(db_bytes)}（SQLite WAL）",
            f"• 发言统计：{'已开启' if self.cfg.message_stats_enabled else '已关闭'} · 共 {int((msg_rows or {}).get('cnt') or 0)} 条指标",
            f"• 正文留存：{'已授权开启' if self.fulltext_gate.can_retain_text() else '未开启（默认保护）'} · 已存 {int((txt_rows or {}).get('cnt') or 0)} 条",
            f"• 群黑名单（静默记录/仅管理员）：{len(self.cfg.group_blacklist)} 个"
            + ("" if mask else f"（{', '.join(self.cfg.group_blacklist) or '无'}）"),
        ]
        if self.db.paused_reason:
            lines.append(f"⚠️ 写入暂停：{self.db.paused_reason}")
        return "\n".join(lines)

    async def create_backup(self) -> Path:
        self.cfg.backups_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        uid = uuid.uuid4().hex[:8]
        snap = self.cfg.backups_dir / f".snapshot-{uid}.sqlite"
        archive = self.cfg.backups_dir / f"kh-backup-{stamp}-{uid}.tar.gz"
        db_bytes = self.db.db_size_bytes()
        heads_bytes = self.avatars.heads_disk_usage()["bytes"]
        ok, _ = self.db.check_disk_space(extra_bytes=db_bytes + heads_bytes)
        if not ok:
            raise RuntimeError("磁盘剩余空间不足，已中止备份。")

        def _work() -> Path:
            self.db.vacuum_into(snap)
            try:
                with tarfile.open(archive, "w:gz") as tf:
                    tf.add(snap, arcname="kh.sqlite")
                    if self.cfg.heads_dir.is_dir():
                        tf.add(self.cfg.heads_dir, arcname="heads")
                    if self.cfg.wordcloud_dict_path.is_file():
                        tf.add(self.cfg.wordcloud_dict_path, arcname="wordcloud-dict.json")
                    if self.cfg.bots_path.is_file():
                        tf.add(self.cfg.bots_path, arcname="message-stats-bots.json")
                return archive
            finally:
                if snap.exists():
                    snap.unlink()

        return await asyncio.to_thread(_work)

    async def export_messages(self, fmt: str = "csv", group_id: int | None = None) -> Path:
        fmt = "json" if fmt.lower() == "json" else "csv"
        self.cfg.backups_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        out_path = self.cfg.backups_dir / f"kh-export-{stamp}.{fmt}"
        where = "WHERE group_id = ?" if group_id else ""
        params = (group_id,) if group_id else ()

        def _work() -> Path:
            rows = self.db.query(
                f"""
                SELECT group_id, user_id, occurred_at, primary_type, text_chars,
                       image_count, face_count, emoji_count
                FROM messages {where} ORDER BY occurred_at ASC, id ASC
                """,
                params,
            )
            if fmt == "json":
                out_path.write_text(
                    json.dumps(rows, ensure_ascii=False), encoding="utf-8"
                )
            else:
                buf = io.StringIO()
                writer = csv.writer(buf, lineterminator="\r\n")
                writer.writerow(
                    [
                        "group_id",
                        "user_id",
                        "occurred_at",
                        "primary_type",
                        "text_chars",
                        "image_count",
                        "face_count",
                        "emoji_count",
                    ]
                )
                for r in rows:
                    writer.writerow(
                        [
                            r["group_id"],
                            r["user_id"],
                            r["occurred_at"],
                            r["primary_type"],
                            r["text_chars"],
                            r["image_count"],
                            r["face_count"],
                            r["emoji_count"],
                        ]
                    )
                out_path.write_text(buf.getvalue(), encoding="utf-8")
            return out_path

        return await asyncio.to_thread(_work)

    async def purge_text(self) -> int:
        def _work() -> int:
            deleted = 0
            while True:
                n = self.db.execute(
                    "DELETE FROM message_texts WHERE message_row_id IN (SELECT message_row_id FROM message_texts LIMIT 5000)"
                )
                deleted += n
                if n < 5000:
                    break
            return deleted

        return await asyncio.to_thread(_work)
