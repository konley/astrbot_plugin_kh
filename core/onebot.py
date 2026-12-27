"""OneBot v11 / NapCat (aiocqhttp) helpers and SSRF-safe image resolver."""

from __future__ import annotations

import ipaddress
import re
import socket
import urllib.parse
from typing import Any

import aiohttp
from astrbot.api import logger

from .config import PLUGIN_NAME

_MAX_IMAGE_BYTES = 15 * 1024 * 1024  # 15 MiB
_BLOCKED_NETS = [
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
]


def is_safe_public_url(url: str) -> bool:
    """Reject non-http(s) URLs and private/loopback/link-local hosts (SSRF guard)."""
    try:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return False
        host = parsed.hostname.strip().lower()
        if host in ("localhost", "localhost.localdomain"):
            return False
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80))
        if not infos:
            return False
        for info in infos:
            addr = ipaddress.ip_address(info[4][0])
            if addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_reserved or addr.is_multicast:
                return False
            if any(addr in net for net in _BLOCKED_NETS):
                return False
        return True
    except Exception:
        return False


async def safe_fetch_image(
    url: str, timeout_sec: float = 15.0, max_bytes: int = _MAX_IMAGE_BYTES
) -> bytes | None:
    if not is_safe_public_url(url):
        logger.warning(f"[{PLUGIN_NAME}] blocked unsafe image URL: {url[:80]}")
        return None
    try:
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=timeout_sec)
        ) as session:
            async with session.get(url, allow_redirects=True) as resp:
                if resp.status != 200:
                    return None
                if resp.url and not is_safe_public_url(str(resp.url)):
                    logger.warning(f"[{PLUGIN_NAME}] blocked unsafe redirect: {resp.url}")
                    return None
                cl = resp.headers.get("Content-Length")
                if cl and cl.isdigit() and int(cl) > max_bytes:
                    return None
                chunks: list[bytes] = []
                total = 0
                async for chunk in resp.content.iter_chunked(65536):
                    total += len(chunk)
                    if total > max_bytes:
                        return None
                    chunks.append(chunk)
                return b"".join(chunks) if chunks else None
    except Exception as err:
        logger.debug(f"[{PLUGIN_NAME}] safe_fetch_image failed: {err}")
        return None


def get_aiocqhttp_bot(context: Any = None, event: Any = None) -> Any | None:
    if event is not None:
        bot = getattr(event, "bot", None)
        if bot is not None and hasattr(bot, "call_action"):
            return bot
    if context is not None:
        for plat in getattr(context, "platform_manager", None) and context.platform_manager.platform_insts or []:
            bot = getattr(plat, "bot", None)
            if bot is not None and hasattr(bot, "call_action"):
                return bot
        # Fallback to deprecated get_platform_inst/get_platform if needed
        pm = getattr(context, "platform_manager", None)
        if pm and hasattr(pm, "get_insts"):
            for plat in pm.get_insts():
                bot = getattr(plat, "bot", None)
                if bot is not None and hasattr(bot, "call_action"):
                    return bot
    return None


async def call_action(bot: Any, action: str, **params: Any) -> Any:
    if bot is None or not hasattr(bot, "call_action"):
        return None
    return await bot.call_action(action, **params)


async def get_group_list(bot: Any) -> list[dict[str, Any]]:
    try:
        res = await call_action(bot, "get_group_list")
        return res if isinstance(res, list) else []
    except Exception as err:
        logger.debug(f"[{PLUGIN_NAME}] get_group_list failed: {err}")
        return []


async def get_group_info(bot: Any, group_id: str | int) -> dict[str, Any] | None:
    try:
        res = await call_action(bot, "get_group_info", group_id=int(group_id))
        return res if isinstance(res, dict) else None
    except Exception:
        return None


async def get_group_honor_info(
    bot: Any, group_id: str | int, honor_type: str = "all"
) -> dict[str, Any] | None:
    """Fetch OneBot v11 group honors (talkative, performer, legend, emotion, strong_newbie)."""
    try:
        res = await call_action(
            bot,
            "get_group_honor_info",
            group_id=int(group_id),
            type=str(honor_type),
        )
        return res if isinstance(res, dict) else None
    except Exception as err:
        logger.debug(f"[{PLUGIN_NAME}] get_group_honor_info gid={group_id} failed: {err}")
        return None


