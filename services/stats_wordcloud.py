"""Wordcloud tokenization (jieba), custom dict management, and card rendering."""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections import Counter
from typing import Any

import jieba
from ..core.avatars import AvatarStore
from ..core.config import PLUGIN_VERSION, KhConfig
from ..core.db import KhDatabase
from ..core.fulltext import FulltextGate
from ..core.renderer import KhRenderer

from .stats_bots import BotRegistry

MAX_TEXTS = 80000
DICT_LIMIT = 500
_CACHE_TTL = 1200.0
_CACHE_MAX = 200

EXTRA_WORDS = (
    "原神", "崩铁", "绝区零", "鸣潮", "明日方舟", "抽卡", "歪了", "保底", "欧皇",
    "非酋", "破防", "难绷", "典中典", "抽象", "牛逼", "卧槽", "离谱", "笑死",
    "太好了", "疯狂星期四", "加班", "摸鱼", "摆烂", "内卷", "开黑", "上分",
    "掉分", "大佬", "萌新", "群主", "管理员", "机器人", "表情包", "撤回",
    "好家伙", "不是吧", "真的假的", "怎么说", "晚安", "早安", "午安",
)

STOP_WORDS = {
    "的", "了", "在", "是", "我", "有", "和", "就", "不", "人", "都", "一", "一个",
    "上", "也", "很", "到", "说", "要", "去", "你", "会", "着", "没有", "看", "好",
    "自己", "这", "那", "啊", "吧", "呢", "吗", "嘛", "哦", "噢", "嗯", "唉", "哇",
    "呀", "哈", "哈哈", "哈哈哈", "哈哈哈哈", "就是", "还是", "或者", "但是", "然后",
    "因为", "所以", "如果", "虽然", "不过", "可能", "应该", "觉得", "感觉", "知道",
    "什么", "怎么", "为什么", "这样", "那样", "这个", "那个", "这些", "那些", "他们",
    "我们", "你们", "它们", "一下", "一点", "一些", "出来", "起来", "进来", "进去",
    "过来", "过去", "时候", "现在", "今天", "明天", "昨天", "已经", "真的", "不是",
    "可以", "不能", "不会", "不用", "不要", "这么", "那么", "还有", "只有", "只是",
    "而且", "于是", "反正", "其实", "居然", "突然", "稍微", "好像", "确实", "非常",
    "比较", "一直", "正在", "刚刚", "刚才", "原来", "估计", "大约", "似乎", "应该",
    "http", "https", "www", "com", "cn", "html", "jpg", "jpeg", "png", "gif", "mp4",
}

BAD_CHARS = set("的了是吗呢吧啊嘛哦嗯哈呀啦喔呗诶的得地着过把被给让对向从到在就都也还又")
_CLEAN_RE = re.compile(r"https?://\S+|\[CQ:[^\]]+\]|[\x00-\x1f]")
_CJK_RE = re.compile(r"^[\u4e00-\u9fff]{2,8}$")
_ASCII_RE = re.compile(r"^[A-Za-z][A-Za-z0-9]{1,11}$")
_DICT_WORD_RE = re.compile(r"^[\u4e00-\u9fffA-Za-z0-9_]+$")


def clean_message_text(text: str) -> str:
    return _CLEAN_RE.sub(" ", text or "").strip()


