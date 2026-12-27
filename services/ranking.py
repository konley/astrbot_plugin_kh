"""Group member rankings (all 12 modes, @promotion, left-member styling, 10s CD)."""

from __future__ import annotations

import time
from typing import Any

from ..core.avatars import DEFAULT_AVATAR_BASE64, AvatarStore, qq_avatar_url
from ..core.config import GHOST_HEADTIME_MS, PLUGIN_VERSION, KhConfig
from ..core.db import KhDatabase
from ..core.onebot import get_group_member_list
from ..core.policy import get_linked_group_union
from ..core.renderer import KhRenderer

RANK_CD_SEC = 10.0

RANK_SUBTITLES = {
    "换头大王": "按换头像次数排行",
    "马甲大王": "按身份变更次数排行",
    "头像钉子户": "按当前头像使用时长排行",
    "潜水大王": "按最久未发言时长排行",
    "近期发言": "按最近发言时间排行",
    "加群大王": "按互通组内已加入群数排行",
    "最亲群友": "按互通组内共同群数量排行",
    "老资历": "按入群时长排行",
    "小资历": "按入群时长排行",
    "最老号码": "按 QQ 号码升序排行",
    "最新号码": "按 QQ 号码降序排行",
}


def format_duration_cn(seconds: int | float) -> str:
    sec = max(0, int(seconds))
    days, rem = divmod(sec, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, _ = divmod(rem, 60)
    if days > 365:
        years = days // 365
        d = days % 365
        return f"{years}年{d}天" if d else f"{years}年"
    if days > 0:
        return f"{days}天{hours}小时" if hours else f"{days}天"
    if hours > 0:
        return f"{hours}小时{minutes}分" if minutes else f"{hours}小时"
    return f"{minutes}分钟" if minutes > 0 else "刚刚"


class RankingService:
    def __init__(
        self, cfg: KhConfig, db: KhDatabase, avatars: AvatarStore, renderer: KhRenderer
    ) -> None:
        self.cfg = cfg
        self.db = db
        self.avatars = avatars
        self.renderer = renderer
        self._cd: dict[str, float] = {}

    def check_cooldown(self, group_id: str | int, is_admin: bool = False) -> float:
        if is_admin:
            return 0.0
        gid = str(group_id)
        now = time.monotonic()
        last = self._cd.get(gid, 0.0)
        rem = RANK_CD_MS_VAL(last, now)
        if rem > 0:
            return rem
        if len(self._cd) > 5000:
            cutoff = now - 60.0
            self._cd = {k: v for k, v in self._cd.items() if v > cutoff}
        self._cd[gid] = now
        return 0.0

    async def render_rank(
        self,
        *,
        bot: Any,
        group_id: str | int,
        group_name: str,
        rank_type: str,
        sender_id: str | int,
        promote_uids: list[str] | None = None,
    ) -> tuple[bytes | None, str | None]:
        """Build and screenshot ranking card. Returns (png_bytes, error_message)."""
        gid = str(group_id)
        now_sec = int(time.time())
        now_ms = now_sec * 1000
        live_members = await get_group_member_list(bot, gid, no_cache=False)
        live_map: dict[str, dict[str, Any]] = {
            str(m.get("user_id")): m for m in live_members if m.get("user_id")
        }
        histories = self.db.list_group_member_histories(gid)
        if not histories and not live_map:
            return None, "当前群还没有任何记录，请先由管理员发送 /更新群员信息。"

        show_left = self.cfg.rank_show_left_members
        include_left_types = {
            "avatar",
            "vest",
            "loyal",
            "veteran",
            "newbie",
            "qq_asc",
            "qq_desc",
        }
        linked_union = get_linked_group_union(gid, self.cfg)
        if rank_type in ("join", "intimate") and len(linked_union) < 2:
            return None, "当前群未配置互通组，请先在插件配置 linked_groups 中添加。"

        # Preload presence sets for linked groups
        presence_map: dict[str, set[str]] = {}
        if rank_type in ("join", "intimate"):
            for lgid in linked_union:
                rows = self.db.query(
                    "SELECT DISTINCT user_id FROM identity_records WHERE group_id = ?",
                    (lgid,),
                )
                for r in rows:
                    presence_map.setdefault(str(r["user_id"]), set()).add(lgid)
        sender_groups = presence_map.get(str(sender_id), set())

        items: list[dict[str, Any]] = []
        all_uids = set(histories.keys()) | set(live_map.keys())
        for uid in all_uids:
            is_left = bool(live_map) and (uid not in live_map)
            if is_left and (rank_type not in include_left_types or not show_left):
                continue
            hist = histories.get(uid, [])
            live = live_map.get(uid, {})
            latest = hist[-1] if hist else live
            display_name = (
                str(live.get("card") or "")
                or str(live.get("nickname") or "")
                or str(latest.get("card") or "")
                or str(latest.get("nickname") or "")
                or uid
            )
            avatar_hash = hist[-1].get("avatar_hash") if hist else None
            score: float | None = None
            display_score = ""
            silence_ratio: float | None = None
            show_silence = False

            if rank_type == "vest":
                if not hist:
                    continue
                score = len(hist)
                display_score = f"{int(score)} 次"
            elif rank_type == "avatar":
                if not hist:
                    continue
                uniq = {
                    r["headtime"]
                    for r in hist
                    if r.get("headtime") and r["headtime"] != GHOST_HEADTIME_MS
                }
                if not uniq:
                    uniq = {r["avatar_hash"] for r in hist if r.get("avatar_hash")}
                score = len(uniq)
                display_score = f"{int(score)} 次"
            elif rank_type == "loyal":
                if not hist:
                    continue
                ht = None
                for r in reversed(hist):
                    if r.get("headtime") and r["headtime"] != GHOST_HEADTIME_MS:
                        ht = int(r["headtime"])
                        break
                if ht is None:
                    continue
                score = max(0, (now_ms - ht) // 1000)
                display_score = format_duration_cn(score)
            elif rank_type in ("veteran", "newbie"):
                jt = int(live.get("join_time") or latest.get("join_time") or 0)
                if jt <= 0:
                    continue
                dur = max(0, now_sec - jt)
                score = dur
                display_score = format_duration_cn(dur)
                lst = int(
                    live.get("last_sent_time") or latest.get("last_sent_time") or 0
                )
                if lst > 0 and dur > 0:
                    silence_dur = max(0, now_sec - lst)
                    silence_ratio = max(0.0, min(1.0, silence_dur / dur))
                    show_silence = True
            elif rank_type in ("diver", "active"):
                lst = int(
                    live.get("last_sent_time") or latest.get("last_sent_time") or 0
                )
                if lst <= 0:
                    continue
                dur = max(0, now_sec - lst)
                score = dur
                display_score = format_duration_cn(dur)
            elif rank_type == "join":
                cnt = len(presence_map.get(uid, set()))
                if cnt <= 1:
                    continue
                score = cnt
                display_score = f"{cnt} 个群"
            elif rank_type == "intimate":
                if uid == str(sender_id):
                    continue
                common = len(presence_map.get(uid, set()) & sender_groups)
                if common <= 1:
                    continue
                score = common
                display_score = f"{common} 个共同群"
            elif rank_type in ("qq_asc", "qq_desc"):
                if not uid.isdigit():
                    continue
                score = int(uid)
                display_score = uid

            if score is None:
                continue
            items.append(
                {
                    "uid": uid,
                    "displayName": display_name,
                    "score": float(score),
                    "displayScore": display_score,
                    "isLeft": is_left,
                    "avatar_hash": avatar_hash,
                    "silenceRatio": silence_ratio,
                    "showSilenceMarker": show_silence,
                }
            )

        if not items:
            return None, "暂无足够数据生成该排行榜。"

        # Sorting per rank type
        reverse = rank_type not in ("newbie", "active", "qq_asc")
        items.sort(key=lambda x: x["score"], reverse=reverse)

        # Assign original ranks
        for idx, it in enumerate(items, start=1):
            it["originalRank"] = idx

        # Promote specified @users (or sender if none specified)
        targets = [str(u) for u in (promote_uids or [str(sender_id)])]
        limit = self.cfg.rank_limit
        top_n = list(items[:limit])
        top_uids = {it["uid"] for it in top_n}
        promoted_rows: list[dict[str, Any]] = []
        for tuid in targets:
            match = next((it for it in items if it["uid"] == tuid), None)
            if match is None:
                continue
            row_copy = dict(match)
            row_copy["promoted"] = True
            promoted_rows.append(row_copy)
            if tuid not in top_uids:
                top_uids.add(tuid)
        # Keep top list intact and prepend promoted entries
        promoted_set = {r["uid"] for r in promoted_rows}
        final_list = promoted_rows + [
            dict(it, promoted=False) for it in top_n if it["uid"] not in promoted_set
        ]

        # Compute bar widths (invert nicely for newbie/active/qq_asc)
        scores = [it["score"] for it in final_list]
        max_s = max(scores) if scores else 1.0
        min_s = min(scores) if scores else 0.0
        for it in final_list:
            if rank_type == "qq_asc":
                span = max(1.0, max_s - min_s)
                bw = 25.0 + 75.0 * (1.0 - (it["score"] - min_s) / span)
            elif rank_type == "qq_desc":
                span = max(1.0, max_s - min_s)
                bw = 25.0 + 75.0 * ((it["score"] - min_s) / span)
            elif rank_type in ("newbie", "active"):
                bw = 100.0 if max_s <= 0 else max(8.0, 100.0 * (1.0 - it["score"] / max_s))
            else:
                bw = (it["score"] / max_s * 100.0) if max_s > 0 else 0.0
            it["barWidth"] = round(max(4.0, min(100.0, bw)), 2)
            if it["showSilenceMarker"] and it["silenceRatio"] is not None:
                it["silenceMarkerLeft"] = round(
                    max(1.5, min(it["barWidth"] - 1.5, it["barWidth"] * it["silenceRatio"])),
                    2,
                )
            else:
                it["silenceMarkerLeft"] = None
            av_hash = it.pop("avatar_hash", None)
            if av_hash and self.avatars.path_for_hash(av_hash):
                it["avatar"] = self.avatars.read_data_url(
                    av_hash, fallback=DEFAULT_AVATAR_BASE64, thumb=True
                )
            else:
                it["avatar"] = qq_avatar_url(it["uid"], size=100)

        title_map = {
            "avatar": "换头大王",
            "vest": "马甲大王",
            "loyal": "头像钉子户",
            "diver": "潜水大王",
            "active": "近期发言",
            "join": "加群大王",
            "intimate": "最亲群友",
            "veteran": "老资历",
            "newbie": "小资历",
            "qq_asc": "最老号码",
            "qq_desc": "最新号码",
        }
        rank_title = title_map.get(rank_type, rank_type)
        data = {
            "groupName": group_name or gid,
            "title": rank_title,
            "subtitleExtra": RANK_SUBTITLES.get(rank_title, ""),
            "limit": limit,
            "rankType": rank_type,
            "list": final_list,
            "hasSilenceMarker": any(it["showSilenceMarker"] for it in final_list),
            "bodyScale": self.renderer.body_scale(
                self.cfg.dynamic_scale(len(final_list), "rank")
            ),
            "footer": f"astrbot_plugin_kh v{PLUGIN_VERSION} · 基于 yhArcadia/kh-plugin",
        }
        png = await self.renderer.screenshot("rank.html", data)
        return png, None


def RANK_CD_MS_VAL(last: float, now: float) -> float:
    rem = RANK_CD_SEC - (now - last)
    return rem if rem > 0 else 0.0
