"""Profile query (/查信息), avatar duration card (/查看头像), and avatar history pack."""

from __future__ import annotations

import base64
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from ..core.avatars import DEFAULT_AVATAR_BASE64, AvatarStore, qq_avatar_url
from ..core.config import GHOST_HEADTIME_MS, PLUGIN_VERSION, TZ_OFFSET_SEC, KhConfig
from ..core.db import KhDatabase
from ..core.onebot import (
    build_forward_node,
    get_group_member_info,
    get_stranger_info,
)
from ..core.renderer import KhRenderer

from .ranking import format_duration_cn

_SH_TZ = timezone(timedelta(seconds=TZ_OFFSET_SEC))


class ProfileService:
    def __init__(
        self, cfg: KhConfig, db: KhDatabase, avatars: AvatarStore, renderer: KhRenderer
    ) -> None:
        self.cfg = cfg
        self.db = db
        self.avatars = avatars
        self.renderer = renderer

    async def query_user_info_text(self, bot: Any, target_uid: str | int) -> str:
        info = await get_stranger_info(bot, target_uid, no_cache=False)
        if not info:
            return f"查询失败：无法获取用户 {target_uid} 的资料（协议端可能未返回）。"
        lines = [f"👤 用户信息：{target_uid}"]
        if info.get("nickname"):
            lines.append(f"昵称：{info['nickname']}")
        sex_map = {"male": "男", "female": "女", "unknown": "未知"}
        if info.get("sex"):
            lines.append(f"性别：{sex_map.get(str(info['sex']), info['sex'])}")
        if info.get("age") is not None and int(info.get("age") or 0) > 0:
            lines.append(f"年龄：{info['age']}")
        if info.get("qid"):
            lines.append(f"QID：{info['qid']}")
        level = info.get("level") or info.get("qqLevel")
        if level is not None:
            lines.append(f"QQ等级：{level}")
        reg_time = int(info.get("reg_time") or info.get("register_time") or 0)
        if reg_time > 0:
            dt = datetime.fromtimestamp(reg_time, tz=_SH_TZ)
            years = max(0, (int(time.time()) - reg_time) // (86400 * 365))
            lines.append(f"注册时间：{dt.strftime('%Y-%m-%d %H:%M')}（约 {years} 年）")
        if info.get("sign") or info.get("long_nick"):
            lines.append(f"个性签名：{info.get('sign') or info.get('long_nick')}")
        return "\n".join(lines)

    async def render_avatar_duration(
        self,
        *,
        bot: Any,
        group_id: str | int,
        target_uid: str | int,
        display_title: str = "头像时长查询",
    ) -> tuple[bytes | None, str | None]:
        gid = str(group_id)
        uid = str(target_uid)
        live = await get_group_member_info(bot, gid, uid, no_cache=True)
        hist = self.db.get_history(gid, uid)
        latest = hist[-1] if hist else {}
        display_name = (
            str((live or {}).get("card") or "")
            or str((live or {}).get("nickname") or "")
            or str(latest.get("card") or "")
            or str(latest.get("nickname") or "")
            or uid
        )
        fetched = await self.avatars.fetch_avatar(uid, size=0, timeout_sec=10.0)
        if fetched:
            if fetched["is_ghost"]:
                return None, f"{display_name}（{uid}）当前似乎使用的是默认头像（无自定义头像时间）。"
            avatar_hash = self.avatars.save_avatar_bytes(fetched["bytes"])
            avatar_url = (
                "data:image/jpeg;base64,"
                + base64.b64encode(fetched["bytes"]).decode("ascii")
            )
            headtime_ms = fetched["headtime"]
            palette = self.avatars.read_palette(avatar_hash)
        elif latest.get("headtime") and latest.get("headtime") != GHOST_HEADTIME_MS:
            avatar_url = self.avatars.read_data_url(
                latest.get("avatar_hash"), fallback=qq_avatar_url(uid, size=640)
            )
            headtime_ms = int(latest["headtime"])
            palette = self.avatars.read_palette(latest.get("avatar_hash"))
        else:
            return None, f"未能获取 {display_name}（{uid}）的头像更新时间。"

        if not headtime_ms:
            return None, f"未能解析 {display_name}（{uid}）的头像更新时间。"

        now_ms = int(time.time() * 1000)
        dur_sec = max(0, (now_ms - headtime_ms) // 1000)
        start_dt = datetime.fromtimestamp(headtime_ms / 1000, tz=_SH_TZ)

        # Collect up to 8 unique older historical avatars
        seen_hashes: set[str] = set()
        if fetched:
            seen_hashes.add(fetched["sha256"])
        hist_avatars: list[dict[str, Any]] = []
        for rec in reversed(hist):
            ah = rec.get("avatar_hash")
            if not ah or ah in seen_hashes:
                continue
            if not self.avatars.path_for_hash(ah):
                continue
            seen_hashes.add(ah)
            hist_avatars.append(
                {
                    "avatar": self.avatars.read_data_url(
                        ah, fallback=DEFAULT_AVATAR_BASE64, thumb=True
                    ),
                    "avatarPalette": self.avatars.read_palette(ah),
                    "hiddenCount": 0,
                }
            )
            if len(hist_avatars) >= 8:
                break

        # Position overlapping circular track
        positions: list[dict[str, Any]] = []
        step = 58
        for idx, item in enumerate(hist_avatars):
            item["leftPx"] = idx * step
            positions.append(item)

        data = {
            "displayName": display_name,
            "displayTitle": display_title or "头像时长查询",
            "targetUid": uid,
            "avatarUrl": avatar_url,
            "durationStr": format_duration_cn(dur_sec),
            "startTimeStr": start_dt.strftime("%Y-%m-%d %H:%M"),
            "historyAvatarPositions": positions,
            "historyTrackHeight": 82 if positions else 0,
            "bodyScale": self.renderer.body_scale(min(120, self.cfg.render_scale)),
            "footer": f"astrbot_plugin_kh v{PLUGIN_VERSION} · 基于 yhArcadia/kh-plugin",
            **palette,
        }
        png = await self.renderer.screenshot("profile-avatar.html", data)
        return png, None

    def build_history_avatar_nodes(
        self, group_id: str | int, target_uid: str | int, bot_uin: str | int
    ) -> list[dict[str, Any]]:
        hist = self.db.get_history(group_id, target_uid)
        seen: set[str] = set()
        nodes: list[dict[str, Any]] = []
        for rec in hist:
            ah = rec.get("avatar_hash")
            if not ah or ah in seen:
                continue
            p = self.avatars.path_for_hash(ah)
            if not p:
                continue
            seen.add(ah)
            b64 = base64.b64encode(p.read_bytes()).decode("ascii")
            ts = rec.get("recordTime") or ""
            nodes.append(
                build_forward_node(
                    name=f"历史头像 #{len(nodes) + 1}",
                    uin=bot_uin,
                    content=[
                        {"type": "text", "data": {"text": f"记录时间：{ts}\n"}},
                        {"type": "image", "data": {"file": f"base64://{b64}"}},
                    ],
                )
            )
        return nodes
