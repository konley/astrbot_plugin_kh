"""AstrBot native Plugin Page Web API Mixin (zero XSS, zero path traversal)."""

from __future__ import annotations

import asyncio
import base64
from typing import Any

from astrbot.api import logger
from quart import jsonify, request

from .avatars import DEFAULT_AVATAR_BASE64, AvatarStore
from .config import PLUGIN_NAME, PLUGIN_VERSION, KhConfig
from .db import KhDatabase
from .fulltext import FulltextGate


class WebApiMixin:
    """Registered via context.register_web_api() during Star.__init__."""

    context: Any
    cfg: KhConfig
    db: KhDatabase
    avatars: AvatarStore
    fulltext_gate: FulltextGate

    def _register_webui_api(
        self, route: str, handler, methods: list[str], desc: str
    ) -> None:
        route_path = f"/{PLUGIN_NAME}/{route.strip('/')}"

        async def logged_handler(*args, **kwargs):
            try:
                return await handler(*args, **kwargs)
            except Exception as err:
                logger.exception(f"[{PLUGIN_NAME}] webapi {route_path} failed: {err}")
                return jsonify({"error": str(err)}), 500

        logged_handler.__name__ = f"webui_{handler.__name__}"
        self.context.register_web_api(route_path, logged_handler, methods, desc)

    def _register_web_apis(self) -> None:
        self._register_webui_api("overview", self._api_overview, ["GET"], "KH overview stats")
        self._register_webui_api("members", self._api_members, ["GET"], "KH group members")
        self._register_webui_api("history", self._api_history, ["GET"], "KH member history")
        self._register_webui_api("search", self._api_search, ["GET"], "KH global member search")
        self._register_webui_api(
            "blacklist", self._api_blacklist, ["GET", "POST"], "KH group/user blacklist"
        )
        self._register_webui_api(
            "avatar/data", self._api_avatar_data, ["GET"], "KH safe Base64 avatar preview"
        )

    async def _api_overview(self):
        heads = await asyncio.to_thread(self.avatars.heads_disk_usage)
        orphans = await asyncio.to_thread(self.avatars.list_orphans)
        groups_rows = await self.db.aquery(
            """
            SELECT ir.group_id,
                   COUNT(DISTINCT ir.user_id) AS member_count,
                   COUNT(*) AS record_count,
                   MAX(ir.record_ts) AS last_record_ts,
                   COALESCE(g.group_name, ir.group_id) AS group_name
            FROM identity_records ir
            LEFT JOIN groups g ON g.group_id = CAST(ir.group_id AS INTEGER)
            GROUP BY ir.group_id
            ORDER BY record_count DESC
            """
        )
        blacklist_set = set(self.cfg.group_blacklist)
        groups = [
            {
                "group_id": str(r["group_id"]),
                "group_name": str(r["group_name"] or r["group_id"]),
                "member_count": int(r["member_count"] or 0),
                "record_count": int(r["record_count"] or 0),
                "last_record_ts": int(r["last_record_ts"] or 0),
                "blacklisted": str(r["group_id"]) in blacklist_set,
            }
            for r in groups_rows
        ]
        msg_cnt = (await self.db.aquery_one("SELECT COUNT(*) AS cnt FROM messages")) or {}
        txt_cnt = (await self.db.aquery_one("SELECT COUNT(*) AS cnt FROM message_texts")) or {}
        tot_recs = sum(g["record_count"] for g in groups)
        tot_members = sum(g["member_count"] for g in groups)
        return jsonify(
            {
                "version": PLUGIN_VERSION,
                "group_count": len(groups),
                "member_count": tot_members,
                "record_count": tot_recs,
                "message_count": int(msg_cnt.get("cnt") or 0),
                "text_count": int(txt_cnt.get("cnt") or 0),
                "fulltext_enabled": self.fulltext_gate.can_retain_text(),
                "avatar_count": heads["count"],
                "avatar_bytes": heads["bytes"],
                "orphan_count": orphans["count"],
                "db_bytes": self.db.db_size_bytes(),
                "blacklist_count": len(blacklist_set),
                "command_prefix": self.cfg.command_prefix,
                "groups": groups,
            }
        )

    async def _api_members(self):
        gid = (request.args.get("group_id") or "").strip()
        if not gid:
            return jsonify({"error": "missing group_id"}), 400
        sort_by = (request.args.get("sort_by") or "vest").strip()
        try:
            page = max(1, int(request.args.get("page") or 1))
            page_size = max(1, min(100, int(request.args.get("page_size") or 30)))
        except ValueError:
            page, page_size = 1, 30

        histories = await asyncio.to_thread(self.db.list_group_member_histories, gid)
        items = []
        for uid, hist in histories.items():
            latest = hist[-1]
            uniq_avatars = len({r.get("avatar_hash") for r in hist if r.get("avatar_hash")})
            items.append(
                {
                    "user_id": uid,
                    "display_name": latest.get("card") or latest.get("nickname") or uid,
                    "nickname": latest.get("nickname") or "",
                    "card": latest.get("card") or "",
                    "title": latest.get("title") or "",
                    "role": latest.get("role") or "member",
                    "vest_count": len(hist),
                    "avatar_count": uniq_avatars,
                    "join_time": int(latest.get("join_time") or 0),
                    "last_sent_time": int(latest.get("last_sent_time") or 0),
                    "record_ts": int(latest.get("record_ts") or 0),
                    "headtime": int(latest.get("headtime") or 0),
                    "avatar_hash": latest.get("avatar_hash") or "",
                }
            )

        sort_keys = {
            "vest": (lambda x: x["vest_count"], True),
            "avatar": (lambda x: x["avatar_count"], True),
            "loyal": (lambda x: x["headtime"] or 10**15, False),
            "veteran": (lambda x: x["join_time"] or 10**12, False),
            "newbie": (lambda x: x["join_time"], True),
            "diver": (lambda x: x["last_sent_time"] or 10**12, False),
            "active": (lambda x: x["last_sent_time"], True),
            "recordTime": (lambda x: x["record_ts"], True),
            "qq": (lambda x: int(x["user_id"]) if x["user_id"].isdigit() else 10**18, False),
        }
        key_fn, rev = sort_keys.get(sort_by, sort_keys["vest"])
        items.sort(key=key_fn, reverse=rev)
        total = len(items)
        start = (page - 1) * page_size
        return jsonify(
            {
                "group_id": gid,
                "total": total,
                "page": page,
                "page_size": page_size,
                "items": items[start : start + page_size],
            }
        )

    async def _api_history(self):
        gid = (request.args.get("group_id") or "").strip()
        uid = (request.args.get("user_id") or "").strip()
        if not gid or not uid:
            return jsonify({"error": "missing group_id or user_id"}), 400
        hist = await asyncio.to_thread(self.db.get_history, gid, uid)
        remarks = await asyncio.to_thread(self.db.get_remarks, gid, uid)
        records = [
            {
                "record_time": r.get("record_time") or "",
                "nickname": r.get("nickname") or "",
                "card": r.get("card") or "",
                "title": r.get("title") or "",
                "role": r.get("role") or "member",
                "level": r.get("level"),
                "avatar_hash": r.get("avatar_hash") or "",
            }
            for r in reversed(hist[-200:])
        ]
        return jsonify(
            {
                "group_id": gid,
                "user_id": uid,
                "records": records,
                "remarks": [str(rm["content"]) for rm in remarks],
            }
        )

    async def _api_search(self):
        q = (request.args.get("q") or "").strip().lower()
        if not q:
            return jsonify({"items": []})
        like = f"%{q}%"
        rows = await self.db.aquery(
            """
            SELECT ir.group_id, ir.user_id, ir.nickname, ir.card, ir.title,
                   ir.avatar_hash, ir.record_time,
                   COALESCE(g.group_name, ir.group_id) AS group_name
            FROM identity_records ir
            LEFT JOIN groups g ON g.group_id = CAST(ir.group_id AS INTEGER)
            WHERE ir.id IN (
                SELECT MAX(id) FROM identity_records GROUP BY group_id, user_id
            ) AND (
                LOWER(ir.user_id) LIKE ? OR LOWER(ir.nickname) LIKE ? OR LOWER(ir.card) LIKE ?
            )
            ORDER BY ir.record_ts DESC LIMIT 50
            """,
            (like, like, like),
        )
        return jsonify({"items": rows})

    async def _api_blacklist(self):
        if request.method == "POST":
            body = await request.get_json(silent=True) or {}
            action = str(body.get("action") or "").strip()
            gid = str(body.get("group_id") or "").strip()
            cur = list(self.cfg.group_blacklist)
            if action == "add" and gid and gid not in cur:
                cur.append(gid)
                self.cfg.save_value("group_blacklist", cur)
            elif action == "remove" and gid in cur:
                cur.remove(gid)
                self.cfg.save_value("group_blacklist", cur)
            return jsonify({"group_blacklist": cur})
        return jsonify(
            {
                "group_blacklist": self.cfg.group_blacklist,
                "user_blacklist": self.cfg.user_blacklist,
                "no_record_groups": self.cfg.no_record_groups,
            }
        )

    async def _api_avatar_data(self):
        avatar_hash = (request.args.get("hash") or "").strip().lower()
        p = self.avatars.path_for_hash(avatar_hash)
        if not p:
            return jsonify({"data_url": DEFAULT_AVATAR_BASE64})
        raw = await asyncio.to_thread(p.read_bytes)
        encoded = base64.b64encode(raw).decode("ascii")
        return jsonify({"data_url": f"data:image/jpeg;base64,{encoded}"})