class WordcloudService:
    def __init__(
        self,
        cfg: KhConfig,
        db: KhDatabase,
        avatars: AvatarStore,
        bots: BotRegistry,
        fulltext_gate: FulltextGate,
        renderer: KhRenderer,
    ) -> None:
        self.cfg = cfg
        self.db = db
        self.avatars = avatars
        self.bots = bots
        self.fulltext_gate = fulltext_gate
        self.renderer = renderer
        self._dict_mtime = -1.0
        self._dict_data: dict[str, list[str]] = {"stopWords": [], "customWords": []}
        self._cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._tokenizer_sig = ""
        self._tok: jieba.Tokenizer | None = None

    def _load_dict(self) -> dict[str, list[str]]:
        p = self.cfg.wordcloud_dict_path
        if not p.is_file():
            return self._dict_data
        try:
            st = p.stat()
            if st.st_mtime == self._dict_mtime:
                return self._dict_data
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self._dict_data = {
                    "stopWords": [str(w) for w in raw.get("stopWords", []) if w],
                    "customWords": [str(w) for w in raw.get("customWords", []) if w],
                }
                self._dict_mtime = st.st_mtime
        except Exception:
            pass
        return self._dict_data

    def _save_dict(self, data: dict[str, list[str]]) -> None:
        p = self.cfg.wordcloud_dict_path
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(f".tmp.{os.getpid()}")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, p)
        self._dict_data = data
        try:
            self._dict_mtime = p.stat().st_mtime
        except OSError:
            self._dict_mtime = -1.0
        self._cache.clear()

    def dict_signature(self) -> str:
        d = self._load_dict()
        raw = json.dumps(d, sort_keys=True, ensure_ascii=False)
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]

    def get_dict(self) -> dict[str, list[str]]:
        d = self._load_dict()
        return {"stopWords": list(d["stopWords"]), "customWords": list(d["customWords"])}

    def update_dict(
        self, kind: str, action: str, words: list[str]
    ) -> tuple[list[str], list[str]]:
        """kind: 'stopWords' | 'customWords', action: 'add' | 'del'."""
        max_len = 12 if kind == "customWords" else 20
        d = self.get_dict()
        cur = list(d[kind])
        changed: list[str] = []
        skipped: list[str] = []
        if action == "add":
            cur_set = set(cur)
            for w in words:
                nw = w.strip()
                if re.fullmatch(r"[A-Za-z0-9_]+", nw):
                    nw = nw.lower()
                if not (2 <= len(nw) <= max_len) or not _DICT_WORD_RE.match(nw):
                    skipped.append(w)
                    continue
                if nw in cur_set or len(cur) >= DICT_LIMIT:
                    skipped.append(w)
                    continue
                cur.append(nw)
                cur_set.add(nw)
                changed.append(nw)
        else:
            rm_set = {w.strip().lower() if re.fullmatch(r"[A-Za-z0-9_]+", w.strip()) else w.strip() for w in words}
            new_cur = []
            for item in cur:
                if item in rm_set:
                    changed.append(item)
                else:
                    new_cur.append(item)
            cur = new_cur
        d[kind] = cur
        self._save_dict(d)
        return changed, skipped

    def _get_tokenizer(self, group_id: int) -> jieba.Tokenizer:
        d = self._load_dict()
        sig = hashlib.sha1(
            f"{group_id}:{','.join(sorted(d['customWords']))}".encode("utf-8")
        ).hexdigest()
        if self._tok is not None and self._tokenizer_sig == sig:
            return self._tok
        # Rebuild tokenizer cleanly so removed custom words actually unload!
        tok = jieba.Tokenizer()
        for w in EXTRA_WORDS:
            tok.add_word(w, freq=100, tag="n")
        for w in d["customWords"]:
            tok.add_word(w, freq=100, tag="n")
        for name in self.db.member_names(group_id).values():
            cleaned = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", name)
            if 2 <= len(cleaned) <= 12:
                tok.add_word(cleaned, freq=80, tag="nr")
        self._tok = tok
        self._tokenizer_sig = sig
        return tok

    def _usable_word(self, word: str, stop_words: set[str], custom_words: set[str]) -> str | None:
        w = word.strip()
        if not w or w.isdigit():
            return None
        if w in custom_words:
            return w
        if _ASCII_RE.match(w):
            lw = w.lower()
            if lw in stop_words:
                return None
            return lw
        if _CJK_RE.match(w):
            if w in stop_words:
                return None
            if any(ch in BAD_CHARS for ch in w):
                return None
            return w
        return None

    def build_wordcloud_data(
        self,
        group_id: int,
        start_ts: int,
        end_ts: int,
        *,
        user_id: int | None = None,
        min_count: int | None = None,
        limit: int = 300,
    ) -> list[dict[str, Any]]:
        d = self._load_dict()
        stop_words = STOP_WORDS | set(d["stopWords"])
        custom_words = set(d["customWords"])
        min_c = min_count if min_count is not None else (2 if user_id else 3)

        where = "group_id = ? AND occurred_at >= ? AND occurred_at < ?"
        params: list[Any] = [group_id, start_ts, end_ts]
        if user_id is not None:
            where += " AND user_id = ?"
            params.append(user_id)
        else:
            where += f" AND {self.bots.not_bot_sql('user_id')}"

        rows = self.db.query(
            f"SELECT text FROM message_texts WHERE {where} ORDER BY occurred_at DESC LIMIT ?",
            (*params, MAX_TEXTS),
        )
        if not rows:
            return []
        first_key = rows[0]["text"][:16]
        last_key = rows[-1]["text"][:16]
        cache_key = f"{group_id}:{user_id}:{start_ts}:{end_ts}:{len(rows)}:{first_key}:{last_key}:{self.bots.exclusion_signature()}:{self.dict_signature()}"
        now = time.monotonic()
        cached = self._cache.get(cache_key)
        if cached and (now - cached[0]) < _CACHE_TTL:
            return cached[1]

        tok = self._get_tokenizer(group_id)
        counter: Counter[str] = Counter()
        for r in rows:
            cleaned = clean_message_text(str(r["text"] or ""))
            if not cleaned:
                continue
            for w in tok.lcut(cleaned):
                uw = self._usable_word(w, stop_words, custom_words)
                if uw:
                    counter[uw] += 1

        filtered = [(w, c) for w, c in counter.items() if c >= min_c]
        if not filtered:
            return []
        filtered.sort(key=lambda x: (-x[1], x[0]))
        top = filtered[:limit]
        max_c = top[0][1]
        result = [
            {"text": w, "count": c, "weight": round(c / max_c, 2)}
            for w, c in top
        ]
        if len(self._cache) >= _CACHE_MAX:
            self._cache.clear()
        self._cache[cache_key] = (now, result)
        return result

    def build_word_usage(
        self,
        group_id: int,
        keyword: str,
        start_ts: int,
        end_ts: int,
        limit: int = 100,
    ) -> dict[str, Any]:
        needle = keyword.strip().lower()
        if not needle:
            return {"totalCount": 0, "userCount": 0, "items": []}
        rows = self.db.query(
            f"""
            SELECT user_id, text FROM message_texts
            WHERE group_id = ? AND occurred_at >= ? AND occurred_at < ?
              AND {self.bots.not_bot_sql('user_id')}
            ORDER BY occurred_at DESC LIMIT ?
            """,
            (group_id, start_ts, end_ts, MAX_TEXTS),
        )
        per_user: Counter[str] = Counter()
        total = 0
        for r in rows:
            cleaned = clean_message_text(str(r["text"] or "")).lower()
            if not cleaned:
                continue
            idx = 0
            hits = 0
            while True:
                at = cleaned.find(needle, idx)
                if at < 0:
                    break
                hits += 1
                idx = at + len(needle)
            if hits > 0:
                per_user[str(r["user_id"])] += hits
                total += hits
        sorted_users = sorted(per_user.items(), key=lambda x: (-x[1], x[0]))[:limit]
        return {
            "totalCount": total,
            "userCount": len(per_user),
            "items": [{"uid": uid, "count": cnt} for uid, cnt in sorted_users],
        }

    async def render_wordcloud(
        self,
        *,
        group_id: int,
        group_name: str,
        start_ts: int,
        end_ts: int,
        range_label: str,
        user_id: int | None = None,
        member_name: str = "",
        rank_limit: int | None = None,
    ) -> tuple[bytes | None, str | None]:
        words = self.build_wordcloud_data(
            group_id, start_ts, end_ts, user_id=user_id, limit=250
        )
        if not words:
            return None, "该时间段内没有足够的正文数据生成词云。"
        rl = max(1, min(100, rank_limit or self.cfg.wordcloud_rank_limit))
        top_rank = words[:rl]
        max_c = top_rank[0]["count"] if top_rank else 1
        word_rank = [
            {
                "rank": i + 1,
                "text": w["text"],
                "count": w["count"],
                "barWidth": round(w["count"] / max_c * 100, 1),
            }
            for i, w in enumerate(top_rank)
        ]
        title = f"{member_name} 的词云" if user_id else f"{group_name} 群词云"
        total_cnt = sum(w["count"] for w in words)
        data = {
            "mode": "wordcloud",
            "title": title,
            "subtitle": f"{group_name} · {range_label}",
            "totalCount": total_cnt,
            "userCount": 1 if user_id else 0,
            "keyword": "",
            "rankLimit": rl,
            "wordRank": word_rank,
            "keywordRank": [],
            "cloudJson": json.dumps(
                [{"word": w["text"], "weight": w["count"]} for w in words],
                ensure_ascii=False,
            )
            .replace("</", "<\\/")
            .replace("\u2028", "\\u2028")
            .replace("\u2029", "\\u2029"),
            "footer": f"astrbot_plugin_kh v{PLUGIN_VERSION} · 基于 yhArcadia/kh-plugin",
        }
        png = await self.renderer.screenshot(
            "wordcloud.html", data, viewport_width=1000, viewport_height=900, wait_ms=450
        )
        return png, None

    async def render_keyword_rank(
        self,
        *,
        group_id: int,
        group_name: str,
        keyword: str,
        start_ts: int,
        end_ts: int,
        range_label: str,
        rank_limit: int | None = None,
    ) -> tuple[bytes | None, str | None]:
        rl = max(1, min(100, rank_limit or self.cfg.wordcloud_rank_limit))
        usage = self.build_word_usage(group_id, keyword, start_ts, end_ts, limit=rl)
        if not usage["items"]:
            return None, f"该时间段内没有群友说过「{keyword}」。"
        names = self.db.member_names(group_id)
        max_c = usage["items"][0]["count"]
        rank_rows: list[dict[str, Any]] = []
        for idx, it in enumerate(usage["items"]):
            uid = it["uid"]
            name = names.get(uid) or uid
            avatar, _ = await self.avatars.get_member_thumb_with_color(group_id, uid)
            rank_rows.append(
                {
                    "rank": idx + 1,
                    "name": name,
                    "initial": name[:1] if name else "?",
                    "avatar": avatar,
                    "count": it["count"],
                    "barWidth": round(it["count"] / max_c * 100, 1),
                }
            )
        data = {
            "mode": "keyword",
            "title": f"「{keyword}」使用排行",
            "subtitle": f"{group_name} · {range_label}",
            "keyword": keyword,
            "totalCount": usage["totalCount"],
            "userCount": usage["userCount"],
            "rankLimit": rl,
            "wordRank": [],
            "keywordRank": rank_rows,
            "cloudJson": "[]",
            "footer": f"astrbot_plugin_kh v{PLUGIN_VERSION} · 基于 yhArcadia/kh-plugin",
        }
        png = await self.renderer.screenshot(
            "wordcloud.html", data, viewport_width=1000, viewport_height=900, wait_ms=200
        )
        return png, None
