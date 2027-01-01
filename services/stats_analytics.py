"""Message stats panorama cards, rhythm leaderboards, and interaction relation graphs."""

from __future__ import annotations

import calendar
import json
import math
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from ..core.avatars import AvatarStore
from ..core.config import PLUGIN_VERSION, TZ_OFFSET_SEC, KhConfig
from ..core.db import KhDatabase
from ..core.fulltext import FulltextGate
from ..core.renderer import KhRenderer

from .stats_bots import BotRegistry
from .stats_coverage import coverage_rows, merge_intervals
from .stats_wordcloud import WordcloudService

_SH_TZ = timezone(timedelta(seconds=TZ_OFFSET_SEC))
RHYTHM_MIN_MESSAGES = 20
RHYTHM_MIN_ACTIVE_DAYS = 3

TYPE_COLORS = {
    "文字": "#38bdf8",
    "图片": "#34d399",
    "表情": "#fbbf24",
    "提及/回复": "#a78bfa",
    "卡片": "#fb7185",
    "视频": "#60a5fa",
    "语音": "#2dd4bf",
    "文件": "#94a3b8",
    "转发": "#f97316",
    "其他": "#cbd5e1",
}


def resolve_time_range(days: int | None) -> tuple[int, int, str, str, str, int]:
    now = int(time.time())
    today = datetime.fromtimestamp(now, tz=_SH_TZ).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    if days is None or days <= 0:
        end_dt = datetime.fromtimestamp(now, tz=_SH_TZ)
        return 0, now + 1, "全部时间", "", end_dt.strftime("%Y-%m-%d"), 0
    days = max(1, min(730, int(days)))
    start_dt = today - timedelta(days=days - 1)
    start_ts = int(start_dt.timestamp())
    end_dt = datetime.fromtimestamp(now, tz=_SH_TZ)
    return (
        start_ts,
        now + 1,
        f"近 {days} 天",
        start_dt.strftime("%Y-%m-%d"),
        end_dt.strftime("%Y-%m-%d"),
        days,
    )


def _fmt_num(n: int | float) -> str:
    v = int(n)
    if v >= 10000:
        return f"{v / 10000:.1f}w"
    return str(v)


def _longest_streak(sorted_dates: list[int]) -> int:
    if not sorted_dates:
        return 0
    best = 1
    cur = 1
    prev_dt = datetime.strptime(str(sorted_dates[0]), "%Y%m%d")
    for d in sorted_dates[1:]:
        dt = datetime.strptime(str(d), "%Y%m%d")
        if (dt - prev_dt).days == 1:
            cur += 1
            best = max(best, cur)
        elif dt != prev_dt:
            cur = 1
        prev_dt = dt
    return best


def _pct_trend(curr: int, prev: int) -> str:
    if prev <= 0:
        return "+100%" if curr > 0 else ""
    diff = (curr - prev) / prev * 100
    sign = "+" if diff >= 0 else ""
    return f"{sign}{diff:.0f}%"


def _fmt_pct(value: float) -> str:
    s = f"{float(value):.1f}"
    if s.endswith(".0"):
        s = s[:-2]
    return f"{s}%"


def _percentile_rank(value: float, values: list[float]) -> float:
    nums = sorted(v for v in values if math.isfinite(v))
    if len(nums) < 2:
        return 0.5
    below = 0
    equal = 0
    for item in nums:
        if item < value:
            below += 1
        elif item == value:
            equal += 1
    return max(0.05, min(0.98, (below + equal / 2.0) / len(nums)))


