"""Read-side bot account filtering and deterministic QQ pixel-mosaic masking."""

from __future__ import annotations

import hashlib
import json
import os
import time
from typing import Any, Iterable

from ..core.config import KhConfig

OFFICIAL_BOT_RANGES: tuple[tuple[int, int], ...] = (
    (3889000000, 3889999999),
    (4010000000, 4019999999),
    (2854000000, 2854999999),
)


def build_qq_mosaic(qq_id: str | int) -> dict[str, Any]:
    """Build deterministic 3-row SVG pixel mosaic masking a QQ number."""
    digits = "".join(ch for ch in str(qq_id) if ch.isdigit()) or "0"
    cols = max(9, min(22, len(digits) * 2))
    cell = 4
    cells: list[dict[str, Any]] = []
    palette = ("#94a3b8", "#64748b", "#cbd5e1", "#475569")
    for row in range(3):
        digest = hashlib.sha256(f"kh-qq-mosaic:v1:{digits}:{row}".encode()).digest()
        for col in range(cols):
            b = digest[col % len(digest)]
            if b % 3 == 0:
                continue
            cells.append({"x": col * cell, "y": row * cell, "fill": palette[b % len(palette)]})
    return {"width": cols * cell, "height": 3 * cell, "cells": cells}


class BotRegistry:
    """Manages official bot ranges + user-maintained bot list (read-side filtering)."""

    def __init__(self, cfg: KhConfig) -> None:
        self.cfg = cfg
        self._mtime = -1.0
        self._bots: list[dict[str, Any]] = []

    def _load(self) -> list[dict[str, Any]]:
        path = self.cfg.bots_path
        if not path.is_file():
            return self._bots if self._mtime >= 0 else []
        try:
            st = path.stat()
            if st.st_mtime == self._mtime:
                return self._bots
            data = json.loads(path.read_text(encoding="utf-8"))
            bots = data.get("bots") if isinstance(data, dict) else []
            if isinstance(bots, list):
                self._bots = [b for b in bots if isinstance(b, dict) and b.get("id")]
        except Exception:
            pass
        return self._bots

    def _save(self, bots: list[dict[str, Any]]) -> None:
        path = self.cfg.bots_path
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".tmp.{os.getpid()}")
        tmp.write_text(json.dumps({"bots": bots}, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
        self._bots = bots
        try:
            self._mtime = path.stat().st_mtime
        except OSError:
            self._mtime = -1.0

    def list_manual(self) -> list[dict[str, Any]]:
        return list(self._load())

    def manual_ids(self) -> list[str]:
        return [str(b["id"]) for b in self._load() if str(b.get("id", "")).isdigit()]

    def is_bot(self, uid: str | int) -> bool:
        s = str(uid or "").strip()
        if not s.isdigit():
            return False
        iv = int(s)
        for lo, hi in OFFICIAL_BOT_RANGES:
            if lo <= iv <= hi:
                return True
        return s in set(self.manual_ids())

    def add(self, uid: str | int, name: str = "", added_by: str = "") -> bool:
        uid_s = str(uid).strip()
        if not uid_s.isdigit():
            return False
        bots = self.list_manual()
        if any(str(b["id"]) == uid_s for b in bots):
            return False
        bots.append(
            {
                "id": uid_s,
                "name": name or uid_s,
                "addedAt": int(time.time()),
                "addedBy": str(added_by),
            }
        )
        self._save(bots)
        return True

    def remove(self, uid: str | int) -> bool:
        uid_s = str(uid).strip()
        bots = self.list_manual()
        new_bots = [b for b in bots if str(b.get("id")) != uid_s]
        if len(new_bots) == len(bots):
            return False
        self._save(new_bots)
        return True

    def exclusion_signature(self) -> str:
        ids = sorted(self.manual_ids())
        return hashlib.sha1(",".join(ids).encode("utf-8")).hexdigest()[:12]

    def not_bot_sql(
        self, column: str, include_ids: Iterable[str | int] | None = None
    ) -> str:
        """Build dynamic SQL predicate excluding official & manual bots."""
        include = {str(x).strip() for x in (include_ids or []) if str(x).strip().isdigit()}
        parts: list[str] = []
        for lo, hi in OFFICIAL_BOT_RANGES:
            parts.append(f"({column} < {lo} OR {column} > {hi})")
        manual = [i for i in self.manual_ids() if i not in include]
        if manual:
            parts.append(f"{column} NOT IN ({', '.join(manual)})")
        base = " AND ".join(parts)
        if include:
            return f"(({base}) OR {column} IN ({', '.join(sorted(include))}))"
        return f"({base})"


def not_bot_sql(column: str, include_ids: Iterable[str | int] | None = None) -> str:
    """Standalone helper checking official bot ranges when no BotRegistry instance is held."""
    include = {str(x).strip() for x in (include_ids or []) if str(x).strip().isdigit()}
    parts = [f"({column} < {lo} OR {column} > {hi})" for lo, hi in OFFICIAL_BOT_RANGES]
    base = " AND ".join(parts)
    if include:
        return f"(({base}) OR {column} IN ({', '.join(sorted(include))}))"
    return f"({base})"
