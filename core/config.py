"""Configuration wrapper and normalization helpers."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from astrbot.api import logger

PLUGIN_NAME = "astrbot_plugin_kh"
PLUGIN_VERSION = "1.2.4"
GHOST_HEADTIME_MS = 631152000000
TZ_OFFSET_SEC = 8 * 3600  # Asia/Shanghai (UTC+8)


def normalize_id_list(value: Any) -> list[str]:
    """Normalize config lists of group/user IDs into deduplicated string IDs."""
    if value is None:
        return []
    raw_items: list[Any]
    if isinstance(value, str):
        raw_items = [p.strip() for p in re.split(r"[\s,;，；]+", value) if p.strip()]
    elif isinstance(value, (list, tuple, set)):
        raw_items = list(value)
    else:
        raw_items = [value]
    result: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        s = str(item).strip()
        if not s or s in seen:
            continue
        seen.add(s)
        result.append(s)
    return result


def normalize_linked_groups(value: Any) -> list[list[str]]:
    """Parse linked_groups from list[list], list[str], or JSON strings."""
    if not value:
        return []
    groups: list[list[str]] = []
    items = value if isinstance(value, list) else [value]
    for entry in items:
        if isinstance(entry, str):
            text = entry.strip()
            if not text:
                continue
            if text.startswith("["):
                try:
                    parsed = json.loads(text)
                    ids = normalize_id_list(parsed)
                except Exception:
                    ids = normalize_id_list(text)
            else:
                ids = normalize_id_list(text)
        elif isinstance(entry, (list, tuple, set)):
            ids = normalize_id_list(entry)
        else:
            continue
        if len(ids) >= 2:
            groups.append(ids)
    return groups


def clamp_int(value: Any, default: int, lo: int, hi: int) -> int:
    try:
        v = int(float(value))
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


class KhConfig:
    """Typed accessor over AstrBot's plugin config dict."""

    def __init__(self, raw: Any, plugin_root: Path, data_dir: Path) -> None:
        self.raw = raw if raw is not None else {}
        self.plugin_root = plugin_root
        self.data_dir = data_dir
        self.heads_dir = data_dir / "heads"
        self.orphans_dir = self.heads_dir / "orphans"
        self.backups_dir = data_dir / "backups"
        self.db_path = data_dir / "kh.sqlite"
        self.fulltext_path = data_dir / "fulltext.txt"
        self.bots_path = data_dir / "message-stats-bots.json"
        self.wordcloud_dict_path = data_dir / "wordcloud-dict.json"
        self.templates_dir = plugin_root / "resources" / "templates"
        self.fonts_dir = plugin_root / "resources" / "fonts"

    def ensure_dirs(self) -> None:
        for d in (self.data_dir, self.heads_dir, self.orphans_dir, self.backups_dir):
            d.mkdir(parents=True, exist_ok=True)

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self.raw.get(key, default)
        except Exception:
            return default

    def save_value(self, key: str, value: Any) -> None:
        """Persist a config change if AstrBot's AstrBotConfig supports save_config()."""
        try:
            self.raw[key] = value
            saver = getattr(self.raw, "save_config", None)
            if callable(saver):
                saver()
        except Exception as err:
            logger.warning(f"[{PLUGIN_NAME}] save_config failed for {key}: {err}")

    @property
    def command_prefix(self) -> str:
        prefix = str(self.get("command_prefix", "/")).strip()
        return prefix or "/"

    @property
    def group_blacklist(self) -> list[str]:
        val = self.get("group_blacklist", None)
        if val is None:
            return []
        return normalize_id_list(val)

    @property
    def group_whitelist(self) -> list[str]:
        return normalize_id_list(self.get("group_whitelist", []))

    @property
    def no_record_groups(self) -> list[str]:
        return normalize_id_list(self.get("no_record_groups", []))

    @property
    def user_blacklist(self) -> list[str]:
        return normalize_id_list(self.get("user_blacklist", []))

    @property
    def linked_groups(self) -> list[list[str]]:
        return normalize_linked_groups(self.get("linked_groups", []))

    @property
    def max_save_length(self) -> int:
        return clamp_int(self.get("max_save_length", 100), 100, 1, 500)

    @property
    def max_render_length(self) -> int:
        return clamp_int(self.get("max_render_length", 10), 10, 1, 100)

    @property
    def reverse_history_threshold(self) -> int:
        return clamp_int(self.get("reverse_history_threshold", 999), 999, 0, 9999)

    @property
    def monitor_cd(self) -> int:
        return clamp_int(self.get("monitor_cd", 600), 600, 5, 86400)

    @property
    def auto_update_groups(self) -> list[str]:
        return normalize_id_list(self.get("auto_update_groups", []))

    @property
    def update_schedule(self) -> str:
        return str(self.get("update_schedule", "30 3 * * *") or "30 3 * * *").strip()

    @property
    def orphan_scan_schedule(self) -> str:
        return str(
            self.get("orphan_scan_schedule", "30 4 * * *") or "30 4 * * *"
        ).strip()

    @property
    def notify_groups(self) -> list[str]:
        return normalize_id_list(self.get("notify_groups", []))

    @property
    def max_notify_render_length(self) -> int:
        return clamp_int(self.get("max_notify_render_length", 2), 2, 1, 200)

    @property
    def notify_default_rules(self) -> dict[str, bool]:
        return {
            "avatar": bool(self.get("notify_default_avatar", True)),
            "nickname": bool(self.get("notify_default_nickname", True)),
            "title": bool(self.get("notify_default_title", True)),
            "card": bool(self.get("notify_default_card", True)),
            "role": bool(self.get("notify_default_role", True)),
        }

    @property
    def notify_rules_groups(self) -> dict[str, dict[str, bool]]:
        raw = self.get("notify_rules_groups", {})
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except Exception:
                return {}
        if not isinstance(raw, dict):
            return {}
        out: dict[str, dict[str, bool]] = {}
        for gid, rules in raw.items():
            if not isinstance(rules, dict):
                continue
            out[str(gid).strip()] = {
                k: bool(rules.get(k, False))
                for k in ("avatar", "nickname", "title", "card", "role")
            }
        return out

    @property
    def leave_notice_all_groups(self) -> bool:
        return bool(self.get("leave_notice_all_groups", False))

    @property
    def leave_notice_groups(self) -> list[str]:
        return normalize_id_list(self.get("leave_notice_groups", []))

    @property
    def rank_limit(self) -> int:
        return clamp_int(self.get("rank_limit", 50), 50, 1, 500)

    @property
    def rank_show_left_members(self) -> bool:
        return bool(self.get("rank_show_left_members", True))

    @property
    def wordcloud_rank_limit(self) -> int:
        return clamp_int(self.get("wordcloud_rank_limit", 20), 20, 1, 100)

    @property
    def render_scale(self) -> int:
        return clamp_int(self.get("render_scale", 120), 120, 50, 200)

    @property
    def browser_idle_seconds(self) -> int:
        return clamp_int(self.get("browser_idle_seconds", 180), 180, 30, 3600)

    @property
    def poke_enabled(self) -> bool:
        return bool(self.get("poke_enabled", False))

    @property
    def poke_groups(self) -> list[str]:
        return normalize_id_list(self.get("poke_groups", []))

    @property
    def poke_earliest_count(self) -> int:
        return clamp_int(self.get("poke_earliest_count", 2), 2, 0, 50)

    @property
    def poke_latest_count(self) -> int:
        return clamp_int(self.get("poke_latest_count", 3), 3, 0, 50)

    @property
    def poke_render_scale(self) -> int:
        return clamp_int(self.get("poke_render_scale", 100), 100, 50, 200)

    @property
    def poke_recall_seconds(self) -> int:
        return clamp_int(self.get("poke_recall_seconds", 60), 60, 0, 120)

    @property
    def poke_cooldown_seconds(self) -> int:
        return clamp_int(self.get("poke_cooldown_seconds", 30), 30, 0, 3600)

    @property
    def poke_cooldown_messages(self) -> int:
        return clamp_int(self.get("poke_cooldown_messages", 10), 10, 0, 500)

    @property
    def guess_window_days(self) -> int:
        return clamp_int(self.get("guess_window_days", 7), 7, 1, 90)

    @property
    def guess_pool_size(self) -> int:
        return clamp_int(self.get("guess_pool_size", 20), 20, 5, 100)

    @property
    def guess_use_honor(self) -> bool:
        return bool(self.get("guess_use_honor", True))

    @property
    def recall_policy(self) -> str:
        val = str(self.get("recall_policy", "requester_or_admin")).strip()
        if val in ("requester_or_admin", "admin_only", "anyone"):
            return val
        return "requester_or_admin"

    @property
    def message_stats_enabled(self) -> bool:
        return bool(self.get("message_stats_enabled", True))

    @property
    def message_stats_retention_days(self) -> int:
        return clamp_int(self.get("message_stats_retention_days", 730), 730, 1, 3650)

    @property
    def message_stats_exclude_groups(self) -> list[str]:
        return normalize_id_list(self.get("message_stats_exclude_groups", []))

    @property
    def message_stats_others_detail(self) -> str:
        val = str(self.get("message_stats_others_detail", "admin")).strip()
        return val if val in ("off", "admin", "master", "all") else "admin"

    @property
    def message_stats_rollup(self) -> bool:
        return bool(self.get("message_stats_rollup", False))

    @property
    def message_stats_hourly_days(self) -> int:
        return clamp_int(self.get("message_stats_hourly_days", 180), 180, 1, 3650)

    @property
    def message_stats_backfill(self) -> str:
        val = str(self.get("message_stats_backfill", "manual")).strip()
        return val if val in ("manual", "recent", "on", "off") else "manual"

    @property
    def message_stats_backfill_days(self) -> int:
        return clamp_int(self.get("message_stats_backfill_days", 0), 0, 0, 3650)

    @property
    def message_stats_auto_backfill_days(self) -> int:
        return clamp_int(self.get("message_stats_auto_backfill_days", 30), 30, 0, 3650)

    @property
    def message_stats_relation_members(self) -> int:
        return clamp_int(self.get("message_stats_relation_members", 15), 15, 3, 50)

    @property
    def message_stats_retain_text(self) -> bool:
        return bool(self.get("message_stats_retain_text", False))

    @property
    def message_stats_text_groups(self) -> list[str]:
        return normalize_id_list(self.get("message_stats_text_groups", []))

    @property
    def message_stats_text_retention_days(self) -> int:
        return clamp_int(
            self.get("message_stats_text_retention_days", 90), 90, 1, 3650
        )

    @property
    def message_stats_text_per_user(self) -> int:
        return clamp_int(self.get("message_stats_text_per_user", 2000), 2000, 1, 50000)

    def dynamic_scale(self, count: int, kind: str = "history") -> int:
        base = self.render_scale
        if kind == "rank":
            if count <= 50:
                cap = 200
            elif count <= 100:
                cap = 150
            elif count <= 200:
                cap = 100
            elif count <= 400:
                cap = 80
            else:
                cap = 50
        else:
            if count <= 20:
                cap = 200
            elif count <= 30:
                cap = 150
            elif count <= 50:
                cap = 100
            elif count <= 70:
                cap = 80
            else:
                cap = 50
        return max(50, min(base, cap))
