"""astrbot_plugin_kh: full port of yhArcadia/kh-plugin (v2.2.9) for AstrBot (aiocqhttp)."""

from __future__ import annotations

import asyncio
import base64
import re
import time
from pathlib import Path
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, StarTools, register

from .core.avatars import AvatarStore
from .core.config import PLUGIN_NAME, PLUGIN_VERSION, KhConfig
from .core.db import KhDatabase
from .core.fulltext import CONSENT_TEXT, FulltextGate
from .core.member_updater import MemberUpdater
from .core.onebot import (
    build_forward_node,
    extract_at_uids,
    extract_qq_from_text,
    extract_raw_plain_text,
    extract_reply_id,
    get_aiocqhttp_bot,
    get_group_info,
    get_group_member_info,
    send_group_forward_msg,
    send_group_msg,
    send_poke,
    send_private_msg,
    set_msg_emoji_like,
)
from .core.policy import (
    can_query_member_stats,
    can_recall_tracked_message,
    get_linked_group_union,
    is_group_allowed_for_record,
    is_group_blacklisted,
    is_leave_notice_enabled,
    is_user_blacklisted,
    should_notify_for_changes,
)
from .core.renderer import KhRenderer
from .core.scheduler import KhScheduler
from .core.tracker import MessageTracker
from .core.web_api import WebApiMixin
from .services.guess_member import GuessMemberService
from .services.help_version import HelpVersionService
from .services.history_renderer import HistoryRenderer
from .services.poke import PokeService
from .services.profile import ProfileService
from .services.ranking import RankingService
from .services.stats_analytics import StatsAnalyticsService, resolve_time_range
from .services.stats_artifacts import StatsArtifactsService
from .services.stats_backfill import BackfillService
from .services.stats_bots import BotRegistry, build_qq_mosaic
from .services.stats_coverage import GapReportService, reconcile_live_sessions
from .services.stats_event import normalize_group_message
from .services.stats_recorder import StatsRecorder
from .services.stats_wordcloud import WordcloudService

_CHANGE_LABELS = {
    "avatar": "头像",
    "nickname": "昵称",
    "card": "群名片",
    "title": "头衔",
    "role": "群权限",
}

_RECALL_EMOJI_ID = "123"  # ☝️
_LOADING_EMOJI_ID = "424"  # spinning/thinking indicator fallback
_DONE_EMOJI_ID = "124"  # OK


def _parse_days_arg(text: str, default_days: int | None = 30) -> int | None:
    if "全部" in text:
        return None
    m = re.search(r"(\d+)\s*天", text)
    if m:
        return max(1, min(730, int(m.group(1))))
    if "本月" in text:
        return 30
    if "一年" in text:
        return 365
    return default_days


