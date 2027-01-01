"""Live session coverage tracking, interval merging, and gap-report builder."""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from typing import Any

from ..core.config import PLUGIN_VERSION, TZ_OFFSET_SEC, KhConfig
from ..core.db import KhDatabase
from ..core.renderer import KhRenderer

_SH_TZ = timezone(timedelta(seconds=TZ_OFFSET_SEC))


def merge_intervals(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    valid = sorted((int(a), int(b)) for a, b in intervals if int(b) > int(a))
    if not valid:
        return []
    merged = [valid[0]]
    for start, end in valid[1:]:
        ps, pe = merged[-1]
        if start <= pe:
            merged[-1] = (ps, max(pe, end))
        else:
            merged.append((start, end))
    return merged


def gaps_for(from_at: int, to_at: int, rows: list[dict[str, Any]]) -> list[dict[str, int]]:
    if to_at <= from_at:
        return []
    merged = merge_intervals(
        [
            (max(from_at, int(r["from_at"])), min(to_at, int(r["to_at"])))
            for r in rows
            if int(r["to_at"]) > from_at and int(r["from_at"]) < to_at
        ]
    )
    gaps: list[dict[str, int]] = []
    cursor = from_at
    for start, end in merged:
        if start > cursor:
            gaps.append({"from_at": cursor, "to_at": start})
        cursor = max(cursor, end)
    if cursor < to_at:
        gaps.append({"from_at": cursor, "to_at": to_at})
    return gaps


def union_gaps(a: list[dict[str, int]], b: list[dict[str, int]]) -> list[dict[str, int]]:
    merged = merge_intervals([(x["from_at"], x["to_at"]) for x in a + b])
    return [{"from_at": s, "to_at": e} for s, e in merged]


def record_coverage(
    db: KhDatabase,
    group_id: int,
    kind: str,
    from_at: int,
    to_at: int,
    source: str = "backfill",
) -> None:
    if to_at <= from_at:
        return
    now = int(time.time())

    def _tx(c):
        rows = c.execute(
            """
            SELECT id, from_at, to_at FROM stats_coverage
            WHERE group_id = ? AND kind = ? AND source = ?
              AND to_at >= ? AND from_at <= ?
            """,
            (group_id, kind, source, from_at, to_at),
        ).fetchall()
        ns, ne = from_at, to_at
        ids = []
        for r in rows:
            ids.append(int(r[0]))
            ns = min(ns, int(r[1]))
            ne = max(ne, int(r[2]))
        if ids:
            ph = ",".join("?" * len(ids))
            c.execute(f"DELETE FROM stats_coverage WHERE id IN ({ph})", tuple(ids))
        c.execute(
            """
            INSERT INTO stats_coverage(group_id, kind, from_at, to_at, source, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (group_id, kind, ns, ne, source, now),
        )

    db.run_tx(_tx)


def coverage_rows(
    db: KhDatabase,
    group_id: int,
    kind: str = "metrics",
    now: int | None = None,
    *,
    ignore_empty: bool = False,
) -> list[dict[str, Any]]:
    now_sec = int(now if now is not None else time.time())
    sql = "SELECT from_at, to_at, source FROM stats_coverage WHERE group_id = ? AND kind = ?"
    if ignore_empty:
        sql += " AND source != 'empty'"
    rows = db.query(sql, (group_id, kind))
    live = db.query(
        "SELECT started_at, last_safe_at FROM stats_live_session WHERE group_id = ? AND kind = ?",
        (group_id, kind),
    )
    for lr in live:
        s = int(lr["started_at"])
        e = int(lr["last_safe_at"])
        if now_sec - e <= 120:
            e = max(e, now_sec)
        if e > s:
            rows.append({"from_at": s, "to_at": e, "source": "live"})
    return rows


def reconcile_live_sessions(db: KhDatabase) -> None:
    rows = db.query(
        "SELECT group_id, kind, self_id, started_at, last_safe_at FROM stats_live_session"
    )
    for r in rows:
        if int(r["last_safe_at"]) > int(r["started_at"]):
            record_coverage(
                db,
                int(r["group_id"]),
                str(r["kind"]),
                int(r["started_at"]),
                int(r["last_safe_at"]),
                source="live",
            )
    if rows:
        db.execute("DELETE FROM stats_live_session")


def heartbeat_live(
    db: KhDatabase, group_id: int, self_id: str, kind: str = "metrics"
) -> None:
    now = int(time.time())
    db.execute(
        """
        INSERT INTO stats_live_session(group_id, kind, self_id, started_at, last_safe_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(group_id, kind, self_id) DO UPDATE SET
            last_safe_at = MAX(last_safe_at, excluded.last_safe_at)
        """,
        (group_id, kind, str(self_id), now, now),
    )


def _fmt_dur(sec: int) -> str:
    sec = max(0, sec)
    if sec < 60:
        return f"{sec}秒"
    if sec < 3600:
        return f"{sec // 60}分钟"
    if sec < 86400:
        h, m = divmod(sec // 60, 60)
        return f"{h}小时{m}分" if m else f"{h}小时"
    d, h = divmod(sec // 3600, 24)
    return f"{d}天{h}小时" if h else f"{d}天"


class GapReportService:
    def __init__(self, cfg: KhConfig, db: KhDatabase, renderer: KhRenderer) -> None:
        self.cfg = cfg
        self.db = db
        self.renderer = renderer

    def build_gap_report(
        self, group_id: int, group_name: str, days: int = 3
    ) -> dict[str, Any]:
        days = max(1, min(60, int(days)))
        now = int(time.time())
        from_at = now - days * 86400
        rows = coverage_rows(self.db, group_id, "metrics", now)
        merged = merge_intervals(
            [
                (max(from_at, int(r["from_at"])), min(now, int(r["to_at"])))
                for r in rows
                if int(r["to_at"]) > from_at and int(r["from_at"]) < now
            ]
        )
        gaps = gaps_for(from_at, now, rows)
        total_span = max(1, now - from_at)
        covered_sec = sum(e - s for s, e in merged)
        gap_total = sum(g["to_at"] - g["from_at"] for g in gaps)
        max_gap = max((g["to_at"] - g["from_at"] for g in gaps), default=0)

        bars: list[dict[str, Any]] = []
        for s, e in merged:
            bars.append(
                {
                    "kind": "cover",
                    "left": round((s - from_at) / total_span * 100, 2),
                    "width": round(max(0.2, (e - s) / total_span * 100), 2),
                }
            )
        for g in gaps:
            bars.append(
                {
                    "kind": "gap",
                    "left": round((g["from_at"] - from_at) / total_span * 100, 2),
                    "width": round(max(0.2, (g["to_at"] - g["from_at"]) / total_span * 100), 2),
                }
            )

        day_rows: list[dict[str, Any]] = []
        today_dt = datetime.fromtimestamp(now, tz=_SH_TZ).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        for i in range(days - 1, -1, -1):
            ds = int((today_dt - timedelta(days=i)).timestamp())
            de = min(now, ds + 86400)
            if de <= ds:
                continue
            dspan = max(1, de - ds)
            dm = merge_intervals(
                [
                    (max(ds, int(r["from_at"])), min(de, int(r["to_at"])))
                    for r in rows
                    if int(r["to_at"]) > ds and int(r["from_at"]) < de
                ]
            )
            dcov = sum(e - s for s, e in dm)
            dgaps = len(gaps_for(ds, de, rows))
            day_rows.append(
                {
                    "label": datetime.fromtimestamp(ds, tz=_SH_TZ).strftime("%m-%d"),
                    "coverage": round(dcov / dspan * 100, 1),
                    "gaps": dgaps,
                }
            )

        sorted_gaps = sorted(gaps, key=lambda g: g["to_at"] - g["from_at"], reverse=True)
        top_gaps = []
        for g in sorted_gaps[:10]:
            s_dt = datetime.fromtimestamp(g["from_at"], tz=_SH_TZ).strftime("%m-%d %H:%M")
            e_dt = datetime.fromtimestamp(g["to_at"], tz=_SH_TZ).strftime("%m-%d %H:%M")
            cnt_row = self.db.query_one(
                "SELECT COUNT(*) AS cnt FROM messages WHERE group_id = ? AND occurred_at >= ? AND occurred_at < ?",
                (group_id, g["from_at"], g["to_at"]),
            )
            top_gaps.append(
                {
                    "when": f"{s_dt} ~ {e_dt}",
                    "duration": _fmt_dur(g["to_at"] - g["from_at"]),
                    "messages": int((cnt_row or {}).get("cnt") or 0),
                }
            )

        mode = self.cfg.message_stats_backfill
        mode_map = {
            "manual": "当前为手动补录模式（可发 /kh补录 补齐空洞）",
            "recent": "自动补录已开启（每 10 分钟补最近 3 天空洞）",
            "on": "全量自动补录已开启（每 30 分钟巡检）",
            "off": "自动补录已禁用",
        }
        return {
            "groupId": str(group_id),
            "groupName": group_name or str(group_id),
            "days": days,
            "rangeText": (
                f"{datetime.fromtimestamp(from_at, tz=_SH_TZ).strftime('%m-%d %H:%M')}"
                f" → {datetime.fromtimestamp(now, tz=_SH_TZ).strftime('%m-%d %H:%M')}"
            ),
            "coverageText": f"{covered_sec / total_span * 100:.1f}%",
            "gapCount": len(gaps),
            "gapTotalText": _fmt_dur(gap_total),
            "maxGapText": _fmt_dur(max_gap),
            "bars": bars,
            "dayRows": day_rows,
            "gaps": top_gaps,
            "moreGapText": f"其余 {len(gaps) - 10} 个较短空洞未列出" if len(gaps) > 10 else "",
            "autoNote": mode_map.get(mode, ""),
            "bodyScale": self.renderer.body_scale(min(115, self.cfg.render_scale)),
            "footer": f"astrbot_plugin_kh v{PLUGIN_VERSION} · 基于 yhArcadia/kh-plugin",
        }

    async def render_gaps(self, group_id: int, group_name: str, days: int = 3) -> bytes:
        data = self.build_gap_report(group_id, group_name, days=days)
        return await self.renderer.screenshot("gaps.html", data)
