"""Explicit owner-consent gate for storing group message fulltext (wordcloud)."""

from __future__ import annotations

import hashlib
import re
import time

from astrbot.api import logger

from .config import PLUGIN_NAME, KhConfig

# SHA-256 of the exact Chinese consent statement (matching upstream kh-plugin).
FULLTEXT_HASH = "cbe55285a2a887107246c4d8b540bdeb3e7c18d4180588ec1c2991ee6014de25"
CONSENT_TEXT = (
    "我已知晓：开启保存正文后，插件会额外保存群消息文本；"
    "我承诺仅将这些文本用于群聊词云等趣味娱乐功能，"
    "不会用于本插件以外的任何诸如身份信息分析等其他用途，"
    "并确保数据的安全性"
)
_CACHE_TTL_SEC = 5.0


def normalize_consent_text(text: str) -> str:
    """Strip optional UTF-8 BOM and at most ONE trailing newline."""
    if text.startswith("\ufeff"):
        text = text[1:]
    text = re.sub(r"\r?\n$", "", text, count=1)
    return text


class FulltextGate:
    """Double-gated check: data/fulltext.txt hash match AND config flag True."""

    def __init__(self, cfg: KhConfig) -> None:
        self.cfg = cfg
        self._cached_at = 0.0
        self._cached_ok = False
        self._warned_mismatch = False

    def is_consent_file_valid(self, force: bool = False) -> bool:
        now = time.monotonic()
        if not force and (now - self._cached_at) < _CACHE_TTL_SEC:
            return self._cached_ok
        self._cached_at = now
        path = self.cfg.fulltext_path
        if not path.is_file():
            self._cached_ok = False
            self._warned_mismatch = False
            return False
        try:
            raw = path.read_text(encoding="utf-8")
            normalized = normalize_consent_text(raw)
            digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
            ok = digest == FULLTEXT_HASH
            if not ok and not self._warned_mismatch:
                logger.warning(
                    f"[{PLUGIN_NAME}] fulltext.txt hash mismatch; message fulltext retention stays disabled."
                )
                self._warned_mismatch = True
            self._cached_ok = ok
            return ok
        except Exception as err:
            if not self._warned_mismatch:
                logger.warning(f"[{PLUGIN_NAME}] failed to read fulltext.txt: {err}")
                self._warned_mismatch = True
            self._cached_ok = False
            return False

    def can_retain_text(self, group_id: str | int | None = None) -> bool:
        if not self.cfg.message_stats_enabled:
            return False
        if not self.cfg.message_stats_retain_text:
            return False
        if not self.is_consent_file_valid():
            return False
        if group_id is not None:
            allowed_groups = self.cfg.message_stats_text_groups
            if allowed_groups and str(group_id) not in set(allowed_groups):
                return False
        return True

    def can_wordcloud(self, group_id: str | int | None = None) -> bool:
        return self.can_retain_text(group_id)
