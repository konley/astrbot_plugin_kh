"""Guess-the-group-member game (/猜群友) using Pillow crop/mosaic/reveal + 5-round hints."""

from __future__ import annotations

import base64
import colorsys
import io
import math
import random
import re
import time
from collections import deque
from typing import Any

from astrbot.api import logger
from PIL import Image, ImageDraw, ImageFilter, ImageOps

from ..core.avatars import AvatarStore
from ..core.config import PLUGIN_NAME, KhConfig
from ..core.db import KhDatabase
from ..core.onebot import (
    extract_at_uids,
    extract_raw_plain_text,
    extract_reply_id,
    get_group_honor_info,
    get_group_member_list,
    send_group_msg,
    set_msg_emoji_like,
)
from ..core.policy import is_user_blacklisted

from .stats_bots import BotRegistry, not_bot_sql

GAME_TTL_SEC = 3 * 3600
MAX_HINTS = 5
CORRECT_EMOJI = 124  # OK/check
WRONG_EMOJI = 174  # 摊手

_REVEAL_RE = re.compile(r"^/?\s*(?:揭晓|答案|放弃)$")
_HINT_RE = re.compile(r"^/?\s*提示$")
_COLOR_NAMES = [
    (15, "红色"),
    (40, "橙色"),
    (65, "黄色"),
    (155, "绿色"),
    (195, "青色"),
    (255, "蓝色"),
    (305, "紫色"),
    (345, "粉色"),
    (361, "红色"),
]


def _pick_crop_bounds(width: int, height: int, ratio: float = 0.28) -> tuple[int, int, int, int]:
    side = max(48, int(min(width, height) * ratio))
    side = min(side, width, height)
    x0 = random.randint(0, max(0, width - side))
    y0 = random.randint(0, max(0, height - side))
    return (x0, y0, x0 + side, y0 + side)