async def get_group_member_list(
    bot: Any, group_id: str | int, no_cache: bool = True
) -> list[dict[str, Any]]:
    try:
        res = await call_action(
            bot,
            "get_group_member_list",
            group_id=int(group_id),
            no_cache=no_cache,
        )
        return res if isinstance(res, list) else []
    except TypeError:
        try:
            res = await call_action(bot, "get_group_member_list", group_id=int(group_id))
            return res if isinstance(res, list) else []
        except Exception as err:
            logger.warning(f"[{PLUGIN_NAME}] get_group_member_list failed: {err}")
            return []
    except Exception as err:
        logger.warning(f"[{PLUGIN_NAME}] get_group_member_list failed: {err}")
        return []


async def get_group_member_info(
    bot: Any, group_id: str | int, user_id: str | int, no_cache: bool = True
) -> dict[str, Any] | None:
    try:
        res = await call_action(
            bot,
            "get_group_member_info",
            group_id=int(group_id),
            user_id=int(user_id),
            no_cache=no_cache,
        )
        return res if isinstance(res, dict) else None
    except Exception:
        return None


async def get_stranger_info(
    bot: Any, user_id: str | int, no_cache: bool = False
) -> dict[str, Any] | None:
    try:
        res = await call_action(
            bot,
            "get_stranger_info",
            user_id=int(user_id),
            no_cache=no_cache,
        )
        return res if isinstance(res, dict) else None
    except Exception:
        return None


async def set_msg_emoji_like(
    bot: Any, message_id: str | int, emoji_id: int | str, set_flag: bool = True
) -> bool:
    try:
        await call_action(
            bot,
            "set_msg_emoji_like",
            message_id=int(message_id),
            emoji_id=str(emoji_id),
            set=set_flag,
        )
        return True
    except Exception as err:
        logger.debug(f"[{PLUGIN_NAME}] set_msg_emoji_like failed: {err}")
        return False


async def delete_msg(bot: Any, message_id: str | int) -> bool:
    try:
        await call_action(bot, "delete_msg", message_id=int(message_id))
        return True
    except Exception as err:
        logger.debug(f"[{PLUGIN_NAME}] delete_msg failed: {err}")
        return False


async def send_poke(bot: Any, group_id: str | int, user_id: str | int) -> bool:
    try:
        await call_action(
            bot, "send_poke", group_id=int(group_id), user_id=int(user_id)
        )
        return True
    except Exception:
        return False


async def get_msg(bot: Any, message_id: str | int) -> dict[str, Any] | None:
    try:
        res = await call_action(bot, "get_msg", message_id=int(message_id))
        return res if isinstance(res, dict) else None
    except Exception:
        return None


async def get_forward_msg(bot: Any, forward_id: str) -> list[dict[str, Any]]:
    try:
        res = await call_action(bot, "get_forward_msg", id=str(forward_id))
        if isinstance(res, dict):
            msgs = res.get("messages") or res.get("message") or []
            return msgs if isinstance(msgs, list) else []
        return res if isinstance(res, list) else []
    except Exception:
        return []


async def send_group_msg(
    bot: Any, group_id: str | int, message: list[dict[str, Any]] | str
) -> dict[str, Any] | None:
    try:
        res = await call_action(
            bot, "send_group_msg", group_id=int(group_id), message=message
        )
        return res if isinstance(res, dict) else None
    except Exception as err:
        logger.warning(f"[{PLUGIN_NAME}] send_group_msg failed gid={group_id}: {err}")
        return None


async def send_private_msg(
    bot: Any, user_id: str | int, message: list[dict[str, Any]] | str
) -> dict[str, Any] | None:
    try:
        res = await call_action(
            bot, "send_private_msg", user_id=int(user_id), message=message
        )
        return res if isinstance(res, dict) else None
    except Exception as err:
        logger.warning(f"[{PLUGIN_NAME}] send_private_msg failed uid={user_id}: {err}")
        return None