@register(
    "astrbot_plugin_kh",
    "konley",
    "群成员历史昵称/群名片/头衔/头像存档（移植自 yhArcadia/kh-plugin）",
    version="1.2.5",
    repo="https://github.com/konley/astrbot_plugin_kh",
)
class KhPlugin(Star, WebApiMixin):
    def __init__(self, context: Context, config: dict | None = None) -> None:
        super().__init__(context)
        plugin_root = Path(__file__).resolve().parent
        data_dir = Path(StarTools.get_data_dir(PLUGIN_NAME))
        self.cfg = KhConfig(config, plugin_root, data_dir)
        self.cfg.ensure_dirs()

        self.db = KhDatabase(self.cfg.db_path)
        self.db.open()

        self.fulltext_gate = FulltextGate(self.cfg)
        self.avatars = AvatarStore(self.cfg, self.db)
        self.renderer = KhRenderer(self.cfg)
        self.tracker = MessageTracker(self.db)
        self.updater = MemberUpdater(self.cfg, self.db, self.avatars)
        self.bots = BotRegistry(self.cfg)

        self.history_renderer = HistoryRenderer(
            self.cfg, self.db, self.avatars, self.renderer
        )
        self.ranking = RankingService(self.cfg, self.db, self.avatars, self.renderer)
        self.profile = ProfileService(self.cfg, self.db, self.avatars, self.renderer)
        self.poke = PokeService(self.cfg, self.db, self.history_renderer, self.tracker)
        self.guess = GuessMemberService(self.cfg, self.db, self.avatars, self.bots)
        self.help_ver = HelpVersionService(self.cfg, self.renderer)

        self.stats_recorder = StatsRecorder(self.cfg, self.db, self.fulltext_gate)
        self.gap_report = GapReportService(self.cfg, self.db, self.renderer)
        self.backfill = BackfillService(
            self.cfg, self.db, self.stats_recorder, self.fulltext_gate
        )
        self.wordcloud = WordcloudService(
            self.cfg,
            self.db,
            self.avatars,
            self.bots,
            self.fulltext_gate,
            self.renderer,
        )
        self.analytics = StatsAnalyticsService(
            self.cfg,
            self.db,
            self.avatars,
            self.bots,
            self.fulltext_gate,
            self.wordcloud,
            self.renderer,
        )
        self.artifacts = StatsArtifactsService(
            self.cfg, self.db, self.avatars, self.fulltext_gate
        )
        self.scheduler = KhScheduler(
            self.context,
            self.cfg,
            self.updater,
            self.avatars,
            self.stats_recorder,
            self.backfill,
        )

        self._monitor_cd: dict[tuple[str, str], float] = {}
        self._bg_tasks: set[asyncio.Task[None]] = set()
        self._register_web_apis()

    async def initialize(self) -> None:
        reconcile_live_sessions(self.db)
        self.scheduler.start()
        logger.info(
            f"[{PLUGIN_NAME}] initialize v{PLUGIN_VERSION} prefix={self.cfg.command_prefix!r} "
            f"blacklist={self.cfg.group_blacklist}"
        )

    async def terminate(self) -> None:
        self.scheduler.stop()
        self.poke.cancel_tasks()
        for t in list(self._bg_tasks):
            t.cancel()
        self._bg_tasks.clear()
        await self.stats_recorder.close()
        await self.avatars.close()
        await self.renderer.close()
        self.db.close()
        logger.info(f"[{PLUGIN_NAME}] terminate complete")

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def _reply_image(
        self,
        bot: Any,
        gid: str,
        png_bytes: bytes,
        *,
        quote_msg_id: Any = None,
        requester_id: str | None = None,
        extra_text: str = "",
    ) -> str | None:
        b64 = base64.b64encode(png_bytes).decode("ascii")
        segs: list[dict[str, Any]] = []
        if quote_msg_id:
            segs.append({"type": "reply", "data": {"id": str(quote_msg_id)}})
        segs.append({"type": "image", "data": {"file": f"base64://{b64}"}})
        if extra_text:
            segs.append({"type": "text", "data": {"text": extra_text}})
        resp = await send_group_msg(bot, gid, segs)
        return self.tracker.record_response(resp, gid, requester_id=requester_id)

    async def _reply_text(
        self,
        bot: Any,
        raw_event: dict[str, Any],
        text: str,
        *,
        private: bool = False,
        track: bool = True,
    ) -> None:
        uid = str(raw_event.get("user_id") or "")
        gid = str(raw_event.get("group_id") or "")
        if private or not gid:
            await send_private_msg(bot, uid, text)
            return
        segs: list[dict[str, Any]] = []
        mid = raw_event.get("message_id")
        if mid:
            segs.append({"type": "reply", "data": {"id": str(mid)}})
        segs.append({"type": "text", "data": {"text": text}})
        resp = await send_group_msg(bot, gid, segs)
        if track:
            self.tracker.record_response(resp, gid, requester_id=uid)

    # ---------- Passive Notice & Message Handling ----------

    @filter.event_message_type(filter.EventMessageType.ALL, priority=50)
    async def on_any_event(self, event: AstrMessageEvent) -> None:
        if event.get_platform_name() != "aiocqhttp":
            return
        raw = getattr(event.message_obj, "raw_message", None)
        if not isinstance(raw, dict):
            return
        bot = get_aiocqhttp_bot(context=self.context, event=event)
        if bot is None:
            return

        post_type = raw.get("post_type")
        if post_type == "notice":
            await self._handle_notice(bot, raw)
            return
        if post_type != "message":
            return

        msg_type = raw.get("message_type")
        gid = str(raw.get("group_id") or "")
        uid = str(raw.get("user_id") or "")
        self_id = str(raw.get("self_id") or "")
        if msg_type == "group" and gid and uid and uid != self_id:
            # 1) Always run passive recording (EVEN in group_blacklist!)
            self.poke.count_group_message(gid, raw.get("message_id"))
            self._spawn(self._passive_record(bot, raw))

            # 2) Check active guess-member quoted reply
            is_admin = event.is_admin()
            if not (is_group_blacklisted(gid, self.cfg) and not is_admin):
                try:
                    handled_guess = await self.guess.handle_reply(bot, raw)
                    if handled_guess:
                        event.stop_event()
                        return
                except Exception as err:
                    logger.debug(f"[{PLUGIN_NAME}] guess reply error: {err}")

                # 3) Check quoted /撤回 on tracked KH message
                plain = extract_raw_plain_text(raw)
                prefix = self.cfg.command_prefix
                if plain in (f"{prefix}撤回", "撤回"):
                    rid = extract_reply_id(raw)
                    if rid and self.tracker.get(rid):
                        await self._handle_quote_recall(bot, raw, rid, is_admin)
                        event.stop_event()
                        return

        # 4) Command dispatch (strictly requires configured prefix, default '/')
        plain_text = extract_raw_plain_text(raw)
        prefix = self.cfg.command_prefix
        if not plain_text.startswith(prefix):
            return
        cmd_body = plain_text[len(prefix) :].strip()
        if not cmd_body:
            return

        is_admin = event.is_admin()
        handled = await self._dispatch_command(bot, raw, cmd_body, is_admin)
        if handled:
            event.stop_event()

    async def _handle_notice(self, bot: Any, raw: dict[str, Any]) -> None:
        notice_type = raw.get("notice_type")
        gid = str(raw.get("group_id") or "")
        self_id = str(raw.get("self_id") or "")
        if notice_type == "group_recall":
            mid = raw.get("message_id")
            if gid.isdigit() and mid is not None:
                self.stats_recorder.recall(int(gid), mid)
            return
        if notice_type == "group_decrease":
            uid = str(raw.get("user_id") or "")
            if not gid or not uid or uid == self_id:
                return
            if not is_leave_notice_enabled(gid, self.cfg):
                return
            self._spawn(self._send_leave_notice(bot, gid, uid))
            return
        if notice_type == "group_msg_emoji_like":
            likes = raw.get("likes") or []
            mid = raw.get("message_id")
            uid = str(raw.get("user_id") or "")
            if not gid or mid is None or not uid or uid == self_id:
                return
            if is_group_blacklisted(gid, self.cfg):
                return
            hit = any(
                str(x.get("emoji_id")) == _RECALL_EMOJI_ID and int(x.get("count") or 0) > 0
                for x in likes
                if isinstance(x, dict)
            )
            if hit:
                tracked = self.tracker.get(mid)
                if tracked:
                    await self._try_recall_with_policy(bot, gid, uid, mid, tracked, is_bot_admin=False)
            return
        if notice_type == "notify" and raw.get("sub_type") == "poke":
            await self.poke.handle_poke(bot, raw)

    async def _passive_record(self, bot: Any, raw: dict[str, Any]) -> None:
        gid = str(raw.get("group_id") or "")
        uid = str(raw.get("user_id") or "")
        # Message stats capture
        try:
            item = normalize_group_message(raw, self.cfg, self.fulltext_gate)
            if item:
                self.stats_recorder.enqueue(item, is_live=True)
        except Exception as err:
            logger.debug(f"[{PLUGIN_NAME}] stats normalize failed: {err}")

        # Identity change monitor with per-(gid, uid) cooldown
        if not is_group_allowed_for_record(gid, self.cfg) or is_user_blacklisted(uid, self.cfg):
            return
        if self.updater.op_lock.locked():
            return
        now = time.monotonic()
        key = (gid, uid)
        if now - self._monitor_cd.get(key, 0.0) < self.cfg.monitor_cd:
            return
        if len(self._monitor_cd) > 50000:
            cutoff = now - self.cfg.monitor_cd
            self._monitor_cd = {k: v for k, v in self._monitor_cd.items() if v > cutoff}
        self._monitor_cd[key] = now

        try:
            live = await get_group_member_info(bot, gid, uid, no_cache=True)
            if not live:
                return
            res = await self.updater.process_member_update(gid, live, bot=bot)
            if not res.get("updated") or res.get("is_new"):
                return
            changes = res.get("changes") or []
            if not should_notify_for_changes(gid, changes, self.cfg):
                return
            history = self.db.get_history(gid, uid)
            if not history:
                return
            ginfo = await get_group_info(bot, gid)
            gname = str((ginfo or {}).get("group_name") or self.db.group_display_name(gid))
            png = await self.history_renderer.render(
                group_id=gid,
                group_name=gname,
                member=live,
                full_history=history,
                render_limit=self.cfg.max_notify_render_length,
            )
            if png:
                labels = "、".join(_CHANGE_LABELS.get(c, c) for c in changes)
                name = live.get("card") or live.get("nickname") or uid
                await self._reply_image(
                    bot,
                    gid,
                    png,
                    extra_text=f"\n检测到 {name}（{uid}）变更了：{labels}",
                )
        except Exception as err:
            logger.debug(f"[{PLUGIN_NAME}] passive monitor error {gid}/{uid}: {err}")

    async def _send_leave_notice(self, bot: Any, gid: str, uid: str) -> None:
        try:
            history = self.db.get_history(gid, uid)
            latest = history[-1] if history else {}
            name = latest.get("card") or latest.get("nickname") or uid
            ginfo = await get_group_info(bot, gid)
            gname = str((ginfo or {}).get("group_name") or self.db.group_display_name(gid))
            text = f"成员 {name}（{uid}）已退出本群。"
            if history:
                png = await self.history_renderer.render(
                    group_id=gid,
                    group_name=gname,
                    member={"user_id": uid, **latest},
                    full_history=history,
                    render_limit=self.cfg.max_notify_render_length,
                )
                if png:
                    await self._reply_image(bot, gid, png, extra_text=f"\n{text}")
                    return
            await send_group_msg(bot, gid, text)
        except Exception as err:
            logger.warning(f"[{PLUGIN_NAME}] leave notice failed {gid}/{uid}: {err}")

    async def _try_recall_with_policy(
        self,
        bot: Any,
        gid: str,
        operator_id: str,
        target_mid: Any,
        tracked: dict[str, Any],
        *,
        is_bot_admin: bool,
    ) -> bool:
        role = ""
        if not is_bot_admin:
            info = await get_group_member_info(bot, gid, operator_id, no_cache=False)
            role = str((info or {}).get("role") or "member")
        if not can_recall_tracked_message(
            self.cfg.recall_policy,
            operator_id,
            tracked.get("requester_id"),
            is_bot_admin,
            role,
        ):
            return False
        ok = await self.tracker.recall(bot, target_mid)
        if not ok:
            await send_poke(bot, gid, operator_id)
        return ok

    async def _handle_quote_recall(
        self, bot: Any, raw: dict[str, Any], target_mid: str, is_admin: bool
    ) -> None:
        gid = str(raw.get("group_id") or "")
        uid = str(raw.get("user_id") or "")
        self_id = str(raw.get("self_id") or "")
        tracked = self.tracker.get(target_mid)
        if not tracked:
            return
        ok = await self._try_recall_with_policy(
            bot, gid, uid, target_mid, tracked, is_bot_admin=is_admin
        )
        if ok and raw.get("message_id"):
            if await self.tracker.is_bot_admin(bot, gid, self_id):
                await self.tracker.recall(bot, raw["message_id"])

    # ---------- Unified '/' Command Router ----------

    async def _dispatch_command(
        self, bot: Any, raw: dict[str, Any], body: str, is_admin: bool
    ) -> bool:
        gid = str(raw.get("group_id") or "")
        uid = str(raw.get("user_id") or "")
        is_group = bool(gid) and raw.get("message_type") == "group"

        # Determine if body matches any KH command BEFORE enforcing blacklist
        # (so we never swallow unrelated commands like /help or /status from AstrBot).
        if not self._looks_like_kh_command(body):
            return False

        # Group blacklist gate: silent-record & admin-only!
        if is_group and is_group_blacklisted(gid, self.cfg) and not is_admin:
            logger.debug(
                f"[{PLUGIN_NAME}] ignored cmd={body[:20]!r} in blacklisted gid={gid} user={uid}"
            )
            return True

        logger.info(
            f"[{PLUGIN_NAME}] cmd={body[:32]!r} gid={gid or 'DM'} uid={uid} admin={is_admin}"
        )
        try:
            return await self._run_command(bot, raw, body, is_group, is_admin)
        except Exception as err:
            logger.exception(f"[{PLUGIN_NAME}] command failed cmd={body[:32]!r}: {err}")
            await self._reply_text(bot, raw, f"执行出错：{err}")
            return True

    @staticmethod
    def _looks_like_kh_command(body: str) -> bool:
        patterns = (
            r"^(?:kh|KH)(?:\s|$)",
            r"^(?:开(?:合|盒)|你谁|他是谁|你是？|你是什么猫猫|nssmmm)(?:\s|$)",
            r"^(?:换头|马甲|专一|潜水|活跃|冒泡|加群)大王(?:\s|$)",
            r"^(?:老|小)资历(?:\s|$)",
            r"^最亲群友(?:\s|$)",
            r"^(?:最老|最短|最新|最小|最年轻|最长)(?:QQ|qq)(?:\s|$)",
            r"^查询?信息(?:\s|$|\d)",
            r"^(?:查看头像|头像(?:时间|时长)|(?:我|他|她)的头像)(?:\s|$)",
            r"^历史头像(?:\s|$)",
            r"^猜群友$",
            r"^(?:静默)?更新(?:群员)?信息$",
            r"^删除记录[\d,，]+",
            r"^(?:添加|设置)备注(?:\s|$)",
            r"^删除备注(?:\s|$|\d)",
            r"^(?:发言统计群|群发言统计|发言统计|kh发言)(?:\s|$)",
            r"^(?:作息|熬夜|早起|养生)榜(?:\s|$)",
            r"^(?:群关系网|群关系图|关系网|关系图)(?:\s|$)",
            r"^(?:kh)?(?:添加人机|加入人机|人机添加|移除人机|人机移除|查看人机|人机列表)(?:\s|$)",
            r"^(?:kh)?空洞(?:\s|$|\d)",
            r"^(?:kh)?(?:词云排除词|词云专有词)(?:\s|$)",
            r"^(?:群词云|词云群|词云)(?:\s|$)",
            r"^kh(?:补录|强制补录)(?:\s*\d+天)?$",
            r"^kh(?:帮助|版本|统计|闲置头像|清理闲置(?:头像)?|备份|清理过期统计|清空正文|导出发言|拉黑群|解除拉黑群|黑名单群)(?:\s|$)",
        )
        return any(re.match(p, body, flags=re.IGNORECASE if "QQ" in p else 0) for p in patterns)

    async def _run_command(
        self, bot: Any, raw: dict[str, Any], body: str, is_group: bool, is_admin: bool
    ) -> bool:
        gid = str(raw.get("group_id") or "")
        uid = str(raw.get("user_id") or "")
        mid = raw.get("message_id")
        ats = extract_at_uids(raw, exclude_self=True)

        # ---- Help & Version ----
        if re.match(r"^kh帮助$", body):
            png = await self.help_ver.render_help()
            if is_group:
                await self._reply_image(bot, gid, png, quote_msg_id=mid, requester_id=uid)
            else:
                await self._reply_text(bot, raw, "请在群聊查看完整图片帮助，或访问 AstrBot WebUI 插件管理页。")
            return True
        if re.match(r"^kh版本$", body):
            png = await self.help_ver.render_version()
            if is_group:
                await self._reply_image(bot, gid, png, quote_msg_id=mid, requester_id=uid)
            else:
                await self._reply_text(bot, raw, f"astrbot_plugin_kh v{PLUGIN_VERSION}（基于 yhArcadia/kh-plugin）")
            return True

        # ---- Blacklist runtime management (Admin) ----
        if re.match(r"^kh(?:拉黑群|解除拉黑群|黑名单群)(?:\s|$)", body):
            if not is_admin:
                await self._reply_text(bot, raw, "仅 Bot 管理员可管理群黑名单。")
                return True
            if body.startswith("kh黑名单群"):
                bl = self.cfg.group_blacklist
                msg = "当前群黑名单（静默记录，仅管理员可触发）：\n" + ("\n".join(f"• {g}" for g in bl) if bl else "（空）")
                await self._reply_text(bot, raw, msg)
                return True
            q_ids = extract_qq_from_text(body)
            target_gid = q_ids[0] if q_ids else gid
            if not target_gid:
                await self._reply_text(bot, raw, "请提供群号或在群聊内使用。")
                return True
            cur = list(self.cfg.group_blacklist)
            if body.startswith("kh拉黑群"):
                if target_gid in cur:
                    await self._reply_text(bot, raw, f"群 {target_gid} 已在黑名单中。")
                else:
                    cur.append(target_gid)
                    self.cfg.save_value("group_blacklist", cur)
                    await self._reply_text(
                        bot, raw, f"已将群 {target_gid} 加入黑名单（仍会静默记录，不主动推送，仅管理员可触发）。"
                    )
            else:
                if target_gid not in cur:
                    await self._reply_text(bot, raw, f"群 {target_gid} 不在黑名单中。")
                else:
                    cur.remove(target_gid)
                    self.cfg.save_value("group_blacklist", cur)
                    await self._reply_text(bot, raw, f"已将群 {target_gid} 移出黑名单。")
            return True

        # ---- Admin ops (group or DM) ----
        if re.match(r"^kh统计$", body):
            if not is_admin:
                return True
            text = self.artifacts.build_statistics_text(mask=is_group)
            await self._reply_text(bot, raw, text)
            return True

        if re.match(r"^kh闲置头像$", body):
            if not is_admin:
                return True
            info = await asyncio.to_thread(self.avatars.list_orphans)
            mb = info["total_bytes"] / (1024 * 1024)
            await self._reply_text(bot, raw, f"闲置归档头像共 {info['count']} 张，占用 {mb:.2f} MB。")
            return True

        if re.match(r"^kh清理闲置(?:头像)?$", body):
            if not is_admin:
                return True
            res = await asyncio.to_thread(self.avatars.clean_orphans)
            mb = res["freed_bytes"] / (1024 * 1024)
            await self._reply_text(
                bot,
                raw,
                f"清理完成：删除 {res['deleted']} 张（释放 {mb:.2f} MB），恢复 {res['restored']} 张仍在引用头像。",
            )
            return True

        if re.match(r"^kh备份$", body):
            if not is_admin:
                return True
            await self._reply_text(bot, raw, "正在创建统计库与头像备份，请稍候…", private=is_group)
            path = await self.artifacts.create_backup()
            await self._reply_text(bot, raw, f"备份已生成：{path}", private=is_group)
            return True

        if re.match(r"^kh清理过期统计$", body):
            if not is_admin:
                return True
            res = await asyncio.to_thread(self.stats_recorder.run_daily_cleanup)
            await self._reply_text(
                bot,
                raw,
                f"清理完成：过期指标 {res['deleted_messages']} 条，过期正文 {res['deleted_texts']} 条。",
            )
            return True

        if re.match(r"^kh清空正文(?:\s|$)", body):
            if not is_admin:
                return True
            if self.cfg.message_stats_retain_text:
                await self._reply_text(bot, raw, "请先在配置中关闭 message_stats_retain_text，再执行清空。", private=is_group)
                return True
            if "确认" not in body:
                await self._reply_text(
                    bot, raw, f"此操作将清空全部已保存的消息正文（不影响发言指标）。请发送 {self.cfg.command_prefix}kh清空正文 确认 执行。", private=is_group
                )
                return True
            n = await self.artifacts.purge_text()
            await self._reply_text(bot, raw, f"已清空 {n} 条消息正文。", private=is_group)
            return True

        if re.match(r"^kh导出发言(?:\s|$)", body):
            if not is_admin:
                return True
            fmt = "json" if "json" in body.lower() else "csv"
            out = await self.artifacts.export_messages(fmt=fmt)
            await self._reply_text(bot, raw, f"导出完成：{out}", private=is_group)
            return True

        # ---- Bot registry management ----
        if re.match(r"^(?:kh)?(?:添加人机|加入人机|人机添加)(?:\s|$)", body):
            if not is_admin:
                return True
            targets = ats + [q for q in extract_qq_from_text(body) if q not in ats]
            added = [t for t in targets if self.bots.add(t, added_by=uid)]
            await self._reply_text(
                bot, raw, f"已添加人机：{', '.join(added)}" if added else "未添加新账号（请 @或填写 QQ 号）。"
            )
            return True

        if re.match(r"^(?:kh)?(?:移除人机|人机移除)(?:\s|$)", body):
            if not is_admin:
                return True
            targets = ats + [q for q in extract_qq_from_text(body) if q not in ats]
            removed = [t for t in targets if self.bots.remove(t)]
            await self._reply_text(
                bot, raw, f"已移除人机：{', '.join(removed)}" if removed else "未找到可移除的账号。"
            )
            return True

        if re.match(r"^(?:kh)?(?:查看人机|人机列表)$", body):
            manual = self.bots.list_manual()
            if not is_group:
                txt = "手动人机名单：\n" + ("\n".join(f"• {b['id']} ({b.get('name','')})" for b in manual) or "（空）")
                await self._reply_text(bot, raw, txt)
                return True
            names = self.db.member_names(gid)
            bot_rows = []
            for idx, b in enumerate(manual, start=1):
                bid = str(b["id"])
                in_group = bid in names
                av, _ = await self.avatars.get_member_thumb_with_color(gid if in_group else None, bid)
                bot_rows.append(
                    {
                        "index": idx,
                        "id": bid,
                        "displayId": bid if in_group else "不在本群",
                        "name": names.get(bid) or b.get("name") or bid,
                        "initial": (names.get(bid) or bid)[:1],
                        "avatar": av,
                        "masked": not in_group,
                        "mosaic": build_qq_mosaic(bid) if not in_group else None,
                        "added": time.strftime("%Y-%m-%d", time.localtime(int(b.get("addedAt") or time.time()))),
                    }
                )
            png = await self.renderer.screenshot(
                "bots.html",
                {
                    "bots": bot_rows,
                    "total": len(bot_rows),
                    "bodyScale": self.renderer.body_scale(min(115, self.cfg.render_scale)),
                    "footer": f"astrbot_plugin_kh v{PLUGIN_VERSION} · 基于 yhArcadia/kh-plugin",
                },
            )
            await self._reply_image(bot, gid, png, quote_msg_id=mid, requester_id=uid)
            return True

        # ---- Wordcloud custom dicts ----
        m_dict = re.match(r"^(?:kh)?(词云排除词|词云专有词)(?:\s+(.*))?$", body)
        if m_dict:
            kind = "stopWords" if m_dict.group(1) == "词云排除词" else "customWords"
            rest = (m_dict.group(2) or "").strip()
            if not rest:
                d = self.wordcloud.get_dict()[kind]
                label = "排除词" if kind == "stopWords" else "专有词"
                await self._reply_text(
                    bot, raw, f"当前词云{label}（{len(d)}/500）：" + ("、".join(d) if d else "（空）")
                )
                return True
            if not is_admin:
                await self._reply_text(bot, raw, "仅 Bot 管理员可修改词云词典。")
                return True
            parts = rest.split()
            act = parts[0]
            words = parts[1:]
            if act in ("添加", "add") and words:
                changed, skipped = self.wordcloud.update_dict(kind, "add", words)
                await self._reply_text(
                    bot, raw, f"已添加：{changed}；跳过：{skipped}"
                )
            elif act in ("删除", "移除", "del") and words:
                changed, _ = self.wordcloud.update_dict(kind, "del", words)
                await self._reply_text(bot, raw, f"已删除：{changed or '无匹配词'}")
            else:
                await self._reply_text(bot, raw, f"用法：{self.cfg.command_prefix}{m_dict.group(1)} 添加/删除 词1 词2")
            return True

        # ---- Group-only commands below ----
        if not is_group:
            await self._reply_text(bot, raw, "该指令仅支持在群聊中使用。")
            return True

        # ---- Profile / Avatar ----
        if re.match(r"^查询?信息(?:\s|$|\d)", body):
            q_ids = extract_qq_from_text(body)
            target = ats[0] if ats else (q_ids[0] if q_ids else uid)
            txt = await self.profile.query_user_info_text(bot, target)
            await self._reply_text(bot, raw, txt)
            return True

        if re.match(r"^(?:查看头像|头像(?:时间|时长)|(?:我|他|她)的头像)(?:\s|$)", body):
            target = ats[0] if ats else uid
            png, err = await self.profile.render_avatar_duration(
                bot=bot,
                group_id=gid,
                target_uid=target,
                display_title="头像时长查询" if "时" in body else "查看头像",
            )
            if png:
                await self._reply_image(bot, gid, png, quote_msg_id=mid, requester_id=uid)
            else:
                await self._reply_text(bot, raw, err or "查询失败。")
            return True

        if re.match(r"^历史头像(?:\s|$)", body):
            if not ats:
                await self._reply_text(bot, raw, f"请 @ 要查看历史头像的群友，例如：{self.cfg.command_prefix}历史头像 @某人")
                return True
            target = ats[0]
            nodes = self.profile.build_history_avatar_nodes(gid, target, str(raw.get("self_id") or uid))
            if not nodes:
                await self._reply_text(bot, raw, "未找到该群友的历史头像文件。")
                return True
            await send_group_forward_msg(bot, gid, nodes)
            return True

        # ---- Manual Group Update ----
        m_upd = re.match(r"^(静默)?更新(?:群员)?信息$", body)
        if m_upd:
            if not is_admin:
                return True
            silent = bool(m_upd.group(1))
            if silent and mid:
                await set_msg_emoji_like(bot, mid, _LOADING_EMOJI_ID)
            elif not silent:
                await self._reply_text(bot, raw, "正在拉取本群全员最新信息，请稍候…")
            res = await self.updater.update_group_members(bot, gid, manual=True)
            if silent and mid:
                await set_msg_emoji_like(bot, mid, _DONE_EMOJI_ID)
            elif not silent:
                if res.get("busy"):
                    await self._reply_text(bot, raw, f"当前有其他维护任务正在运行：{res.get('op')}")
                else:
                    await self._reply_text(
                        bot,
                        raw,
                        f"更新完成：共 {res['total']} 人，新增 {res['new']} 人，变更 {res['updated']} 人，跳过 {res['skipped']} 人，失败 {res['failed']} 人。",
                    )
            return True

        # ---- Record Delete & Remarks ----
        m_del = re.match(r"^删除记录([\d,，]+)", body)
        if m_del:
            if not is_admin:
                return True
            if not ats:
                await self._reply_text(bot, raw, f"请 @ 目标群友，例如：{self.cfg.command_prefix}删除记录1,2 @某人")
                return True
            idxs = [int(x) for x in re.split(r"[,，]", m_del.group(1)) if x.isdigit()]
            deleted, invalid = self.db.delete_records_by_indices(gid, ats[0], idxs)
            msg = f"已删除记录：{deleted}" if deleted else "未删除任何记录。"
            if invalid:
                msg += f" 无效编号：{invalid}"
            await self._reply_text(bot, raw, msg)
            return True

        m_rmk = re.match(r"^(?:添加|设置)备注(?:\s+(.*))?$", body)
        if m_rmk:
            if not is_admin:
                return True
            if not ats:
                await self._reply_text(bot, raw, f"请 @ 目标群友，例如：{self.cfg.command_prefix}添加备注 文案 @某人")
                return True
            content = (m_rmk.group(1) or "").strip()
            if not content:
                await self._reply_text(bot, raw, "备注内容不能为空。")
                return True
            self.db.add_remark(gid, ats[0], content)
            await self._reply_text(bot, raw, f"已为 {ats[0]} 添加备注：{content}")
            return True

        m_drmk = re.match(r"^删除备注(?:\s+(.*))?$", body)
        if m_drmk:
            if not is_admin:
                return True
            if not ats:
                await self._reply_text(bot, raw, f"请 @ 目标群友，例如：{self.cfg.command_prefix}删除备注1 @某人")
                return True
            arg = (m_drmk.group(1) or "").strip()
            if arg == "全部":
                n = self.db.clear_remarks(gid, ats[0])
                await self._reply_text(bot, raw, f"已清空 {ats[0]} 的全部备注（{n} 条）。")
            elif arg.isdigit():
                ok = self.db.delete_remark_by_index(gid, ats[0], int(arg))
                await self._reply_text(bot, raw, "已删除指定备注。" if ok else "备注编号无效。")
            else:
                await self._reply_text(
                    bot, raw, f"请指定编号（如 {self.cfg.command_prefix}删除备注 1 @某人），或显式输入「全部」清空。"
                )
            return True

        # ---- Entertainment: Guess Member ----
        if body == "猜群友":
            ok, err = await self.guess.start_game(bot, gid, self_id=str(raw.get("self_id") or ""))
            if not ok and err:
                await self._reply_text(bot, raw, err)
            return True

        # ---- Rankings ----
        rank_type = self._match_rank_type(body)
        if rank_type:
            cd_rem = self.ranking.check_cooldown(gid, is_admin=is_admin)
            if cd_rem > 0:
                await self._reply_text(bot, raw, f"排行榜冷却中，请 {cd_rem:.0f} 秒后再试。")
                return True
            ginfo = await get_group_info(bot, gid)
            gname = str((ginfo or {}).get("group_name") or self.db.group_display_name(gid))
            png, err = await self.ranking.render_rank(
                bot=bot,
                group_id=gid,
                group_name=gname,
                rank_type=rank_type,
                sender_id=uid,
                promote_uids=ats if ats else None,
            )
            if png:
                await self._reply_image(bot, gid, png, quote_msg_id=mid, requester_id=uid)
            else:
                await self._reply_text(bot, raw, err or "生成排行榜失败。")
            return True

        # ---- Identity Query (kh vs KH) ----
        is_kh_upper = bool(re.match(r"^KH(?:\s|$)", body))
        if is_kh_upper or re.match(
            r"^(?:kh|开(?:合|盒)|你谁|他是谁|你是？|你是什么猫猫|nssmmm)(?:\s|$)",
            body,
        ):
            target = ats[0] if ats else uid
            if not ats and not re.match(r"^(?:kh|KH|开(?:合|盒))$", body.strip()):
                await self._reply_text(bot, raw, f"请 @ 要查询的群友，例如：{self.cfg.command_prefix}开合 @某人")
                return True
            await self._handle_identity_query(bot, raw, gid, uid, target, is_kh_upper)
            return True

        # ---- Message Stats / Rhythm / Relations / Backfill / Gaps / Wordcloud ----
        if not gid.isdigit():
            return True
        gid_int = int(gid)
        ginfo = await get_group_info(bot, gid)
        gname = str((ginfo or {}).get("group_name") or self.db.group_display_name(gid))

        if re.match(r"^(?:发言统计群|群发言统计)(?:\s|$)", body):
            days = _parse_days_arg(body, 30)
            png, err = await self.analytics.render_group_stats(gid_int, gname, days=days)
            if png:
                await self._reply_image(bot, gid, png, quote_msg_id=mid, requester_id=uid)
            else:
                await self._reply_text(bot, raw, err or "无统计数据。")
            return True

        if re.match(r"^(?:发言统计|kh发言)(?:\s|$)", body):
            target = ats[0] if ats else uid
            sender_info = await get_group_member_info(bot, gid, uid, no_cache=False)
            if not can_query_member_stats(
                uid, target, is_admin, (sender_info or {}).get("role", ""), self.cfg.message_stats_others_detail
            ):
                await self._reply_text(bot, raw, "当前权限配置不允许查看他人发言统计。")
                return True
            days = _parse_days_arg(body, 30)
            png, err = await self.analytics.render_member_stats(gid_int, gname, int(target), days=days)
            if png:
                await self._reply_image(bot, gid, png, quote_msg_id=mid, requester_id=uid)
            else:
                await self._reply_text(bot, raw, err or "无统计数据。")
            return True

        m_rhy = re.match(r"^(作息|熬夜|早起|养生)榜(?:\s|$)", body)
        if m_rhy:
            focus_map = {"作息": "all", "熬夜": "night", "早起": "early", "养生": "health"}
            days = _parse_days_arg(body, 30) or 30
            png, err = await self.analytics.render_rhythm_board(
                gid_int, gname, days=days, focus=focus_map[m_rhy.group(1)]
            )
            if png:
                await self._reply_image(bot, gid, png, quote_msg_id=mid, requester_id=uid)
            else:
                await self._reply_text(bot, raw, err or "无作息榜数据。")
            return True

        if re.match(r"^(?:群关系网|群关系图)(?:\s|$)", body):
            days = _parse_days_arg(body, 30)
            m_n = re.search(r"\s(\d{1,2})\b", re.sub(r"\d+天", "", body))
            limit = int(m_n.group(1)) if m_n else self.cfg.message_stats_relation_members
            png, err = await self.analytics.render_relation_graph(
                gid_int, gname, days=days, limit=limit
            )
            if png:
                await self._reply_image(bot, gid, png, quote_msg_id=mid, requester_id=uid)
            else:
                await self._reply_text(bot, raw, err or "无关系网数据。")
            return True

        if re.match(r"^(?:关系网|关系图)(?:\s|$)", body):
            focus = ats[:3] if ats else [uid]
            sender_info = await get_group_member_info(bot, gid, uid, no_cache=False)
            for t in focus:
                if not can_query_member_stats(
                    uid, t, is_admin, (sender_info or {}).get("role", ""), self.cfg.message_stats_others_detail
                ):
                    await self._reply_text(bot, raw, "当前权限配置不允许查看他人关系图。")
                    return True
            days = _parse_days_arg(body, 30)
            png, err = await self.analytics.render_relation_graph(
                gid_int, gname, days=days, limit=self.cfg.message_stats_relation_members, focus_ids=[int(x) for x in focus if x.isdigit()]
            )
            if png:
                await self._reply_image(bot, gid, png, quote_msg_id=mid, requester_id=uid)
            else:
                await self._reply_text(bot, raw, err or "无关系网数据。")
            return True

        if re.match(r"^(?:kh)?空洞(?:\s|$|\d)", body):
            days = _parse_days_arg(body, 3)
            m_n = re.search(r"(\d+)", body)
            if days == 3 and m_n:
                days = int(m_n.group(1))
            png = await self.gap_report.render_gaps(gid_int, gname, days=days or 3)
            await self._reply_image(bot, gid, png, quote_msg_id=mid, requester_id=uid)
            return True

        m_bf = re.match(r"^kh(强制)?补录(?:\s*(\d+)天)?$", body)
        if m_bf:
            if not is_admin:
                return True
            force = bool(m_bf.group(1))
            days = int(m_bf.group(2) or 30)
            await self._reply_text(bot, raw, f"开始{'强制' if force else ''}补录最近 {days} 天消息指标（低速防风控，每页间隔 60-65s）…")
            res = await self.backfill.backfill_group(bot, gid_int, days=days, force=force)
            if res.get("ok"):
                extra = f"，最早到 {time.strftime('%Y-%m-%d %H:%M', time.localtime(res['oldest_at']))}" if res.get("oldest_at") else ""
                note = f" {res['note']}" if res.get("note") else ""
                await self._reply_text(
                    bot,
                    raw,
                    f"补录结束：抓取 {res['pages']} 页，处理 {res['messages']} 条（新增 {res.get('inserted', 0)} 条）{extra}。{note}",
                )
            else:
                await self._reply_text(
                    bot,
                    raw,
                    f"补录中止：{res.get('error')}（已处理 {res.get('messages', 0)} 条，新增 {res.get('inserted', 0)} 条）",
                )
            return True

        if re.match(r"^(?:群词云|词云群|词云)(?:\s|$)", body):
            if not self.fulltext_gate.can_wordcloud(gid):
                await self._reply_text(
                    bot,
                    raw,
                    "词云功能默认关闭（需主人显式授权）：\n"
                    f"1. 在 {self.cfg.fulltext_path}（UTF-8 无 BOM）写入承诺文案：\n{CONSENT_TEXT}\n"
                    "2. 在插件配置中开启 message_stats_retain_text=true 并重载插件。",
                )
                return True
            days = _parse_days_arg(body, 30)
            start_ts, end_ts, range_label, _, _, _ = resolve_time_range(days)
            is_group_wc = body.startswith(("群词云", "词云群"))
            # Detect optional keyword query: `/词云 [30天] 某词`
            stripped = re.sub(r"^(?:群词云|词云群|词云)", "", body).strip()
            stripped = re.sub(r"\d+\s*天|全部|本月|一年", "", stripped).strip()
            rank_limit = self.cfg.wordcloud_rank_limit
            m_lim = re.match(r"^(\d{1,3})\s*(.*)$", stripped)
            if m_lim:
                rank_limit = max(1, min(100, int(m_lim.group(1))))
                stripped = m_lim.group(2).strip()
            # Filter out bare @ mentions
            keyword = re.sub(r"@\S+", "", stripped).strip()

            if not is_group_wc and not ats and keyword:
                png, err = await self.wordcloud.render_keyword_rank(
                    group_id=gid_int,
                    group_name=gname,
                    keyword=keyword,
                    start_ts=start_ts,
                    end_ts=end_ts,
                    range_label=range_label,
                    rank_limit=rank_limit,
                )
            else:
                target_uid = None if is_group_wc else int(ats[0] if ats else uid)
                if target_uid is not None:
                    sender_info = await get_group_member_info(bot, gid, uid, no_cache=False)
                    if not can_query_member_stats(
                        uid, target_uid, is_admin, (sender_info or {}).get("role", ""), self.cfg.message_stats_others_detail
                    ):
                        await self._reply_text(bot, raw, "当前权限配置不允许查看他人词云。")
                        return True
                mname = self.db.member_names(gid_int).get(str(target_uid), str(target_uid)) if target_uid else ""
                png, err = await self.wordcloud.render_wordcloud(
                    group_id=gid_int,
                    group_name=gname,
                    start_ts=start_ts,
                    end_ts=end_ts,
                    range_label=range_label,
                    user_id=target_uid,
                    member_name=mname,
                    rank_limit=rank_limit,
                )
            if png:
                await self._reply_image(bot, gid, png, quote_msg_id=mid, requester_id=uid)
            else:
                await self._reply_text(bot, raw, err or "无法生成词云。")
            return True

        return False

    @staticmethod
    def _match_rank_type(body: str) -> str | None:
        m = {
            "换头大王": "avatar",
            "马甲大王": "vest",
            "专一大王": "loyal",
            "潜水大王": "diver",
            "活跃大王": "active",
            "冒泡大王": "active",
            "加群大王": "join",
            "最亲群友": "intimate",
            "老资历": "veteran",
            "小资历": "newbie",
        }
        head = body.split()[0]
        if head in m:
            return m[head]
        if re.match(r"^(?:最老|最短|最小)(?:QQ|qq)$", head):
            return "qq_asc"
        if re.match(r"^(?:最新|最长|最年轻)(?:QQ|qq)$", head):
            return "qq_desc"
        return None

    async def _handle_identity_query(
        self,
        bot: Any,
        raw: dict[str, Any],
        gid: str,
        inquirer_uid: str,
        target_uid: str,
        is_kh_upper: bool,
    ) -> None:
        mid = raw.get("message_id")
        self_id = str(raw.get("self_id") or inquirer_uid)
        live = await get_group_member_info(bot, gid, target_uid, no_cache=True)
        if live and is_group_allowed_for_record(gid, self.cfg) and not is_user_blacklisted(target_uid, self.cfg):
            await self.updater.process_member_update(gid, live, bot=bot)
        history = self.db.get_history(gid, target_uid)
        if not history:
            await self._reply_text(bot, raw, f"暂未记录 {target_uid} 在本群的历史身份。")
            return
        ginfo = await get_group_info(bot, gid)
        gname = str((ginfo or {}).get("group_name") or self.db.group_display_name(gid))
        linked = get_linked_group_union(gid, self.cfg)
        common_groups = 1
        for lgid in linked:
            if lgid == gid:
                continue
            if self.db.has_member_history(lgid, target_uid) and (
                inquirer_uid == target_uid or self.db.has_member_history(lgid, inquirer_uid)
            ):
                common_groups += 1

        if not is_kh_upper:
            png = await self.history_renderer.render(
                group_id=gid,
                group_name=gname,
                member=live or {"user_id": target_uid, **history[-1]},
                full_history=history,
                render_limit=self.cfg.max_render_length,
                common_group_count=common_groups if inquirer_uid != target_uid else 1,
            )
            if png:
                await self._reply_image(bot, gid, png, quote_msg_id=mid, requester_id=inquirer_uid)
            return

        # Uppercase KH: full history across all common linked groups + stats & relation graph
        nodes: list[dict[str, Any]] = []
        target_gids = [gid] + [
            lgid
            for lgid in linked
            if lgid != gid
            and self.db.has_member_history(lgid, target_uid)
            and (inquirer_uid == target_uid or self.db.has_member_history(lgid, inquirer_uid))
        ]
        for lgid in target_gids:
            lh = self.db.get_history(lgid, target_uid)
            if not lh:
                continue
            lginfo = await get_group_info(bot, lgid)
            lgname = str((lginfo or {}).get("group_name") or self.db.group_display_name(lgid))
            lm = live if lgid == gid and live else {"user_id": target_uid, **lh[-1]}
            png = await self.history_renderer.render(
                group_id=lgid,
                group_name=lgname,
                member=lm,
                full_history=lh,
                render_limit=0,
            )
            if png:
                b64 = base64.b64encode(png).decode("ascii")
                nodes.append(
                    build_forward_node(
                        name=f"{lgname}（{len(lh)} 条）",
                        uin=self_id,
                        content=[{"type": "image", "data": {"file": f"base64://{b64}"}}],
                    )
                )
        if gid.isdigit() and target_uid.isdigit():
            st_png, _ = await self.analytics.render_member_stats(int(gid), gname, int(target_uid), days=30)
            if st_png:
                nodes.append(
                    build_forward_node(
                        name="近30天发言统计",
                        uin=self_id,
                        content=[{"type": "image", "data": {"file": "base64://" + base64.b64encode(st_png).decode("ascii")}}],
                    )
                )
            rel_png, _ = await self.analytics.render_relation_graph(
                int(gid), gname, days=30, limit=self.cfg.message_stats_relation_members, focus_ids=[int(target_uid)]
            )
            if rel_png:
                nodes.append(
                    build_forward_node(
                        name="近30天关系图",
                        uin=self_id,
                        content=[{"type": "image", "data": {"file": "base64://" + base64.b64encode(rel_png).decode("ascii")}}],
                    )
                )
        if len(nodes) == 1:
            content = nodes[0]["data"]["content"]
            resp = await send_group_msg(bot, gid, content)
            self.tracker.record_response(resp, gid, requester_id=inquirer_uid)
        elif nodes:
            await send_group_forward_msg(bot, gid, nodes)
