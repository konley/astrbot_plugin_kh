"""Identity history card renderer (chat.html) with integrated SQLite activity timeline."""

from __future__ import annotations

import html as html_lib
import math
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from ..core.avatars import DEFAULT_AVATAR_BASE64, AvatarStore
from ..core.config import PLUGIN_VERSION, TZ_OFFSET_SEC, KhConfig
from ..core.db import KhDatabase
from ..core.renderer import KhRenderer

TIMELINE_WIDTH_PX = 617
_SH_TZ = timezone(timedelta(seconds=TZ_OFFSET_SEC))


def _fmt_sh(ts_sec: int, fmt: str) -> str:
    return datetime.fromtimestamp(ts_sec, tz=_SH_TZ).strftime(fmt)


def _parse_record_ms(record: dict[str, Any]) -> int:
    ts = record.get("record_ts")
    if ts:
        return int(ts) * 1000
    rt = str(record.get("recordTime") or record.get("record_time") or "")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            dt = datetime.strptime(rt, fmt).replace(tzinfo=_SH_TZ)
            return int(dt.timestamp() * 1000)
        except ValueError:
            continue
    return int(time.time() * 1000)


def load_activity_bins(
    db: KhDatabase,
    group_id: str | int,
    user_id: str | int,
    from_ms: int,
    to_ms: int,
    bins: int = TIMELINE_WIDTH_PX,
) -> list[int] | None:
    try:
        gid = int(group_id)
        uid = int(user_id)
    except (TypeError, ValueError):
        return None
    start = int(from_ms // 1000)
    end = int(to_ms // 1000)
    duration = end - start
    if duration <= 0 or bins <= 0:
        return None
    try:
        rows = db.query(
            """
            SELECT CAST((occurred_at - ?) * ? / ? AS INTEGER) AS bin, COUNT(*) AS count
            FROM messages
            WHERE group_id = ? AND user_id = ? AND occurred_at >= ? AND occurred_at < ?
            GROUP BY bin
            """,
            (start, bins, duration, gid, uid, start, end),
        )
        counts = [0] * bins
        for r in rows:
            idx = max(0, min(bins - 1, int(r["bin"] or 0)))
            counts[idx] += int(r["count"] or 0)
        return counts
    except Exception:
        return None


def activity_gradient(
    bins: list[int] | None, left_px: int, width_px: int
) -> str:
    if not bins or width_px <= 0:
        return ""
    max_val = max(bins)
    if max_val <= 0:
        return ""
    stops: list[str] = []
    prev: str | None = None
    for x in range(width_px):
        idx = max(0, min(len(bins) - 1, left_px + x))
        cnt = bins[idx]
        alpha = min(1.0, 0.12 + 0.78 * math.sqrt(cnt / max_val)) if cnt > 0 else 0.0
        color = f"rgba(59,130,246,{alpha:.3f})"
        if x == 0:
            stops.append(f"{color} 0%")
        elif color != prev:
            at = f"{(x / width_px * 100):.2f}%"
            stops.append(f"{prev} {at}")
            stops.append(f"{color} {at}")
        prev = color
    if not stops or prev is None:
        return ""
    stops.append(f"{prev} 100%")
    return "linear-gradient(to right, " + ", ".join(stops) + ")"


class HistoryRenderer:
    def __init__(
        self, cfg: KhConfig, db: KhDatabase, avatars: AvatarStore, renderer: KhRenderer
    ) -> None:
        self.cfg = cfg
        self.db = db
        self.avatars = avatars
        self.renderer = renderer

    def build_data(
        self,
        *,
        group_id: str | int,
        group_name: str,
        member: dict[str, Any],
        full_history: list[dict[str, Any]],
        render_limit: int = 0,
        show_timeline: bool = True,
        common_group_count: int = 1,
        render_scale: int | None = None,
        history_indices: list[int] | None = None,
        include_system_messages: bool = True,
    ) -> dict[str, Any] | None:
        if not full_history:
            return None
        gid = str(group_id)
        target_uid = str(member.get("user_id") or "")
        custom_selection = history_indices is not None
        if custom_selection:
            seen: set[int] = set()
            picked: list[int] = []
            for raw in history_indices or []:
                idx = int(raw)
                if 0 <= idx < len(full_history) and idx not in seen:
                    seen.add(idx)
                    picked.append(idx)
            picked.sort()
            entries = [(idx, full_history[idx]) for idx in picked]
        else:
            if render_limit > 0:
                sliced = full_history[-render_limit:]
                offset = len(full_history) - len(sliced)
            else:
                sliced = full_history
                offset = 0
            entries = [(offset + i, rec) for i, rec in enumerate(sliced)]
        if not entries:
            return None

        processed: list[dict[str, Any]] = []
        if include_system_messages:
            jt = int(member.get("join_time") or 0)
            if jt > 0:
                processed.append(
                    {
                        "content": f"该用户于 {_fmt_sh(jt, '%Y年%m月%d日%H点%M分')} 加入本群",
                        "isSystemMessage": True,
                    }
                )
            else:
                processed.append(
                    {"content": "该用户在本群的身份记录", "isSystemMessage": True}
                )
            lst = int(member.get("last_sent_time") or 0)
            if lst > 0:
                processed.append(
                    {
                        "content": f"最后发言于 {_fmt_sh(lst, '%Y年%m月%d日%H点%M分')}",
                        "isSystemMessage": True,
                    }
                )
            if common_group_count > 1:
                processed.append(
                    {
                        "content": f"你们有 {common_group_count} 个已知的共同群",
                        "isSystemMessage": True,
                    }
                )

        origin_rec = full_history[0] if custom_selection else entries[0][1]
        first_ms = _parse_record_ms(origin_rec)
        now_ms = int(time.time() * 1000)
        total_dur = max(1, now_ms - first_ms)
        bins = (
            load_activity_bins(self.db, gid, target_uid, first_ms, now_ms)
            if show_timeline
            else None
        )
        should_reverse = len(entries) > self.cfg.reverse_history_threshold
        display_stack: list[dict[str, Any]] = []

        for pos, (rec_idx, rec) in enumerate(entries):
            if custom_selection:
                prev_idx = entries[pos - 1][0] if pos > 0 else -1
                gap_before = rec_idx - prev_idx - 1
                if gap_before > 0:
                    label = (
                        f"中间 {gap_before} 条记录未展示"
                        if pos > 0
                        else f"{'后面' if should_reverse else '前面'} {gap_before} 条记录未展示"
                    )
                    display_stack.append({"content": label, "isSystemMessage": True})

            avatar_url = self.avatars.read_data_url(
                rec.get("avatar_hash"), fallback=DEFAULT_AVATAR_BASE64
            )
            display_name = (
                str(rec.get("card") or "")
                or str(rec.get("nickname") or "")
                or target_uid
            )
            role = str(rec.get("role") or "member")
            title = str(rec.get("title") or "")
            safe_title = html_lib.escape(title)
            level = rec.get("level")
            level_text = f"LV{level}" if level is not None else "LV?"

            main_text = title or ("群主" if role == "owner" else "管理员" if role == "admin" else "")
            if role == "owner":
                badge_color = "rgb(246, 199, 81)"
            elif role == "admin":
                badge_color = "rgb(119, 211, 200)"
            elif title:
                badge_color = "rgb(201, 153, 251)"
            else:
                badge_color = "rgb(181, 181, 181)"
            badge_text = f"{level_text} {main_text}" if main_text else level_text

            cur_ms = _parse_record_ms(rec)
            next_ms = (
                _parse_record_ms(full_history[rec_idx + 1])
                if rec_idx + 1 < len(full_history)
                else now_ms
            )
            left_px = int(round((cur_ms - first_ms) / total_dur * TIMELINE_WIDTH_PX))
            width_px = int(round((next_ms - cur_ms) / total_dur * TIMELINE_WIDTH_PX))
            left_px = max(0, min(TIMELINE_WIDTH_PX, left_px))
            width_px = max(2, min(TIMELINE_WIDTH_PX - left_px, width_px))

            timeline_html = (
                '<div class="timeline-spacer"><div class="timeline-wrapper">'
                '<div class="timeline-base"></div>'
            )
            if show_timeline:
                grad = activity_gradient(bins, left_px, width_px)
                style_extra = f";background-image:{grad}" if grad else ""
                timeline_html += (
                    f'<div class="timeline-slider" style="left: {left_px}px; '
                    f'width: {width_px}px{style_extra};"></div>'
                )
            timeline_html += "</div></div>"

            safe_nick = html_lib.escape(str(rec.get("nickname") or " "))
            safe_card = html_lib.escape(str(rec.get("card") or " "))
            time_disp = _fmt_sh(cur_ms // 1000, "%Y-%m-%d %H:%M")
            content = (
                f"<b>头衔：</b>{safe_title or '无'}<br>"
                f"<b>昵称：</b>{safe_nick}<br>"
                f"<b>群名片：</b>{safe_card}"
                f"{timeline_html}"
                f'<span class="content-time">{time_disp}</span>'
                f'<span class="record-index">#{rec_idx + 1}</span>'
            )
            display_stack.append(
                {
                    "avatar": avatar_url,
                    "nickname": display_name,
                    "title": title,
                    "badgeText": badge_text,
                    "badgeColor": badge_color,
                    "badgeTextColor": "#ffffff",
                    "content": content,
                    "isSystemMessage": False,
                }
            )

        if custom_selection and entries:
            trailing = len(full_history) - 1 - entries[-1][0]
            if trailing > 0:
                display_stack.append(
                    {
                        "content": f"{'前面' if should_reverse else '后面'} {trailing} 条记录未展示",
                        "isSystemMessage": True,
                    }
                )

        if should_reverse:
            display_stack.reverse()
        processed.extend(display_stack)

        if include_system_messages:
            remarks = self.db.get_remarks(gid, target_uid)
            for idx, r in enumerate(remarks):
                label = f"备注 {idx + 1}" if len(remarks) > 1 else "备注"
                processed.append(
                    {
                        "content": f"{label}：{html_lib.escape(str(r['content']))}",
                        "isSystemMessage": True,
                    }
                )

        scale_val = (
            render_scale
            if render_scale is not None
            else self.cfg.dynamic_scale(len(entries), "history")
        )
        return {
            "history": processed,
            "groupName": group_name or gid,
            "bodyScale": self.renderer.body_scale(scale_val),
            "footer": f"astrbot_plugin_kh v{PLUGIN_VERSION} · 基于 yhArcadia/kh-plugin",
        }

    async def render(self, **kwargs: Any) -> bytes | None:
        data = self.build_data(**kwargs)
        if not data:
            return None
        return await self.renderer.screenshot("chat.html", data)