async def send_group_forward_msg(
    bot: Any, group_id: str | int, nodes: list[dict[str, Any]]
) -> dict[str, Any] | None:
    try:
        res = await call_action(
            bot, "send_group_forward_msg", group_id=int(group_id), messages=nodes
        )
        return res if isinstance(res, dict) else None
    except Exception as err:
        logger.warning(f"[{PLUGIN_NAME}] send_group_forward_msg failed: {err}")
        return None


async def send_private_forward_msg(
    bot: Any, user_id: str | int, nodes: list[dict[str, Any]]
) -> dict[str, Any] | None:
    try:
        res = await call_action(
            bot, "send_private_forward_msg", user_id=int(user_id), messages=nodes
        )
        return res if isinstance(res, dict) else None
    except Exception as err:
        logger.warning(f"[{PLUGIN_NAME}] send_private_forward_msg failed: {err}")
        return None


def build_forward_node(
    name: str, uin: str | int, content: list[dict[str, Any]]
) -> dict[str, Any]:
    return {
        "type": "node",
        "data": {"name": str(name), "uin": str(uin), "content": content},
    }


def extract_at_uids(raw_message: dict[str, Any], exclude_self: bool = False) -> list[str]:
    """Extract unique @mentioned QQ UIDs in order from OneBot array message."""
    self_id = str(raw_message.get("self_id") or "")
    segs = raw_message.get("message")
    out: list[str] = []
    seen: set[str] = set()
    if isinstance(segs, list):
        for seg in segs:
            if not isinstance(seg, dict) or seg.get("type") != "at":
                continue
            qq = str((seg.get("data") or {}).get("qq") or "").strip()
            if not qq or qq == "all":
                continue
            if exclude_self and qq == self_id:
                continue
            if qq not in seen:
                seen.add(qq)
                out.append(qq)
    return out


def extract_reply_id(raw_message: dict[str, Any]) -> str | None:
    segs = raw_message.get("message")
    if isinstance(segs, list):
        for seg in segs:
            if isinstance(seg, dict) and seg.get("type") == "reply":
                rid = str((seg.get("data") or {}).get("id") or "").strip()
                if rid:
                    return rid
    raw_text = str(raw_message.get("raw_message") or "")
    m = re.search(r"\[CQ:reply,id=(-?\d+)\]", raw_text)
    return m.group(1) if m else None


def extract_raw_plain_text(raw_message: dict[str, Any]) -> str:
    """Return concatenated text segments (preserving exact prefix like '/' or '#')."""
    segs = raw_message.get("message")
    if isinstance(segs, list):
        parts: list[str] = []
        for seg in segs:
            if isinstance(seg, dict) and seg.get("type") == "text":
                parts.append(str((seg.get("data") or {}).get("text") or ""))
        return "".join(parts).strip()
    return str(raw_message.get("raw_message") or "").strip()


async def resolve_image_urls_from_segments(
    bot: Any, segs: list[dict[str, Any]], depth: int = 0
) -> list[str]:
    """Recursively collect image URLs from message segments (including forward cards)."""
    if depth > 6 or not isinstance(segs, list):
        return []
    urls: list[str] = []
    for seg in segs:
        if not isinstance(seg, dict):
            continue
        t = seg.get("type")
        data = seg.get("data") or {}
        if t == "image":
            u = data.get("url") or data.get("file") or ""
            if isinstance(u, str) and u.startswith(("http://", "https://")):
                urls.append(u)
        elif t == "forward":
            inline = data.get("content")
            if isinstance(inline, list):
                urls.extend(await resolve_image_urls_from_segments(bot, inline, depth + 1))
            elif data.get("id"):
                nodes = await get_forward_msg(bot, str(data["id"]))
                for node in nodes:
                    content = node.get("content") or (node.get("data") or {}).get("content")
                    if isinstance(content, list):
                        urls.extend(
                            await resolve_image_urls_from_segments(bot, content, depth + 1)
                        )
    return urls


def extract_qq_from_text(text: str) -> list[str]:
    return re.findall(r"\b(\d{5,12})\b", text or "")


async def get_bot_version_info(bot: Any) -> dict[str, Any]:
    try:
        res = await call_action(bot, "get_version_info")
        return res if isinstance(res, dict) else {}
    except Exception:
        return {}
