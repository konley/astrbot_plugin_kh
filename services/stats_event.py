"""OneBot v11 group message normalizer for message-stats SQLite ingestion."""

from __future__ import annotations

import json
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from ..core.config import TZ_OFFSET_SEC, KhConfig
from ..core.fulltext import FulltextGate
from ..core.policy import is_group_allowed_for_record, is_user_blacklisted

_SH_TZ = timezone(timedelta(seconds=TZ_OFFSET_SEC))
_MAX_TS = 253402271999

TYPE_BITS = {
    "text": 1,
    "image": 2,
    "face": 4,
    "mface": 8,
    "at": 16,
    "reply": 32,
    "video": 64,
    "record": 128,
    "file": 256,
    "forward": 512,
    "json": 1024,
    "xml": 2048,
    "poke": 4096,
    "card": 8192,
    "other": 16384,
}

PRIMARY_ORDER = (
    "text",
    "image",
    "forward",
    "video",
    "record",
    "file",
    "card",
    "face",
    "mface",
    "poke",
    "at",
    "reply",
    "json",
    "xml",
    "other",
)


def shanghai_buckets(ts_sec: int) -> tuple[int, int, int]:
    """Return (local_month YYYYMM, local_date YYYYMMDD, local_hour YYYYMMDDHH) in UTC+8."""
    dt = datetime.fromtimestamp(ts_sec, tz=_SH_TZ)
    local_month = dt.year * 100 + dt.month
    local_date = local_month * 100 + dt.day
    local_hour = local_date * 100 + dt.hour
    return local_month, local_date, local_hour


def _safe_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        iv = int(str(val).strip())
        return iv
    except (ValueError, TypeError):
        return None


def _card_kind(seg_type: str, data: dict[str, Any]) -> str | None:
    raw = data.get("data") or data.get("content") or ""
    if not isinstance(raw, str) or len(raw) > 65536:
        return None
    if seg_type == "xml":
        return "xml" if re.search(r"<msg\b", raw) else None
    if seg_type == "json":
        try:
            obj = json.loads(raw)
        except Exception:
            return None
        app = str((obj or {}).get("app") or "").lower() if isinstance(obj, dict) else ""
        if "miniapp" in app:
            return "miniapp"
        if "music" in app:
            return "music"
        if "structmsg" in app:
            return "link"
        return "other"
    return None