def render_crop_webp(raw: bytes, bounds: tuple[int, int, int, int]) -> bytes:
    with Image.open(io.BytesIO(raw)) as im:
        im = ImageOps.exif_transpose(im).convert("RGB")
        crop = im.crop(bounds).resize((360, 360), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        crop.save(buf, format="WEBP", quality=92)
        return buf.getvalue()


def render_mosaic_webp(raw: bytes) -> bytes:
    with Image.open(io.BytesIO(raw)) as im:
        im = ImageOps.exif_transpose(im).convert("RGB")
        small = im.resize((10, 10), Image.Resampling.BILINEAR)
        mosaic = small.resize((360, 360), Image.Resampling.NEAREST).filter(
            ImageFilter.GaussianBlur(radius=1.5)
        )
        buf = io.BytesIO()
        mosaic.save(buf, format="WEBP", quality=90)
        return buf.getvalue()


def render_reveal_webp(raw: bytes, shown_bounds: list[tuple[int, int, int, int]]) -> bytes:
    with Image.open(io.BytesIO(raw)) as im:
        im = ImageOps.exif_transpose(im).convert("RGB")
        w, h = im.size
        dark = im.point(lambda p: int(p * 0.41))
        for b in shown_bounds:
            x0, y0, x1, y1 = b
            dark.paste(im.crop(b), (x0, y0))
        draw = ImageDraw.Draw(dark)
        for b in shown_bounds:
            draw.rectangle(b, outline=(255, 45, 45), width=max(2, min(w, h) // 160))
        if w > 640:
            nh = max(1, int(h * 640 / w))
            dark = dark.resize((640, nh), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        dark.save(buf, format="WEBP", quality=92)
        return buf.getvalue()


def describe_avatar_color(raw: bytes) -> str:
    try:
        with Image.open(io.BytesIO(raw)) as im:
            im = ImageOps.exif_transpose(im).convert("RGB").resize((48, 48))
            pixels = list(im.get_flattened_data() if hasattr(im, "get_flattened_data") else im.getdata())
        hue_counts: dict[str, int] = {}
        dark_cnt = 0
        light_cnt = 0
        for r, g, b in pixels:
            h, l, s = colorsys.rgb_to_hls(r / 255.0, g / 255.0, b / 255.0)
            if l < 0.2:
                dark_cnt += 1
            elif l > 0.85:
                light_cnt += 1
            if s < 0.16 or l < 0.12 or l > 0.9:
                continue
            deg = h * 360.0
            for limit, cname in _COLOR_NAMES:
                if deg < limit:
                    hue_counts[cname] = hue_counts.get(cname, 0) + 1
                    break
        total = max(1, len(pixels))
        if hue_counts:
            top = max(hue_counts.items(), key=lambda x: x[1])[0]
            if dark_cnt / total > 0.45:
                return f"偏深色系（含{top}调）"
            if light_cnt / total > 0.45:
                return f"偏浅色系（含{top}调）"
            return f"主色调偏{top}"
        if dark_cnt / total > 0.5:
            return "偏黑白/深色系"
        if light_cnt / total > 0.5:
            return "偏浅白/素色系"
        return "偏灰调/低饱和"
    except Exception:
        return "色彩风格中性"


def build_name_clues(name: str) -> tuple[str, str]:
    trimmed = (name or "").strip()
    chars = list(trimmed)
    n = len(chars)
    if not n:
        return "", ""
    tags: list[str] = []
    if re.search(r"[A-Za-z]", trimmed):
        tags.append("英文")
    if re.search(r"\d", trimmed):
        tags.append("数字")
    if any(not re.match(r"[\u4e00-\u9fffA-Za-z0-9\s]", c) for c in chars):
        tags.append("符号")
    light = f"{n}字" + (f"({'/'.join(tags)})" if tags else "")
    meaningful = [i for i, c in enumerate(chars) if re.match(r"[\u4e00-\u9fffA-Za-z0-9]", c)]
    strong = ""
    if n == 2:
        idx = random.choice(meaningful or [0, 1])
        masked = "".join(c if i == idx else "？" for i, c in enumerate(chars))
        strong = f"「{masked}」"
    elif n >= 3:
        idx = random.choice(meaningful or list(range(n)))
        masked = "".join(c if i == idx else "？" for i, c in enumerate(chars))
        strong = random.choice(
            [
                f"含「{chars[idx]}」",
                f"「{masked}」",
                f"结尾「{chars[-1]}」",
            ]
        )
    return light, strong


_HONOR_SOURCES: tuple[tuple[str, str, float], ...] = (
    ("talkative_list", "历史龙王", 4.0),
    ("performer_list", "群聊之火", 4.0),
    ("legend_list", "群聊炽焰", 3.0),
    ("emotion_list", "快乐之源", 3.0),
    ("strong_newbie_list", "小春笋", 2.0),
)


class GuessMemberService:
    def __init__(
        self,
        cfg: KhConfig,
        db: KhDatabase,
        avatars: AvatarStore,
        bots: BotRegistry | None = None,
    ) -> None:
        self.cfg = cfg
        self.db = db
        self.avatars = avatars
        self.bots = bots
        self._active: dict[tuple[str, str], dict[str, Any]] = {}  # (gid, msg_id) -> game
        self._recent: dict[str, deque[str]] = {}

    def _is_excluded(self, uid: str, self_id: str) -> bool:
        if not uid or (self_id and uid == self_id):
            return True
        if is_user_blacklisted(uid, self.cfg):
            return True
        if self.bots is not None and self.bots.is_bot(uid):
            return True
        return False

    def _prune_expired(self) -> None:
        now = time.time()
        expired = [k for k, g in self._active.items() if now - g["created_at"] > GAME_TTL_SEC]
        for k in expired:
            self._active.pop(k, None)

    async def _pick_candidates(
        self, bot: Any, gid: str, self_id: str = ""
    ) -> tuple[list[dict[str, Any]], str]:
        """3-tier active-member funnel: SQLite Top N -> group honors -> recent active + high level."""
        window_days = self.cfg.guess_window_days
        pool_size = self.cfg.guess_pool_size
        now_sec = int(time.time())
        since = now_sec - window_days * 86400

        live = await get_group_member_list(bot, gid, no_cache=False)
        live_map = {str(m["user_id"]): m for m in live if m.get("user_id")}

        candidates: list[dict[str, Any]] = []
        seen: set[str] = set()
        tier_counts = {"stats": 0, "honor": 0, "active": 0}

        def _add(uid: str, member: dict[str, Any], weight: float, source: str, tag: str = "") -> None:
            if len(candidates) >= pool_size or uid in seen:
                return
            if self._is_excluded(uid, self_id):
                return
            if live_map and uid not in live_map:
                return
            seen.add(uid)
            candidates.append(
                {
                    "user_id": uid,
                    "member": member,
                    "weight": max(0.5, float(weight)),
                    "source": source,
                    "tag": tag,
                }
            )
            tier_counts[source] += 1

        # Tier 1: Local SQLite weekly/window message ranking (most accurate)
        if gid.isdigit():
            bot_sql = self.bots.not_bot_sql("user_id") if self.bots else not_bot_sql("user_id")
            rows = self.db.query(
                f"""
                SELECT user_id, COUNT(*) AS cnt, COUNT(DISTINCT local_date) AS days
                FROM messages
                WHERE group_id = ? AND occurred_at >= ? AND {bot_sql}
                GROUP BY user_id
                ORDER BY cnt DESC, days DESC
                LIMIT ?
                """,
                (int(gid), since, pool_size * 2),
            )
            for r in rows:
                uid = str(r["user_id"])
                cnt = int(r["cnt"] or 0)
                days = int(r["days"] or 1)
                weight = math.log1p(cnt) * (0.5 + 0.5 * min(1.0, days / max(1, window_days)))
                _add(
                    uid,
                    live_map.get(uid) or {"user_id": uid},
                    weight,
                    "stats",
                )

        # Tier 2: OneBot v11 group honor API (cold-start regulars for big groups)
        if len(candidates) < pool_size and self.cfg.guess_use_honor and gid.isdigit():
            honor = await get_group_honor_info(bot, gid, honor_type="all")
            if isinstance(honor, dict):
                present_keys = [
                    k for k in ("current_talkative", "talkative_list", "performer_list", "legend_list", "emotion_list", "strong_newbie_list")
                    if honor.get(k)
                ]
                logger.info(
                    f"[{PLUGIN_NAME}] guess honor gid={gid} keys={present_keys}"
                )
                cur = honor.get("current_talkative")
                if isinstance(cur, dict) and cur.get("user_id"):
                    uid = str(cur["user_id"])
                    _add(uid, live_map.get(uid) or cur, 6.0, "honor", tag="龙王")
                for key, label, weight in _HONOR_SOURCES:
                    lst = honor.get(key)
                    if not isinstance(lst, list):
                        continue
                    for entry in lst:
                        if not isinstance(entry, dict) or not entry.get("user_id"):
                            continue
                        uid = str(entry["user_id"])
                        _add(uid, live_map.get(uid) or entry, weight, "honor", tag=label)

        # Tier 3: Recent speakers prioritized by group level (beats random passersby in huge groups)
        if len(candidates) < pool_size and live_map:
            def _level_num(m: dict[str, Any]) -> int:
                try:
                    return int(m.get("level") or 0)
                except (TypeError, ValueError):
                    return 0

            recent_pool = [
                m for uid, m in live_map.items()
                if not self._is_excluded(uid, self_id)
                and uid not in seen
                and int(m.get("last_sent_time") or 0) >= since
            ]
            recent_pool.sort(
                key=lambda m: (_level_num(m), int(m.get("last_sent_time") or 0)),
                reverse=True,
            )
            for m in recent_pool:
                uid = str(m["user_id"])
                lvl = _level_num(m)
                _add(uid, m, 1.0 + min(3.0, lvl / 40.0), "active")

            # Final fallback if nobody spoke inside the window
            if len(candidates) < pool_size:
                older = [
                    m for uid, m in live_map.items()
                    if not self._is_excluded(uid, self_id)
                    and uid not in seen
                    and int(m.get("last_sent_time") or 0) > 0
                ]
                older.sort(
                    key=lambda m: (int(m.get("last_sent_time") or 0), _level_num(m)),
                    reverse=True,
                )
                for m in older:
                    _add(str(m["user_id"]), m, 1.0, "active")

        parts: list[str] = []
        if tier_counts["stats"]:
            parts.append(f"近{window_days}天发言 {tier_counts['stats']} 人")
        if tier_counts["honor"]:
            parts.append(f"群荣誉 {tier_counts['honor']} 人")
        if tier_counts["active"]:
            parts.append(f"近期活跃 {tier_counts['active']} 人")
        label = " + ".join(parts) if parts else "暂无"
        return candidates, label

    def _build_hints(
        self, gid: str, uid: str, member: dict[str, Any], avatar_raw: bytes, first_bounds: tuple[int, int, int, int]
    ) -> list[dict[str, Any]]:
        display_name = str(member.get("card") or member.get("nickname") or uid)
        light_name, strong_name = build_name_clues(display_name)
        color_clue = describe_avatar_color(avatar_raw)
        hints: list[dict[str, Any]] = []

        # Hint 1: Mosaic + color tone
        hints.append(
            {
                "text": f"1/{MAX_HINTS} {color_clue}",
                "image_bytes": render_mosaic_webp(avatar_raw),
            }
        )
        # Hint 2: Profile & light name clue
        profile_parts: list[str] = []
        jt = int(member.get("join_time") or 0)
        if jt > 0:
            days = max(0, (int(time.time()) - jt) // 86400)
            if days >= 365:
                profile_parts.append(f"入群{days / 365:.1f}年")
            elif days >= 30:
                profile_parts.append(f"入群{days // 30}个月")
            else:
                profile_parts.append(f"入群{days}天")
        role = str(member.get("role") or "member")
        if role == "owner":
            profile_parts.append("群主")
        elif role == "admin":
            profile_parts.append("管理")
        if member.get("title"):
            profile_parts.append(f"{len(str(member['title']))}字头衔")
        if light_name:
            profile_parts.append(light_name)
        hints.append(
            {
                "text": f"2/{MAX_HINTS} " + (" · ".join(profile_parts) or "常驻群友"),
                "image_bytes": None,
            }
        )
        # Hint 3: Second crop corner
        with Image.open(io.BytesIO(avatar_raw)) as im:
            w, h = im.size
        b2 = _pick_crop_bounds(w, h, ratio=0.34)
        hints.append(
            {
                "text": f"3/{MAX_HINTS} 再看一处",
                "image_bytes": render_crop_webp(avatar_raw, b2),
                "bounds": b2,
            }
        )
        # Hint 4: Activity / relation stats clue
        stat_parts: list[str] = []
        if gid.isdigit() and uid.isdigit():
            since = int(time.time()) - 30 * 86400
            row = self.db.query_one(
                """
                SELECT COUNT(*) AS cnt, COUNT(DISTINCT local_date) AS days,
                       SUM(CASE WHEN local_hour % 100 < 6 THEN 1 ELSE 0 END) AS night
                FROM messages
                WHERE group_id = ? AND user_id = ? AND occurred_at >= ?
                """,
                (int(gid), int(uid), since),
            )
            if row and int(row["cnt"] or 0) > 0:
                cnt = int(row["cnt"])
                stat_parts.append(f"近30天{cnt}条/{int(row['days'] or 0)}天")
                if int(row["night"] or 0) / max(1, cnt) >= 0.3:
                    stat_parts.append("夜猫子")
            rel = self.db.query_one(
                f"""
                SELECT CASE WHEN user_id = ? THEN target_id ELSE user_id END AS peer,
                       SUM(n) AS n
                FROM message_mentions
                WHERE group_id = ? AND occurred_at >= ? AND target_id > 0
                  AND (user_id = ? OR target_id = ?) AND user_id != target_id
                  AND {not_bot_sql('user_id')} AND {not_bot_sql('target_id')}
                GROUP BY peer ORDER BY n DESC LIMIT 1
                """,
                (int(uid), int(gid), since, int(uid), int(uid)),
            )
            if rel and rel.get("peer"):
                names = self.db.member_names(gid)
                peer_name = names.get(str(rel["peer"])) or str(rel["peer"])
                stat_parts.append(f"常互动「{peer_name}」")
        hints.append(
            {
                "text": f"4/{MAX_HINTS} "
                + (" · ".join(stat_parts) if stat_parts else "近期发言较少"),
                "image_bytes": None,
            }
        )
        # Hint 5: Strong name clue
        hints.append(
            {
                "text": f"5/{MAX_HINTS} {strong_name or '无更多提示'}",
                "image_bytes": None,
            }
        )
        return hints

    async def start_game(
        self, bot: Any, group_id: str | int, self_id: str | int = ""
    ) -> tuple[bool, str | None]:
        self._prune_expired()
        gid = str(group_id)
        candidates, pool_label = await self._pick_candidates(bot, gid, self_id=str(self_id or ""))
        if not candidates:
            return False, "暂时找不到合适的群友来出题，请先 /更新群员信息。"

        recent = self._recent.setdefault(gid, deque(maxlen=5))
        filtered = [c for c in candidates if c["user_id"] not in recent] or candidates
        chosen = None
        fetched = None
        for _ in range(min(12, len(filtered))):
            weights = [c["weight"] for c in filtered]
            pick = random.choices(filtered, weights=weights, k=1)[0]
            data = await self.avatars.fetch_avatar(pick["user_id"], size=640, timeout_sec=8.0)
            if data and not data["is_ghost"] and len(data["bytes"]) > 1000:
                chosen = pick
                fetched = data
                break
        if not chosen or not fetched:
            return False, "未能成功拉取群友头像，请稍后再试。"

        raw = fetched["bytes"]
        try:
            with Image.open(io.BytesIO(raw)) as im:
                w, h = im.size
        except Exception:
            return False, "头像图片解析失败，请重试。"
        bounds = _pick_crop_bounds(w, h, ratio=0.28)
        crop_bytes = render_crop_webp(raw, bounds)
        b64 = base64.b64encode(crop_bytes).decode("ascii")
        resp = await send_group_msg(
            bot,
            gid,
            [
                {"type": "image", "data": {"file": f"base64://{b64}"}},
                {
                    "type": "text",
                    "data": {
                        "text": "猜猜是谁？引用 @TA / 提示 / 揭晓"
                    },
                },
            ],
        )
        if not resp or resp.get("message_id") is None:
            return False, "发送出题图片失败。"
        mid = str(resp["message_id"])
        recent.append(chosen["user_id"])
        hints = self._build_hints(gid, chosen["user_id"], chosen["member"], raw, bounds)
        self._active[(gid, mid)] = {
            "group_id": gid,
            "target_uid": chosen["user_id"],
            "member": chosen["member"],
            "avatar_raw": raw,
            "bounds": [bounds],
            "msg_ids": {mid},
            "hints": hints,
            "hint_index": 0,
            "created_at": time.time(),
            "finished": False,
        }
        logger.info(
            f"[{PLUGIN_NAME}] guess game started gid={gid} mid={mid} pool={pool_label}"
        )
        return True, None

    def _find_game(self, gid: str, reply_id: str) -> dict[str, Any] | None:
        self._prune_expired()
        direct = self._active.get((gid, reply_id))
        if direct:
            return direct
        for (g, _), game in self._active.items():
            if g == gid and reply_id in game["msg_ids"]:
                return game
        return None

    async def handle_reply(self, bot: Any, raw_event: dict[str, Any]) -> bool:
        gid = str(raw_event.get("group_id") or "")
        if not gid or not self._active:
            return False
        reply_id = extract_reply_id(raw_event)
        if not reply_id:
            return False
        game = self._find_game(gid, reply_id)
        if not game or game["finished"]:
            return False
        text = extract_raw_plain_text(raw_event)
        msg_id = raw_event.get("message_id")

        if _REVEAL_RE.match(text):
            await self._finish_game(bot, game, winner_uid=None, msg_id=msg_id)
            return True

        if _HINT_RE.match(text):
            idx = game["hint_index"]
            if idx >= len(game["hints"]):
                await send_group_msg(bot, gid, "提示已用完，回复「揭晓」看答案")
                return True
            h = game["hints"][idx]
            game["hint_index"] = idx + 1
            if h.get("bounds"):
                game["bounds"].append(h["bounds"])
            segs: list[dict[str, Any]] = []
            if msg_id:
                segs.append({"type": "reply", "data": {"id": str(msg_id)}})
            if h.get("image_bytes"):
                b64 = base64.b64encode(h["image_bytes"]).decode("ascii")
                segs.append({"type": "image", "data": {"file": f"base64://{b64}"}})
            segs.append({"type": "text", "data": {"text": h["text"]}})
            resp = await send_group_msg(bot, gid, segs)
            if resp and resp.get("message_id") is not None:
                game["msg_ids"].add(str(resp["message_id"]))
            return True

        ats = extract_at_uids(raw_event, exclude_self=True)
        if not ats:
            return False
        guess_uid = ats[0]
        if guess_uid == game["target_uid"]:
            if msg_id:
                await set_msg_emoji_like(bot, msg_id, CORRECT_EMOJI)
            await self._finish_game(
                bot, game, winner_uid=str(raw_event.get("user_id") or ""), msg_id=msg_id
            )
            return True
        if msg_id:
            await set_msg_emoji_like(bot, msg_id, WRONG_EMOJI)
        return True

    async def _finish_game(
        self, bot: Any, game: dict[str, Any], winner_uid: str | None, msg_id: Any
    ) -> None:
        game["finished"] = True
        gid = game["group_id"]
        uid = game["target_uid"]
        member = game["member"]
        display_name = str(member.get("card") or member.get("nickname") or uid)
        reveal_bytes = render_reveal_webp(game["avatar_raw"], game["bounds"])
        b64 = base64.b64encode(reveal_bytes).decode("ascii")
        prefix = "猜对了：" if winner_uid else "答案："
        segs: list[dict[str, Any]] = []
        if msg_id:
            segs.append({"type": "reply", "data": {"id": str(msg_id)}})
        segs.append({"type": "image", "data": {"file": f"base64://{b64}"}})
        segs.append(
            {
                "type": "text",
                "data": {"text": f"{prefix}{display_name}（{uid}）"},
            }
        )
        await send_group_msg(bot, gid, segs)
        for mid in list(game["msg_ids"]):
            self._active.pop((gid, mid), None)
