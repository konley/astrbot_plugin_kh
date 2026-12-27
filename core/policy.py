"""Group/user policy, blacklist (silent-record & admin-only), and permissions."""

from __future__ import annotations

from typing import Iterable

from .config import KhConfig


def is_group_blacklisted(group_id: str | int, cfg: KhConfig) -> bool:
    """Return True if group is in silent-record admin-only blacklist."""
    gid = str(group_id or "").strip()
    if not gid:
        return False
    return gid in set(cfg.group_blacklist)


def is_group_allowed_for_record(group_id: str | int, cfg: KhConfig) -> bool:
    """Return True if passive recording is allowed for this group.

    NOTE: group_blacklist STILL records passively! Only group_whitelist /
    no_record_groups stop recording.
    """
    gid = str(group_id or "").strip()
    if not gid:
        return False
    wl = set(cfg.group_whitelist)
    if wl:
        return gid in wl
    return gid not in set(cfg.no_record_groups)


def is_user_blacklisted(user_id: str | int, cfg: KhConfig) -> bool:
    uid = str(user_id or "").strip()
    if not uid:
        return True
    return uid in set(cfg.user_blacklist)


def should_notify_for_changes(
    group_id: str | int, changes: Iterable[str], cfg: KhConfig
) -> bool:
    gid = str(group_id or "").strip()
    if not gid or is_group_blacklisted(gid, cfg):
        return False
    if gid not in set(cfg.notify_groups):
        return False
    group_rules = cfg.notify_rules_groups.get(gid)
    rules = group_rules if group_rules is not None else cfg.notify_default_rules
    return any(rules.get(ch, False) for ch in changes)


def is_leave_notice_enabled(group_id: str | int, cfg: KhConfig) -> bool:
    gid = str(group_id or "").strip()
    if not gid or is_group_blacklisted(gid, cfg):
        return False
    if cfg.leave_notice_all_groups:
        return True
    return gid in set(cfg.leave_notice_groups)


def is_poke_group_eligible(group_id: str | int, cfg: KhConfig) -> bool:
    gid = str(group_id or "").strip()
    if not gid or not cfg.poke_enabled:
        return False
    if is_group_blacklisted(gid, cfg):
        return False
    if not is_group_allowed_for_record(gid, cfg):
        return False
    pg = set(cfg.poke_groups)
    return not pg or gid in pg


def get_linked_group_union(group_id: str | int, cfg: KhConfig) -> list[str]:
    """Return sorted unique union of all linked groups containing group_id."""
    gid = str(group_id or "").strip()
    union: set[str] = set()
    for group in cfg.linked_groups:
        if gid in group:
            union.update(group)
    if union:
        union.add(gid)
    return sorted(union)


def can_query_member_stats(
    sender_id: str | int,
    target_id: str | int,
    is_bot_admin: bool,
    sender_role: str,
    policy: str,
) -> bool:
    if str(sender_id) == str(target_id):
        return True
    if is_bot_admin:
        return True
    if policy == "all":
        return True
    if policy == "admin":
        return str(sender_role or "").lower() in ("owner", "admin")
    return False


def can_recall_tracked_message(
    policy: str,
    operator_id: str | int,
    requester_id: str | int | None,
    is_bot_admin: bool,
    operator_role: str,
) -> bool:
    if is_bot_admin:
        return True
    if policy == "anyone":
        return True
    if policy == "admin_only":
        return str(operator_role or "").lower() in ("owner", "admin")
    # default: requester_or_admin
    if requester_id is not None and str(operator_id) == str(requester_id):
        return True
    return str(operator_role or "").lower() in ("owner", "admin")