def normalize_group_message(
    raw_event: dict[str, Any],
    cfg: KhConfig,
    fulltext_gate: FulltextGate,
    *,
    group_name: str | None = None,
    allow_text: bool = True,
) -> dict[str, Any] | None:
    """Normalize an OneBot v11 group message dict for SQLite ingestion."""
    if not cfg.message_stats_enabled:
        return None
    if raw_event.get("message_type") not in ("group", None):
        return None
    if raw_event.get("guild_id") or raw_event.get("channel_id"):
        return None
    if raw_event.get("anonymous") or raw_event.get("sub_type") == "anonymous":
        return None

    gid = _safe_int(raw_event.get("group_id"))
    sender = raw_event.get("sender") if isinstance(raw_event.get("sender"), dict) else {}
    uid = _safe_int(raw_event.get("user_id") or sender.get("user_id"))
    self_id = _safe_int(raw_event.get("self_id"))
    if not gid or gid <= 0 or not uid or uid <= 0:
        return None
    if self_id and uid == self_id:
        return None
    if not is_group_allowed_for_record(gid, cfg):
        return None
    if str(gid) in set(cfg.message_stats_exclude_groups):
        return None
    if is_user_blacklisted(uid, cfg):
        return None

    ts = _safe_int(raw_event.get("time")) or int(time.time())
    if ts <= 0 or ts > _MAX_TS:
        return None

    msg_id_raw = raw_event.get("message_id")
    msg_id = str(msg_id_raw).strip() if msg_id_raw is not None and str(msg_id_raw) != "" else None
    seq_val = _safe_int(raw_event.get("real_seq") or raw_event.get("message_seq"))
    if seq_val == 0:
        seq_val = None

    segs = raw_event.get("message")
    if not isinstance(segs, list):
        segs = []
        raw_text = str(raw_event.get("raw_message") or "")
        if raw_text:
            segs = [{"type": "text", "data": {"text": raw_text}}]

    counts = {
        "text_chars": 0,
        "text_segment_count": 0,
        "image_count": 0,
        "face_count": 0,
        "emoji_count": 0,
        "at_count": 0,
        "reply_count": 0,
        "video_count": 0,
        "audio_count": 0,
        "file_count": 0,
        "json_count": 0,
        "xml_count": 0,
        "forward_count": 0,
        "other_count": 0,
    }
    type_mask = 0
    card_kind: str | None = None
    text_parts: list[str] = []
    mentions_map: dict[tuple[str, int], dict[str, Any]] = {}

    for seg in segs:
        if not isinstance(seg, dict):
            continue
        t = str(seg.get("type") or "other").lower()
        data = seg.get("data") if isinstance(seg.get("data"), dict) else {}
        if t == "text":
            txt = str(data.get("text") or "")
            stripped = txt.strip()
            if stripped:
                type_mask |= TYPE_BITS["text"]
                counts["text_segment_count"] += 1
                counts["text_chars"] += len(stripped)
                text_parts.append(stripped)
        elif t == "image":
            type_mask |= TYPE_BITS["image"]
            counts["image_count"] += 1
        elif t == "face":
            type_mask |= TYPE_BITS["face"]
            counts["face_count"] += 1
        elif t == "mface":
            type_mask |= TYPE_BITS["mface"]
            counts["emoji_count"] += 1
        elif t == "at":
            type_mask |= TYPE_BITS["at"]
            counts["at_count"] += 1
            qq_raw = str(data.get("qq") or "").strip()
            if qq_raw == "all":
                mk = ("at_all", -1)
                entry = mentions_map.setdefault(
                    mk, {"kind": "at_all", "target_id": -1, "target_message_id": None, "n": 0}
                )
                entry["n"] += 1
            else:
                target_int = _safe_int(qq_raw)
                if target_int and target_int > 0:
                    mk = ("at", target_int)
                    entry = mentions_map.setdefault(
                        mk, {"kind": "at", "target_id": target_int, "target_message_id": None, "n": 0}
                    )
                    entry["n"] += 1
        elif t == "reply":
            type_mask |= TYPE_BITS["reply"]
            counts["reply_count"] += 1
            rid = str(data.get("id") or "").strip()
            if rid:
                mk = ("reply", 0)
                entry = mentions_map.setdefault(
                    mk, {"kind": "reply", "target_id": 0, "target_message_id": rid, "n": 0}
                )
                entry["n"] += 1
        elif t == "video":
            type_mask |= TYPE_BITS["video"]
            counts["video_count"] += 1
        elif t == "record":
            type_mask |= TYPE_BITS["record"]
            counts["audio_count"] += 1
        elif t == "file":
            type_mask |= TYPE_BITS["file"]
            counts["file_count"] += 1
        elif t == "forward":
            type_mask |= TYPE_BITS["forward"]
            counts["forward_count"] += 1
        elif t == "json":
            type_mask |= TYPE_BITS["json"]
            counts["json_count"] += 1
            ck = _card_kind("json", data)
            if ck:
                type_mask |= TYPE_BITS["card"]
                card_kind = card_kind or ck
        elif t == "xml":
            type_mask |= TYPE_BITS["xml"]
            counts["xml_count"] += 1
            ck = _card_kind("xml", data)
            if ck:
                type_mask |= TYPE_BITS["card"]
                card_kind = card_kind or ck
        elif t == "poke":
            type_mask |= TYPE_BITS["poke"]
            counts["other_count"] += 1
        else:
            type_mask |= TYPE_BITS["other"]
            counts["other_count"] += 1

    primary_type = "other"
    for candidate in PRIMARY_ORDER:
        if type_mask & TYPE_BITS[candidate]:
            primary_type = candidate
            break

    local_month, local_date, local_hour = shanghai_buckets(ts)
    dedupe_key = f"mid:{gid}:{msg_id}" if msg_id is not None else None
    joined_text = " ".join(text_parts).strip()
    retain_text = (
        allow_text
        and msg_id is not None
        and bool(joined_text)
        and fulltext_gate.can_retain_text(gid)
    )

    return {
        "dedupe_key": dedupe_key,
        "message_id": msg_id,
        "message_seq": seq_val,
        "group_id": gid,
        "group_name": group_name or raw_event.get("group_name") or None,
        "user_id": uid,
        "self_id": self_id,
        "nickname": str(sender.get("nickname") or ""),
        "card": str(sender.get("card") or ""),
        "title": str(sender.get("title") or ""),
        "role": str(sender.get("role") or "member"),
        "occurred_at": ts,
        "local_hour": local_hour,
        "local_date": local_date,
        "local_month": local_month,
        "message_type": "group",
        "primary_type": primary_type,
        "type_mask": type_mask,
        "card_kind": card_kind,
        "segment_count": len(segs),
        "mentions": list(mentions_map.values()),
        "text": joined_text if retain_text else None,
        "created_at": int(time.time()),
        **counts,
    }