def _safe_script_json(obj: Any) -> str:
    return (
        json.dumps(obj, ensure_ascii=False)
        .replace("</", "<\\/")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _shift_month(year: int, month: int, delta: int) -> tuple[int, int]:
    total = year * 12 + (month - 1) + delta
    return total // 12, total % 12 + 1


class StatsAnalyticsService:
    def __init__(
        self,
        cfg: KhConfig,
        db: KhDatabase,
        avatars: AvatarStore,
        bots: BotRegistry,
        fulltext_gate: FulltextGate,
        wordcloud: WordcloudService,
        renderer: KhRenderer,
    ) -> None:
        self.cfg = cfg
        self.db = db
        self.avatars = avatars
        self.bots = bots
        self.fulltext_gate = fulltext_gate
        self.wordcloud = wordcloud
        self.renderer = renderer

    def _compute_types(self, row: dict[str, Any]) -> list[dict[str, Any]]:
        buckets = {
            "文字": int(row.get("t_text") or 0),
            "图片": int(row.get("t_image") or 0),
            "表情": int(row.get("t_face") or 0),
            "提及/回复": int(row.get("t_mention") or 0),
            "卡片": int(row.get("t_card") or 0),
            "视频": int(row.get("t_video") or 0),
            "语音": int(row.get("t_audio") or 0),
            "文件": int(row.get("t_file") or 0),
            "转发": int(row.get("t_forward") or 0),
            "其他": int(row.get("t_other") or 0),
        }
        items = [(k, v) for k, v in buckets.items() if v > 0]
        total = max(1, sum(v for _, v in items))
        items.sort(key=lambda x: -x[1])
        top5 = items[:5]
        rest = sum(v for _, v in items[5:])
        if rest > 0:
            top5.append(("其他", rest))
        return [
            {
                "name": k,
                "count": v,
                "percent": round(v / total * 100, 1),
                "color": TYPE_COLORS.get(k, "#94a3b8"),
            }
            for k, v in top5
        ]

    def _length_distribution(self, where_sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
        row = self.db.query_one(
            f"""
            SELECT
                SUM(CASE WHEN text_chars BETWEEN 1 AND 4 THEN 1 ELSE 0 END) AS b1,
                SUM(CASE WHEN text_chars BETWEEN 5 AND 15 THEN 1 ELSE 0 END) AS b2,
                SUM(CASE WHEN text_chars BETWEEN 16 AND 50 THEN 1 ELSE 0 END) AS b3,
                SUM(CASE WHEN text_chars > 50 THEN 1 ELSE 0 END) AS b4
            FROM messages WHERE {where_sql} AND text_chars > 0
            """,
            params,
        ) or {}
        vals = [
            ("1-4字", int(row.get("b1") or 0)),
            ("5-15字", int(row.get("b2") or 0)),
            ("16-50字", int(row.get("b3") or 0)),
            ("50字+", int(row.get("b4") or 0)),
        ]
        tot = max(1, sum(v for _, v in vals))
        return [{"label": k, "count": v, "percent": round(v / tot * 100, 1)} for k, v in vals]

    def _time_charts(
        self,
        gid: int,
        where_sql: str,
        params: tuple[Any, ...],
        end_ts: int,
        *,
        start_ts: int | None = None,
        cal_where_sql: str | None = None,
        cal_params: tuple[Any, ...] | None = None,
    ) -> dict[str, Any]:
        # Period-scoped 24h curve + workday vs weekend + 7x24 matrix
        rows = self.db.query(
            f"SELECT local_date, (local_hour % 100) AS hr, COUNT(*) AS n FROM messages WHERE {where_sql} GROUP BY local_date, hr",
            params,
        )
        hours = [0] * 24
        workday = [0] * 24
        weekend = [0] * 24
        matrix = [[0] * 24 for _ in range(7)]
        daily: dict[int, int] = {}
        period_day_hour: dict[tuple[int, int], int] = {}
        for r in rows:
            ld = int(r["local_date"])
            hr = int(r["hr"])
            n = int(r["n"])
            hours[hr] += n
            daily[ld] = daily.get(ld, 0) + n
            period_day_hour[(ld, hr)] = period_day_hour.get((ld, hr), 0) + n
            try:
                wd = datetime.strptime(str(ld), "%Y%m%d").weekday()
            except ValueError:
                wd = 0
            matrix[wd][hr] += n
            if wd >= 5:
                weekend[hr] += n
            else:
                workday[hr] += n

        now_ts = min(end_ts - 1, int(time.time()))
        today_dt = datetime.fromtimestamp(now_ts, tz=_SH_TZ).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        today_int = int(today_dt.strftime("%Y%m%d"))
        start_y, start_m = _shift_month(today_dt.year, today_dt.month, -11)
        cal_origin_ts = int(datetime(start_y, start_m, 1, tzinfo=_SH_TZ).timestamp())

        # Use full 12-month history for 60d fingerprint & annual calendar so short windows
        # like 7d/30d don't render earlier covered days as zero messages.
        if (
            cal_where_sql is not None
            and cal_params is not None
            and (start_ts is None or start_ts > cal_origin_ts)
        ):
            cal_rows = self.db.query(
                f"SELECT local_date, (local_hour % 100) AS hr, COUNT(*) AS n FROM messages WHERE {cal_where_sql} GROUP BY local_date, hr",
                cal_params,
            )
            day_hour_map: dict[tuple[int, int], int] = {}
            cal_daily: dict[int, int] = {}
            for r in cal_rows:
                ld = int(r["local_date"])
                hr = int(r["hr"])
                n = int(r["n"])
                day_hour_map[(ld, hr)] = day_hour_map.get((ld, hr), 0) + n
                cal_daily[ld] = cal_daily.get(ld, 0) + n
        else:
            day_hour_map = period_day_hour
            cal_daily = daily

        cov = coverage_rows(self.db, gid, "metrics", int(time.time()))
        cov_merged = merge_intervals(
            [
                (int(r["from_at"]), int(r["to_at"]))
                for r in cov
                if int(r["to_at"]) > int(r["from_at"])
            ]
        )

        def _is_covered(day_start_ts: int) -> bool:
            day_end_ts = day_start_ts + 86400
            return any(e > day_start_ts and s < day_end_ts for s, e in cov_merged)

        # 60d x 24h pixel fingerprint (matching upstream stats-member/group.html D.days60)
        days60: list[dict[str, Any]] = []
        for i in range(59, -1, -1):
            d = today_dt - timedelta(days=i)
            d_int = int(d.strftime("%Y%m%d"))
            missing = d_int > today_int or not _is_covered(int(d.timestamp()))
            days60.append(
                {
                    "date": d.strftime("%m-%d"),
                    "missing": missing,
                    "hours": [day_hour_map.get((d_int, h), 0) for h in range(24)],
                }
            )

        # 12-month calendar heatmap (matching upstream stats-member/group.html D.calendarMonths)
        calendar_months: list[dict[str, Any]] = []
        for offset in range(-11, 1):
            yr, mo = _shift_month(today_dt.year, today_dt.month, offset)
            first_day = datetime(yr, mo, 1, tzinfo=_SH_TZ)
            days_in_month = calendar.monthrange(yr, mo)[1]
            # JS header is ['S', 'M', 'T', 'W', 'T', 'F', 'S'] -> Sunday=0 .. Saturday=6
            start_wd = (first_day.weekday() + 1) % 7
            days_arr: list[int] = []
            for day_num in range(1, days_in_month + 1):
                d_int = yr * 10000 + mo * 100 + day_num
                d_ts = int(datetime(yr, mo, day_num, tzinfo=_SH_TZ).timestamp())
                if d_int <= today_int and _is_covered(d_ts):
                    days_arr.append(cal_daily.get(d_int, 0))
                else:
                    days_arr.append(-1)
            calendar_months.append(
                {"name": f"{mo}月", "startWd": start_wd, "days": days_arr}
            )

        return {
            "hours": hours,
            "workdayHours": workday,
            "weekendHours": weekend,
            "weekdayHours": matrix,
            "days60": days60,
            "calendarMonths": calendar_months,
            "daily": daily,
        }

    def build_rhythm_data(
        self, group_id: int, start_ts: int, end_ts: int
    ) -> dict[str, list[dict[str, Any]]]:
        not_bot = self.bots.not_bot_sql("user_id")
        totals = self.db.query(
            f"""
            SELECT user_id,
                   COUNT(*) AS n,
                   COUNT(DISTINCT local_date) AS active_days,
                   SUM(CASE WHEN local_hour % 100 < 6 THEN 1 ELSE 0 END) AS night_n,
                   SUM(CASE WHEN local_hour % 100 BETWEEN 6 AND 8 THEN 1 ELSE 0 END) AS morning_n
            FROM messages
            WHERE group_id = ? AND occurred_at >= ? AND occurred_at < ? AND {not_bot}
            GROUP BY user_id
            HAVING n >= ? AND active_days >= ?
            """,
            (group_id, start_ts, end_ts, RHYTHM_MIN_MESSAGES, RHYTHM_MIN_ACTIVE_DAYS),
        )
        if not totals:
            return {"night": [], "early": [], "health": []}
        first_rows = self.db.query(
            f"""
            SELECT user_id, local_date, MIN(local_hour % 100) AS fh
            FROM messages
            WHERE group_id = ? AND occurred_at >= ? AND occurred_at < ? AND {not_bot}
            GROUP BY user_id, local_date
            """,
            (group_id, start_ts, end_ts),
        )
        fh_by_user: dict[str, list[int]] = {}
        for r in first_rows:
            fh_by_user.setdefault(str(r["user_id"]), []).append(int(r["fh"]))

        night_l, early_l, health_l = [], [], []
        for r in totals:
            uid = str(r["user_id"])
            n = int(r["n"])
            ad = int(r["active_days"])
            night_ratio = int(r["night_n"] or 0) / n
            fhs = fh_by_user.get(uid, [12])
            early_ratio = sum(1 for h in fhs if 6 <= h <= 8) / max(1, ad)
            if len(fhs) <= 1:
                regular = 1.0
            else:
                mean_h = sum(fhs) / len(fhs)
                var = sum((h - mean_h) ** 2 for h in fhs) / len(fhs)
                regular = max(0.0, min(1.0, 1.0 - math.sqrt(var) / 6.0))
            health_val = 0.5 * (1.0 - night_ratio) + 0.3 * early_ratio + 0.2 * regular
            night_s = round(night_ratio * 100)
            early_s = round(early_ratio * 100)
            health_s = round(health_val * 100)
            night_l.append(
                {
                    "uid": uid,
                    "score": night_s,
                    "scoreText": f"{night_s}%",
                    "detail": f"熬夜 {int(r['night_n'] or 0)}/{n} 条",
                }
            )
            early_l.append(
                {
                    "uid": uid,
                    "score": early_s,
                    "scoreText": f"{early_s}%",
                    "detail": f"早起 {sum(1 for h in fhs if 6 <= h <= 8)}/{ad} 天",
                }
            )
            health_l.append(
                {
                    "uid": uid,
                    "score": health_s,
                    "scoreText": f"{health_s}分",
                    "detail": f"规律度 {round(regular * 100)}%",
                }
            )
        night_l.sort(key=lambda x: (-x["score"], x["uid"]))
        early_l.sort(key=lambda x: (-x["score"], x["uid"]))
        health_l.sort(key=lambda x: (-x["score"], x["uid"]))
        for lst in (night_l, early_l, health_l):
            for idx, it in enumerate(lst, start=1):
                it["rank"] = idx
        return {"night": night_l, "early": early_l, "health": health_l}

    async def render_rhythm_board(
        self, group_id: int, group_name: str, days: int = 30, focus: str = "all"
    ) -> tuple[bytes | None, str | None]:
        start_ts, end_ts, range_label, _, _, _ = resolve_time_range(days)
        raw = self.build_rhythm_data(group_id, start_ts, end_ts)
        if not any(raw.values()):
            return None, f"暂无符合条件的成员（需至少 {RHYTHM_MIN_MESSAGES} 条发言且活跃 {RHYTHM_MIN_ACTIVE_DAYS} 天）。"
        names = self.db.member_names(group_id)

        async def _enrich(lst: list[dict[str, Any]], limit: int = 12) -> list[dict[str, Any]]:
            out = []
            for it in lst[:limit]:
                av, _ = await self.avatars.get_member_thumb_with_color(group_id, it["uid"])
                out.append({**it, "name": names.get(it["uid"]) or it["uid"], "avatar": av})
            return out

        cols_spec = [
            ("night", "熬夜榜", "0-6点发言占比"),
            ("early", "早起榜", "6-8点率先冒泡天数占比"),
            ("health", "养生榜", "低熬夜 + 早起 + 规律度"),
        ]
        if focus in ("night", "early", "health"):
            cols_spec = [c for c in cols_spec if c[0] == focus]
        columns = []
        for key, title, hint in cols_spec:
            columns.append(
                {
                    "key": key,
                    "title": title,
                    "hint": hint,
                    "items": await _enrich(raw[key], limit=20 if focus != "all" else 10),
                }
            )
        data = {
            "title": f"{group_name} · 作息榜单",
            "subtitle": f"{range_label} · 仅统计发言≥{RHYTHM_MIN_MESSAGES}条且活跃≥{RHYTHM_MIN_ACTIVE_DAYS}天成员",
            "single": len(columns) == 1,
            "columns": columns,
            "bodyScale": self.renderer.body_scale(min(110, self.cfg.render_scale)),
            "footer": f"astrbot_plugin_kh v{PLUGIN_VERSION} · 基于 yhArcadia/kh-plugin",
        }
        png = await self.renderer.screenshot("rhythm.html", data, viewport_width=1200)
        return png, None

    async def render_group_stats(
        self, group_id: int, group_name: str, days: int | None = 30
    ) -> tuple[bytes | None, str | None]:
        start_ts, end_ts, range_label, start_date, end_date, eff_days = resolve_time_range(days)
        not_bot = self.bots.not_bot_sql("user_id")
        where_sql = f"group_id = ? AND occurred_at >= ? AND occurred_at < ? AND {not_bot}"
        params = (group_id, start_ts, end_ts)

        agg = self.db.query_one(
            f"""
            SELECT COUNT(*) AS total,
                   COALESCE(SUM(text_chars),0) AS chars,
                   COUNT(DISTINCT local_date) AS active_days,
                   COUNT(DISTINCT user_id) AS speakers,
                   SUM(CASE WHEN primary_type='text' THEN 1 ELSE 0 END) AS t_text,
                   SUM(CASE WHEN primary_type='image' THEN 1 ELSE 0 END) AS t_image,
                   SUM(CASE WHEN primary_type IN ('face','mface') THEN 1 ELSE 0 END) AS t_face,
                   SUM(CASE WHEN primary_type IN ('at','reply') THEN 1 ELSE 0 END) AS t_mention,
                   SUM(CASE WHEN primary_type IN ('json','xml','card') THEN 1 ELSE 0 END) AS t_card,
                   SUM(CASE WHEN primary_type='video' THEN 1 ELSE 0 END) AS t_video,
                   SUM(CASE WHEN primary_type='record' THEN 1 ELSE 0 END) AS t_audio,
                   SUM(CASE WHEN primary_type='file' THEN 1 ELSE 0 END) AS t_file,
                   SUM(CASE WHEN primary_type='forward' THEN 1 ELSE 0 END) AS t_forward,
                   SUM(CASE WHEN primary_type IN ('poke','other') THEN 1 ELSE 0 END) AS t_other,
                   MIN(occurred_at) AS min_ts
            FROM messages WHERE {where_sql}
            """,
            params,
        ) or {}
        total = int(agg.get("total") or 0)
        if total <= 0:
            return None, "该时间段内没有群发言统计数据。"
        chars = int(agg.get("chars") or 0)
        active_days = int(agg.get("active_days") or 0)
        if eff_days == 0 and agg.get("min_ts"):
            start_ts = int(agg["min_ts"])
            start_date = datetime.fromtimestamp(start_ts, tz=_SH_TZ).strftime("%Y-%m-%d")
            eff_days = max(1, (end_ts - start_ts) // 86400 + 1)

        # Previous period trend
        trend = ""
        if days and days > 0:
            prev_row = self.db.query_one(
                f"SELECT COUNT(*) AS cnt FROM messages WHERE group_id=? AND occurred_at>=? AND occurred_at<? AND {not_bot}",
                (group_id, start_ts - days * 86400, start_ts),
            )
            trend = _pct_trend(total, int((prev_row or {}).get("cnt") or 0))

        # Ranking & power tiers
        names = self.db.member_names(group_id)
        rank_rows = self.db.query(
            f"""
            SELECT user_id, COUNT(*) AS cnt, COALESCE(SUM(text_chars),0) AS chars
            FROM messages WHERE {where_sql}
            GROUP BY user_id ORDER BY cnt DESC
            """,
            params,
        )
        ranking = []
        top_cnt = int(rank_rows[0]["cnt"]) if rank_rows else 1
        for idx, r in enumerate(rank_rows[:10]):
            uid = str(r["user_id"])
            av, _ = await self.avatars.get_member_thumb_with_color(group_id, uid)
            ranking.append(
                {
                    "rank": idx + 1,
                    "name": names.get(uid) or uid,
                    "avatar": av,
                    "count": int(r["cnt"]),
                    "countText": _fmt_num(r["cnt"]),
                    "charsText": _fmt_num(r["chars"]),
                    "barWidth": round(int(r["cnt"]) / max(1, top_cnt) * 100, 1),
                }
            )
        n_users = len(rank_rows)
        cuts = [
            math.ceil(n_users * 0.1),
            math.ceil(n_users * 0.4),
            math.ceil(n_users * 0.7),
            n_users,
        ]
        tier_specs = [
            ("核心主力", "#38bdf8"),
            ("常驻群友", "#34d399"),
            ("偶尔冒泡", "#fbbf24"),
            ("潜水员", "#94a3b8"),
        ]
        power_tiers = []
        cursor = 0
        for (label, color), cut in zip(tier_specs, cuts):
            part = sum(int(r["cnt"]) for r in rank_rows[cursor:cut])
            cursor = cut
            pct = round(part / total * 100, 1)
            if pct > 0:
                power_tiers.append({"name": label, "percent": pct, "color": color})
        top_share = power_tiers[0]["percent"] if power_tiers else 0.0

        # Best CP pairs (bidirectional)
        pair_rows = self.db.query(
            f"""
            SELECT user_id AS a, target_id AS b, SUM(n) AS cnt
            FROM message_mentions
            WHERE group_id=? AND occurred_at>=? AND occurred_at<? AND target_id>0
              AND kind IN ('at','reply') AND user_id!=target_id
              AND {self.bots.not_bot_sql('user_id')} AND {self.bots.not_bot_sql('target_id')}
            GROUP BY user_id, target_id
            """,
            (group_id, start_ts, end_ts),
        )
        edge_map = {(str(r["a"]), str(r["b"])): int(r["cnt"]) for r in pair_rows}
        cps = []
        seen_p: set[tuple[str, str]] = set()
        for (a, b), ab in edge_map.items():
            key = (min(a, b), max(a, b))
            if key in seen_p:
                continue
            ba = edge_map.get((b, a), 0)
            if ab > 0 and ba > 0:
                seen_p.add(key)
                cps.append((a, b, ab, ba, ab + ba))
        cps.sort(key=lambda x: -x[4])
        best_pairs = []
        for a, b, ab, ba, tot_p in cps[:5]:
            av_a, _ = await self.avatars.get_member_thumb_with_color(group_id, a)
            av_b, _ = await self.avatars.get_member_thumb_with_color(group_id, b)
            best_pairs.append(
                {
                    "leftName": names.get(a) or a,
                    "rightName": names.get(b) or b,
                    "leftAvatar": av_a,
                    "rightAvatar": av_b,
                    "count": tot_p,
                    "leftWidth": round(ab / tot_p * 100, 1),
                    "rightWidth": round(ba / tot_p * 100, 1),
                }
            )

        today_dt = datetime.fromtimestamp(min(end_ts - 1, int(time.time())), tz=_SH_TZ).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        cal_y, cal_m = _shift_month(today_dt.year, today_dt.month, -11)
        cal_start_ts = int(datetime(cal_y, cal_m, 1, tzinfo=_SH_TZ).timestamp())
        tc = self._time_charts(
            group_id,
            where_sql,
            params,
            end_ts,
            start_ts=start_ts,
            cal_where_sql=f"group_id = ? AND occurred_at >= ? AND occurred_at < ? AND {not_bot}",
            cal_params=(group_id, cal_start_ts, end_ts),
        )
        peak_day_int, peak_day_cnt = max(tc["daily"].items(), key=lambda x: x[1], default=(0, 0))
        peak_hour_row = self.db.query_one(
            f"SELECT local_hour, COUNT(*) AS cnt FROM messages WHERE {where_sql} GROUP BY local_hour ORDER BY cnt DESC LIMIT 1",
            params,
        ) or {}
        ph_str = str(peak_hour_row.get("local_hour") or "")
        ph_label = f"{ph_str[4:6]}-{ph_str[6:8]} {ph_str[8:10]}时" if len(ph_str) == 10 else "-"
        peak_img_row = self.db.query_one(
            f"SELECT local_date, SUM(image_count) AS cnt FROM messages WHERE {where_sql} GROUP BY local_date ORDER BY cnt DESC LIMIT 1",
            params,
        ) or {}
        pi_str = str(peak_img_row.get("local_date") or "")
        pi_label = f"{pi_str[4:6]}-{pi_str[6:8]}" if len(pi_str) == 8 else "-"

        cov = coverage_rows(self.db, group_id, "metrics", int(time.time()))
        merged = merge_intervals(
            [(max(start_ts, int(r["from_at"])), min(end_ts, int(r["to_at"]))) for r in cov if int(r["to_at"]) > start_ts and int(r["from_at"]) < end_ts]
        )
        cov_rate = round(sum(e - s for s, e in merged) / max(1, end_ts - start_ts) * 100, 1)

        # Rhythm summary (top 5 per column, matching template heading)
        rhythm_raw = self.build_rhythm_data(group_id, start_ts, end_ts)
        rhythm = None
        if any(rhythm_raw.values()):
            rhythm = {}
            for k in ("night", "early", "health"):
                rhythm[k] = [
                    {**it, "name": names.get(it["uid"]) or it["uid"], "avatar": (await self.avatars.get_member_thumb_with_color(group_id, it["uid"]))[0]}
                    for it in rhythm_raw[k][:5]
                ]

        # Wordcloud only if consent gate valid
        words = (
            self.wordcloud.build_wordcloud_data(group_id, start_ts, end_ts, limit=200)
            if self.fulltext_gate.can_wordcloud(group_id)
            else []
        )
        chart_data = {
            "total": total,
            "hours": tc["hours"],
            "workdayHours": tc["workdayHours"],
            "weekendHours": tc["weekendHours"],
            "weekdayHours": tc["weekdayHours"],
            "days60": tc["days60"],
            "calendarMonths": tc["calendarMonths"],
            "wordCloud": {
                "words": [{"text": w["text"], "count": w["count"]} for w in words]
            },
        }
        data = {
            "groupId": str(group_id),
            "groupName": group_name,
            "rangeText": range_label,
            "startDate": start_date,
            "endDate": end_date,
            "total": total,
            "totalText": _fmt_num(total),
            "chars": chars,
            "charsText": _fmt_num(chars),
            "avgChars": round(chars / max(1, total), 1),
            "activeDays": active_days,
            "totalDays": max(1, eff_days),
            "activeRate": _fmt_pct(active_days / max(1, eff_days) * 100),
            "coverageRate": _fmt_pct(cov_rate),
            "trend": trend,
            "types": self._compute_types(agg),
            "lengthDistribution": self._length_distribution(where_sql, params),
            "ranking": ranking,
            "powerTiers": power_tiers,
            "powerSummary": f"共 {n_users} 位活跃成员，前 10% 贡献 {top_share}%",
            "bestPairs": best_pairs,
            "rhythm": rhythm,
            "peakDay": {
                "date": f"{str(peak_day_int)[4:6]}-{str(peak_day_int)[6:8]}" if len(str(peak_day_int)) == 8 else "-",
                "count": peak_day_cnt,
            },
            "highlights": {
                "peakHour": {"time": ph_label, "count": int(peak_hour_row.get("cnt") or 0)},
                "peakImage": {"date": pi_label, "count": int(peak_img_row.get("cnt") or 0)},
                "streak": {"days": _longest_streak(sorted(tc["daily"].keys()))},
            },
            "chartDataJson": _safe_script_json(chart_data),
            "footer": f"astrbot_plugin_kh v{PLUGIN_VERSION} · 基于 yhArcadia/kh-plugin",
        }
        png = await self.renderer.screenshot(
            "stats-group.html", data, viewport_width=1100, viewport_height=900, wait_ms=450
        )
        return png, None

    async def render_member_stats(
        self, group_id: int, group_name: str, user_id: int, days: int | None = 30
    ) -> tuple[bytes | None, str | None]:
        start_ts, end_ts, range_label, start_date, end_date, eff_days = resolve_time_range(days)
        where_sql = "group_id = ? AND user_id = ? AND occurred_at >= ? AND occurred_at < ?"
        params = (group_id, user_id, start_ts, end_ts)
        agg = self.db.query_one(
            f"""
            SELECT COUNT(*) AS total,
                   COALESCE(SUM(text_chars),0) AS chars,
                   COUNT(DISTINCT local_date) AS active_days,
                   SUM(CASE WHEN local_hour % 100 < 6 THEN 1 ELSE 0 END) AS night_n,
                   SUM(CASE WHEN local_hour % 100 BETWEEN 6 AND 8 THEN 1 ELSE 0 END) AS morning_n,
                   SUM(CASE WHEN image_count>0 OR face_count>0 OR emoji_count>0 THEN 1 ELSE 0 END) AS media_n,
                   SUM(at_count + reply_count) AS interact_n,
                   SUM(CASE WHEN primary_type='text' THEN 1 ELSE 0 END) AS t_text,
                   SUM(CASE WHEN primary_type='image' THEN 1 ELSE 0 END) AS t_image,
                   SUM(CASE WHEN primary_type IN ('face','mface') THEN 1 ELSE 0 END) AS t_face,
                   SUM(CASE WHEN primary_type IN ('at','reply') THEN 1 ELSE 0 END) AS t_mention,
                   SUM(CASE WHEN primary_type IN ('json','xml','card') THEN 1 ELSE 0 END) AS t_card,
                   SUM(CASE WHEN primary_type='video' THEN 1 ELSE 0 END) AS t_video,
                   SUM(CASE WHEN primary_type='record' THEN 1 ELSE 0 END) AS t_audio,
                   SUM(CASE WHEN primary_type='file' THEN 1 ELSE 0 END) AS t_file,
                   SUM(CASE WHEN primary_type='forward' THEN 1 ELSE 0 END) AS t_forward,
                   SUM(CASE WHEN primary_type IN ('poke','other') THEN 1 ELSE 0 END) AS t_other,
                   MIN(occurred_at) AS min_ts
            FROM messages WHERE {where_sql}
            """,
            params,
        ) or {}
        total = int(agg.get("total") or 0)
        if total <= 0:
            return None, "该成员在此时间段内暂无发言记录。"
        chars = int(agg.get("chars") or 0)
        active_days = int(agg.get("active_days") or 0)
        if eff_days == 0 and agg.get("min_ts"):
            start_ts = int(agg["min_ts"])
            start_date = datetime.fromtimestamp(start_ts, tz=_SH_TZ).strftime("%Y-%m-%d")
            eff_days = max(1, (end_ts - start_ts) // 86400 + 1)

        not_bot = self.bots.not_bot_sql("user_id", include_ids=[user_id])
        member_rows = self.db.query(
            f"""
            SELECT user_id,
                   COUNT(*) AS n,
                   COALESCE(SUM(text_chars),0) AS chars,
                   SUM(CASE WHEN image_count>0 OR face_count>0 OR emoji_count>0 THEN 1 ELSE 0 END) AS media_n,
                   SUM(CASE WHEN local_hour % 100 < 6 THEN 1 ELSE 0 END) AS night_n,
                   SUM(at_count + reply_count) AS inter_n
            FROM messages
            WHERE group_id=? AND occurred_at>=? AND occurred_at<? AND {not_bot}
            GROUP BY user_id
            """,
            (group_id, start_ts, end_ts),
        )
        grp_total = max(1, sum(int(r["n"] or 0) for r in member_rows))
        rank = sum(1 for r in member_rows if int(r["n"] or 0) > total) + 1

        # Group 24h curve for dashed reference line in stats-member.html
        grp_hr_rows = self.db.query(
            f"""
            SELECT (local_hour % 100) AS hr, COUNT(*) AS n
            FROM messages
            WHERE group_id=? AND occurred_at>=? AND occurred_at<? AND {not_bot}
            GROUP BY hr
            """,
            (group_id, start_ts, end_ts),
        )
        group_hours = [0] * 24
        for r in grp_hr_rows:
            group_hours[int(r["hr"])] = int(r["n"])

        # 5-dim radar percentile rank against all active members in the group
        night_r = int(agg.get("night_n") or 0) / total
        morning_r = int(agg.get("morning_n") or 0) / total
        media_r = int(agg.get("media_n") or 0) / total
        avg_chars = chars / total
        inter_r = int(agg.get("interact_n") or 0) / total
        all_stats = [
            {
                "talk": int(r["n"] or 0),
                "depth": int(r["chars"] or 0) / max(1, int(r["n"] or 0)),
                "face": int(r["media_n"] or 0) / max(1, int(r["n"] or 0)),
                "night": int(r["night_n"] or 0) / max(1, int(r["n"] or 0)),
                "interact": int(r["inter_n"] or 0) / max(1, int(r["n"] or 0)),
            }
            for r in member_rows
            if int(r["n"] or 0) > 0
        ]
        n_members = max(1, len(all_stats))
        grp_avg = {
            "talk": grp_total / n_members,
            "depth": sum(int(r["chars"] or 0) for r in member_rows) / grp_total,
            "face": sum(int(r["media_n"] or 0) for r in member_rows) / grp_total,
            "night": sum(int(r["night_n"] or 0) for r in member_rows) / grp_total,
            "interact": sum(int(r["inter_n"] or 0) for r in member_rows) / grp_total,
        }
        me_vals = {
            "talk": float(total),
            "depth": avg_chars,
            "face": media_r,
            "night": night_r,
            "interact": inter_r,
        }
        radar_me: dict[str, float] = {}
        radar_grp: dict[str, float] = {}
        for k in ("talk", "depth", "face", "night", "interact"):
            dist = [s[k] for s in all_stats]
            radar_me[k] = round(max(0.08, min(0.98, _percentile_rank(me_vals[k], dist))), 4)
            radar_grp[k] = round(max(0.08, min(0.98, _percentile_rank(grp_avg[k], dist))), 4)

        tags: list[dict[str, str]] = []
        if night_r >= 0.25:
            tags.append({"name": "深夜活跃", "class": "tag-purple"})
        if media_r >= 0.3:
            tags.append({"name": "表情包大户", "class": "tag-amber"})
        if radar_me["talk"] >= 0.8:
            tags.append({"name": "话痨潜力股", "class": "tag-blue"})
        if radar_me["depth"] >= 0.8 and avg_chars >= 20:
            tags.append({"name": "长文大师", "class": "tag-green"})
        if radar_me["interact"] >= 0.8:
            tags.append({"name": "互动达人", "class": "tag-purple"})
        if morning_r >= 0.35:
            tags.append({"name": "早起的鸟", "class": "tag-amber"})
        if radar_me["talk"] <= 0.2:
            tags.append({"name": "偶尔冒泡", "class": "tag-blue"})
        if not tags:
            tags.append({"name": "群友", "class": "tag-blue"})

        names = self.db.member_names(group_id)
        nick = names.get(str(user_id)) or str(user_id)
        avatar, _ = await self.avatars.get_member_thumb_with_color(group_id, user_id)

        out_rows = self.db.query(
            f"""
            SELECT target_id, SUM(n) AS cnt FROM message_mentions
            WHERE group_id=? AND user_id=? AND occurred_at>=? AND occurred_at<?
              AND target_id>0 AND kind IN ('at','reply') AND target_id!=user_id
              AND {self.bots.not_bot_sql('target_id')}
            GROUP BY target_id ORDER BY cnt DESC
            """,
            (group_id, user_id, start_ts, end_ts),
        )
        in_rows = self.db.query(
            f"""
            SELECT user_id AS peer, SUM(n) AS cnt FROM message_mentions
            WHERE group_id=? AND target_id=? AND occurred_at>=? AND occurred_at<?
              AND kind IN ('at','reply') AND user_id!=target_id
              AND {self.bots.not_bot_sql('user_id')}
            GROUP BY user_id ORDER BY cnt DESC
            """,
            (group_id, user_id, start_ts, end_ts),
        )
        in_set = {str(r["peer"]) for r in in_rows}
        out_set = {str(r["target_id"]) for r in out_rows}
        top_out = out_rows[:5]
        top_in = in_rows[:5]
        max_out = max((int(r["cnt"]) for r in top_out), default=1)
        max_in = max((int(r["cnt"]) for r in top_in), default=1)

        my_inter = []
        for r in top_out:
            pid = str(r["target_id"])
            pav, _ = await self.avatars.get_member_thumb_with_color(group_id, pid)
            my_inter.append(
                {
                    "name": names.get(pid) or pid,
                    "avatar": pav,
                    "count": int(r["cnt"]),
                    "barWidth": round(int(r["cnt"]) / max_out * 100, 1),
                    "mutual": pid in in_set,
                }
            )
        to_me = []
        for r in top_in:
            pid = str(r["peer"])
            pav, _ = await self.avatars.get_member_thumb_with_color(group_id, pid)
            to_me.append(
                {
                    "name": names.get(pid) or pid,
                    "avatar": pav,
                    "count": int(r["cnt"]),
                    "barWidth": round(int(r["cnt"]) / max_in * 100, 1),
                    "mutual": pid in out_set,
                }
            )

        trend = ""
        if days and days > 0:
            pr = self.db.query_one(
                "SELECT COUNT(*) AS cnt FROM messages WHERE group_id=? AND user_id=? AND occurred_at>=? AND occurred_at<?",
                (group_id, user_id, start_ts - days * 86400, start_ts),
            )
            trend = _pct_trend(total, int((pr or {}).get("cnt") or 0))

        today_dt = datetime.fromtimestamp(min(end_ts - 1, int(time.time())), tz=_SH_TZ).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        cal_y, cal_m = _shift_month(today_dt.year, today_dt.month, -11)
        cal_start_ts = int(datetime(cal_y, cal_m, 1, tzinfo=_SH_TZ).timestamp())
        tc = self._time_charts(
            group_id,
            where_sql,
            params,
            end_ts,
            start_ts=start_ts,
            cal_where_sql="group_id = ? AND user_id = ? AND occurred_at >= ? AND occurred_at < ?",
            cal_params=(group_id, user_id, cal_start_ts, end_ts),
        )
        peak_day_cnt = max(tc["daily"].values(), default=0)
        ph_row = self.db.query_one(
            f"SELECT local_hour, COUNT(*) AS cnt FROM messages WHERE {where_sql} GROUP BY local_hour ORDER BY cnt DESC LIMIT 1",
            params,
        ) or {}
        ph_s = str(ph_row.get("local_hour") or "")
        pi_row = self.db.query_one(
            f"SELECT local_date, SUM(image_count) AS cnt FROM messages WHERE {where_sql} GROUP BY local_date ORDER BY cnt DESC LIMIT 1",
            params,
        ) or {}
        pi_s = str(pi_row.get("local_date") or "")

        words = (
            self.wordcloud.build_wordcloud_data(
                group_id, start_ts, end_ts, user_id=user_id, limit=200
            )
            if self.fulltext_gate.can_wordcloud(group_id)
            else []
        )
        rhythm_raw = self.build_rhythm_data(group_id, start_ts, end_ts)
        rhythm_me = None
        uid_s = str(user_id)
        if any(any(x["uid"] == uid_s for x in rhythm_raw[k]) for k in ("night", "early", "health")):
            rhythm_me = {}
            for k in ("night", "early", "health"):
                found = next((x for x in rhythm_raw[k] if x["uid"] == uid_s), None)
                if found:
                    rhythm_me[k] = {**found, "total": len(rhythm_raw[k])}
                else:
                    rhythm_me[k] = {"rank": "-", "total": len(rhythm_raw[k]), "score": 0, "scoreText": "-", "detail": ""}

        chart_data = {
            "total": total,
            "hours": tc["hours"],
            "groupHours": group_hours,
            "radar": radar_me,
            "radarAvg": radar_grp,
            "workdayHours": tc["workdayHours"],
            "weekendHours": tc["weekendHours"],
            "weekdayHours": tc["weekdayHours"],
            "days60": tc["days60"],
            "calendarMonths": tc["calendarMonths"],
            "wordCloud": {
                "words": [{"text": w["text"], "count": w["count"]} for w in words]
            },
        }
        data = {
            "groupId": str(group_id),
            "groupName": group_name,
            "nickname": nick,
            "avatar": avatar,
            "rangeText": range_label,
            "startDate": start_date,
            "endDate": end_date,
            "total": total,
            "totalText": _fmt_num(total),
            "chars": chars,
            "charsText": _fmt_num(chars),
            "avgChars": round(avg_chars, 1),
            "dailyAvg": round(total / max(1, eff_days), 1),
            "activeDays": active_days,
            "totalDays": max(1, eff_days),
            "activeRate": _fmt_pct(active_days / max(1, eff_days) * 100),
            "rank": rank,
            "shareText": _fmt_pct(total / grp_total * 100),
            "trend": trend,
            "tags": tags[:3],
            "types": self._compute_types(agg),
            "lengthDistribution": self._length_distribution(where_sql, params),
            "myInteractions": my_inter,
            "interactionsToMe": to_me,
            "rhythm": rhythm_me,
            "peakDay": {"count": peak_day_cnt},
            "highlights": {
                "peakHour": {"time": f"{ph_s[4:6]}-{ph_s[6:8]} {ph_s[8:10]}时" if len(ph_s) == 10 else "-", "count": int(ph_row.get("cnt") or 0)},
                "peakImage": {"date": f"{pi_s[4:6]}-{pi_s[6:8]}" if len(pi_s) == 8 else "-", "count": int(pi_row.get("cnt") or 0)},
                "streak": {"days": _longest_streak(sorted(tc["daily"].keys()))},
            },
            "chartDataJson": _safe_script_json(chart_data),
            "footer": f"astrbot_plugin_kh v{PLUGIN_VERSION} · 基于 yhArcadia/kh-plugin",
        }
        png = await self.renderer.screenshot(
            "stats-member.html", data, viewport_width=1100, viewport_height=900, wait_ms=450
        )
        return png, None

    async def render_relation_graph(
        self,
        group_id: int,
        group_name: str,
        *,
        days: int | None = 30,
        limit: int = 15,
        focus_ids: list[int] | None = None,
    ) -> tuple[bytes | None, str | None]:
        start_ts, end_ts, range_label, _, _, _ = resolve_time_range(days)
        focus_set = {str(x) for x in (focus_ids or [])}
        not_bot_a = self.bots.not_bot_sql("user_id", include_ids=focus_ids)
        not_bot_b = self.bots.not_bot_sql("target_id", include_ids=focus_ids)
        rows = self.db.query(
            f"""
            SELECT user_id, target_id, kind, SUM(n) AS n
            FROM message_mentions
            WHERE group_id=? AND occurred_at>=? AND occurred_at<? AND target_id>0
              AND kind IN ('at','reply') AND user_id!=target_id
              AND {not_bot_a} AND {not_bot_b}
            GROUP BY user_id, target_id, kind
            """,
            (group_id, start_ts, end_ts),
        )
        if not rows:
            return None, "该时间段内暂无足够的 @/回复 互动数据生成关系图。"

        pair_total: dict[tuple[str, str], int] = {}
        pair_kind_edge: dict[tuple[str, str, str], int] = {}
        node_in: dict[str, int] = {}
        node_out: dict[str, int] = {}
        for r in rows:
            a, b, k, n = str(r["user_id"]), str(r["target_id"]), str(r["kind"]), int(r["n"])
            pair_total[(a, b)] = pair_total.get((a, b), 0) + n
            pair_kind_edge[(a, b, k)] = pair_kind_edge.get((a, b, k), 0) + n
            node_out[a] = node_out.get(a, 0) + n
            node_in[b] = node_in.get(b, 0) + n

        all_ids = set(node_in.keys()) | set(node_out.keys())
        if focus_set:
            neighbors: dict[str, int] = {}
            for (a, b), n in pair_total.items():
                if a in focus_set and b not in focus_set:
                    neighbors[b] = neighbors.get(b, 0) + n
                elif b in focus_set and a not in focus_set:
                    neighbors[a] = neighbors.get(a, 0) + n
            picked_neighbors = sorted(neighbors.keys(), key=lambda x: -neighbors[x])[: max(1, min(45, limit))]
            selected = list(focus_set) + picked_neighbors
        else:
            clamped = max(3, min(50, limit))
            selected = sorted(
                all_ids, key=lambda x: -(node_in.get(x, 0) + node_out.get(x, 0))
            )[:clamped]

        sel_set = set(selected)
        names = self.db.member_names(group_id)
        nodes = []
        color_map: dict[str, str] = {}
        avatar_map: dict[str, str] = {}
        for idx, uid in enumerate(selected):
            av, color = await self.avatars.get_member_thumb_with_color(group_id, uid)
            color_map[uid] = color
            avatar_map[uid] = av
            inn = node_in.get(uid, 0)
            out = node_out.get(uid, 0)
            nodes.append(
                {
                    "index": idx,
                    "id": uid,
                    "name": names.get(uid) or uid,
                    "avatar": av,
                    "accentColor": color,
                    "color": color,
                    "in": inn,
                    "out": out,
                    "total": inn + out,
                    "focus": uid in focus_set,
                }
            )

        lines = []
        total_edges = 0
        for (a, b), n in pair_total.items():
            if a in sel_set and b in sel_set:
                lines.append({"from": a, "to": b, "n": n})
                total_edges += n
        # Count @ / reply strictly over the same subgraph edges summed in total_edges
        pair_kind: dict[str, int] = {"at": 0, "reply": 0}
        for (a, b, k), n in pair_kind_edge.items():
            if a in sel_set and b in sel_set:
                pair_kind[k] = pair_kind.get(k, 0) + n

        # Mutual pairs
        mutual = []
        seen_m: set[tuple[str, str]] = set()
        for (a, b), ab in pair_total.items():
            if a not in sel_set or b not in sel_set:
                continue
            key = (min(a, b), max(a, b))
            if key in seen_m:
                continue
            ba = pair_total.get((b, a), 0)
            if ab > 0 and ba > 0:
                seen_m.add(key)
                mutual.append(
                    {
                        "a": a,
                        "b": b,
                        "aName": names.get(a) or a,
                        "bName": names.get(b) or b,
                        "aAvatar": avatar_map.get(a, ""),
                        "bAvatar": avatar_map.get(b, ""),
                        "aColor": color_map.get(a, "#64748b"),
                        "bColor": color_map.get(b, "#64748b"),
                        "nA": ab,
                        "nB": ba,
                        "n": ab + ba,
                    }
                )
        mutual.sort(key=lambda x: -x["n"])

        target_label = (
            "、".join(names.get(u) or u for u in focus_set)
            if focus_set
            else group_name
        )
        data = {
            "target": target_label,
            "stats": f"{group_name} · {range_label}",
            "people": len(nodes),
            "total": total_edges,
            "kinds": pair_kind,
            "nodes": nodes,
            "lines": lines,
            "mutual": mutual[:8],
            "footer": f"astrbot_plugin_kh v{PLUGIN_VERSION} · 基于 yhArcadia/kh-plugin",
        }
        png = await self.renderer.screenshot(
            "stats-relation.html", data, viewport_width=1100, viewport_height=900, wait_ms=350
        )
        return png, None
