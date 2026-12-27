"""SHA-256 deduped avatar storage, atomic writes, orphan scanning & Pillow palettes."""

from __future__ import annotations

import asyncio
import base64
import colorsys
import hashlib
import io
import os
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

import aiohttp
from astrbot.api import logger
from PIL import Image, ImageOps

from .config import GHOST_HEADTIME_MS, PLUGIN_NAME, KhConfig
from .db import KhDatabase

DEFAULT_AVATAR_BASE64 = (
    "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAYAAACqaXHeAAABPUlEQVR4"
    "Xu3aOw7CIBCE4X/ApnSftblEAoHh0N22sUBLI/EzUhNJ2P08pB/kTezQY61eOQEAAAAAAAAAAOCr"
    "AHzS+pr1rU+A3/0A/HeB3wD8DMB+Bb4F8DsA/xH4FcA/Avy7gK8C/O4e+L8DeBfAfyfwK4D/RsDX"
    "AQAAAAAAAAAAAAAAAAAAAAAAAI4I8K8K/Ebg1wD/IsBfS/wrwF8B/CeBb8J3kO8G/NsB/y3wTwP+"
    "XcDfAPx/Bv4L4J8H/NsB/zbgrwD+bODfBfyrgH8d8G8D/g0BAAAAAAAAAACADwL8L8BfBPgbgX8G"
    "+DcB/x7wVwH/FvDPAF8F+DcB/x7wbwP+Y8A/BvynAf8M8EcB/xzwBwH/JODPBvyTgv8k4J8E/BMA"
    "AAAAAAAAAAADAJwB80vqa9a1PAAAAAAAAAADAP4G/A0N0bmzY5zYyAAAAAElFTkSuQmCC"
)

DEFAULT_IMAGE_THEME = {
    "accentColor": "#426f9d",
    "outlineColor": "#d9e3ef",
    "surfaceColor": "#e4eef9",
    "borderColor": "#c7d8eb",
}

DEFAULT_AVATAR_PALETTE = {
    "avatarBorderColor": "#d9e3ef",
    "durationCardBg": "#e4eef9",
    "durationCardBorder": "#c7d8eb",
    "accentColor": "#426f9d",
}

_SHA256_FILE_RE = re.compile(r"^([0-9a-f]{64})\.jpg$", re.IGNORECASE)
_CACHE_MAX = 512
_CACHE_TTL = 600.0


def qq_avatar_url(uid: str | int, size: int = 0) -> str:
    return f"https://q1.qlogo.cn/g?b=qq&s={size}&nk={uid}"


def parse_last_modified_ms(gmt_str: str | None) -> tuple[int | None, bool]:
    """Parse HTTP Last-Modified header into UTC epoch ms and detect QQ 1990 ghost avatar."""
    if not gmt_str:
        return None, False
    if "1990" in gmt_str:
        return GHOST_HEADTIME_MS, True
    try:
        dt = parsedate_to_datetime(gmt_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        ms = int(dt.timestamp() * 1000)
        return ms, dt.year <= 1990
    except Exception:
        return None, False


def _clamp_byte(v: float) -> int:
    return max(0, min(255, int(round(v))))


def _rgb_hex(rgb: tuple[int, int, int] | list[float]) -> str:
    return "#{:02x}{:02x}{:02x}".format(
        _clamp_byte(rgb[0]), _clamp_byte(rgb[1]), _clamp_byte(rgb[2])
    )


def _mix_rgb(
    src: tuple[int, int, int], dst: tuple[int, int, int], weight: float
) -> list[float]:
    return [src[i] * (1.0 - weight) + dst[i] * weight for i in range(3)]


def extract_theme_from_bytes(image_bytes: bytes, sample_size: int = 48) -> dict[str, str]:
    """Extract a muted, readable UI theme color palette from image bytes using Pillow."""
    try:
        with Image.open(io.BytesIO(image_bytes)) as im:
            im = ImageOps.exif_transpose(im).convert("RGBA")
            im = ImageOps.fit(im, (sample_size, sample_size))
            pixels = list(im.get_flattened_data() if hasattr(im, "get_flattened_data") else im.getdata())
        buckets: dict[tuple[int, int, int], list[float]] = {}
        for r, g, b, a in pixels:
            if a < 180:
                continue
            h, l, s = colorsys.rgb_to_hls(r / 255.0, g / 255.0, b / 255.0)
            if s < 0.16 or l < 0.13 or l > 0.89:
                continue
            hue_deg = h * 360.0
            key = (int(round(hue_deg / 12.0) * 12), int(round(s * 8)), int(round(l * 8)))
            score = s * (0.6 + min(l, 1.0 - l))
            b_entry = buckets.get(key)
            if b_entry is None:
                buckets[key] = [score, r * score, g * score, b * score, score]
            else:
                b_entry[0] += score
                b_entry[1] += r * score
                b_entry[2] += g * score
                b_entry[3] += b * score
                b_entry[4] += score
        if not buckets:
            return dict(DEFAULT_IMAGE_THEME)
        best = max(buckets.values(), key=lambda x: x[0])
        if best[4] <= 0:
            return dict(DEFAULT_IMAGE_THEME)
        avg_r = best[1] / best[4]
        avg_g = best[2] / best[4]
        avg_b = best[3] / best[4]
        h, l, s = colorsys.rgb_to_hls(avg_r / 255.0, avg_g / 255.0, avg_b / 255.0)
        s = min(0.62, max(0.34, s))
        l = min(0.48, max(0.34, l))
        ar, ag, ab = colorsys.hls_to_rgb(h, l, s)
        accent = (_clamp_byte(ar * 255), _clamp_byte(ag * 255), _clamp_byte(ab * 255))
        return {
            "accentColor": _rgb_hex(accent),
            "outlineColor": _rgb_hex(_mix_rgb(accent, (255, 255, 255), 0.42)),
            "surfaceColor": _rgb_hex(_mix_rgb(accent, (255, 255, 255), 0.88)),
            "borderColor": _rgb_hex(_mix_rgb(accent, (255, 255, 255), 0.72)),
        }
    except Exception:
        return dict(DEFAULT_IMAGE_THEME)


def make_thumbnail_data_url(image_bytes: bytes, size: int = 96, quality: int = 82) -> str:
    try:
        with Image.open(io.BytesIO(image_bytes)) as im:
            im = ImageOps.exif_transpose(im).convert("RGB")
            im = ImageOps.fit(im, (size, size))
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=quality)
        encoded = base64.b64encode(buf.getvalue()).decode("ascii")
        return f"data:image/jpeg;base64,{encoded}"
    except Exception:
        encoded = base64.b64encode(image_bytes).decode("ascii")
        return f"data:image/jpeg;base64,{encoded}"


class AvatarStore:
    """Content-addressable SHA-256 avatar store with atomic writes and orphan management."""

    def __init__(self, cfg: KhConfig, db: KhDatabase) -> None:
        self.cfg = cfg
        self.db = db
        self._session: aiohttp.ClientSession | None = None
        self._thumb_cache: dict[str, tuple[float, str]] = {}
        self._theme_cache: dict[str, dict[str, str]] = {}

    async def get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=12)
            )
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
            self._session = None

    def path_for_hash(self, avatar_hash: str | None) -> Path | None:
        if not avatar_hash or not re.fullmatch(r"[0-9a-f]{64}", avatar_hash):
            return None
        p = (self.cfg.heads_dir / f"{avatar_hash}.jpg").resolve()
        try:
            p.relative_to(self.cfg.heads_dir.resolve())
        except ValueError:
            return None
        return p if p.is_file() else None

    def save_avatar_bytes(self, data: bytes) -> str:
        """Atomically save avatar bytes under its SHA-256 filename."""
        digest = hashlib.sha256(data).hexdigest()
        self.cfg.heads_dir.mkdir(parents=True, exist_ok=True)
        target = self.cfg.heads_dir / f"{digest}.jpg"
        if target.is_file():
            return digest
        tmp = self.cfg.heads_dir / f".{digest}.{os.getpid()}.{time.monotonic_ns()}.tmp"
        try:
            tmp.write_bytes(data)
            os.replace(tmp, target)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
        return digest

    def read_data_url(
        self, avatar_hash: str | None, fallback: str = DEFAULT_AVATAR_BASE64, thumb: bool = False
    ) -> str:
        p = self.path_for_hash(avatar_hash)
        if not p:
            return fallback
        try:
            raw = p.read_bytes()
            if thumb:
                return make_thumbnail_data_url(raw)
            encoded = base64.b64encode(raw).decode("ascii")
            return f"data:image/jpeg;base64,{encoded}"
        except Exception:
            return fallback

    def read_palette(self, avatar_hash: str | None) -> dict[str, str]:
        if avatar_hash and avatar_hash in self._theme_cache:
            t = self._theme_cache[avatar_hash]
        else:
            p = self.path_for_hash(avatar_hash)
            if not p:
                return dict(DEFAULT_AVATAR_PALETTE)
            try:
                t = extract_theme_from_bytes(p.read_bytes())
                if avatar_hash:
                    if len(self._theme_cache) > _CACHE_MAX:
                        self._theme_cache.clear()
                    self._theme_cache[avatar_hash] = t
            except Exception:
                return dict(DEFAULT_AVATAR_PALETTE)
        return {
            "avatarBorderColor": t["outlineColor"],
            "durationCardBg": t["surfaceColor"],
            "durationCardBorder": t["borderColor"],
            "accentColor": t["accentColor"],
        }

    def read_accent_color(self, avatar_hash: str | None) -> str:
        return self.read_palette(avatar_hash)["accentColor"]

    async def fetch_avatar(
        self, uid: str | int, size: int = 0, timeout_sec: float = 10.0
    ) -> dict[str, Any] | None:
        """Single-fetch QQ avatar returning bytes, SHA-256, Last-Modified, ghost flag."""
        url = qq_avatar_url(uid, size=size)
        try:
            session = await self.get_session()
            async with session.get(
                url, timeout=aiohttp.ClientTimeout(total=timeout_sec)
            ) as resp:
                if resp.status != 200:
                    return None
                gmt = resp.headers.get("Last-Modified")
                content_len_hdr = resp.headers.get("Content-Length")
                data = await resp.read()
                if not data:
                    return None
                headtime_ms, is_ghost = parse_last_modified_ms(gmt)
                content_len = (
                    int(content_len_hdr)
                    if content_len_hdr and content_len_hdr.isdigit()
                    else len(data)
                )
                return {
                    "bytes": data,
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "headtime": headtime_ms,
                    "headtime_gmt": gmt,
                    "content_length": content_len,
                    "is_ghost": is_ghost,
                    "url": url,
                }
        except Exception as err:
            logger.debug(f"[{PLUGIN_NAME}] fetch_avatar uid={uid} failed: {err}")
            return None

    async def get_member_thumb_with_color(
        self, group_id: str | int | None, uid: str | int
    ) -> tuple[str, str]:
        """Return (data_url_or_qq_url, accent_color) for stats/relations/ranking."""
        uid_s = str(uid)
        avatar_hash = None
        if group_id is not None:
            row = self.db.get_latest_record(group_id, uid_s)
            if row:
                avatar_hash = row.get("avatar_hash")
        if avatar_hash and self.path_for_hash(avatar_hash):
            key = f"{avatar_hash}:thumb"
            now = time.monotonic()
            cached = self._thumb_cache.get(key)
            if cached and (now - cached[0]) < _CACHE_TTL:
                return cached[1], self.read_accent_color(avatar_hash)
            data_url = await asyncio.to_thread(
                self.read_data_url, avatar_hash, DEFAULT_AVATAR_BASE64, True
            )
            if len(self._thumb_cache) > _CACHE_MAX:
                self._thumb_cache.clear()
            self._thumb_cache[key] = (now, data_url)
            return data_url, self.read_accent_color(avatar_hash)

        key = f"qq:{uid_s}"
        now = time.monotonic()
        cached = self._thumb_cache.get(key)
        if cached and (now - cached[0]) < _CACHE_TTL:
            return cached[1], self._theme_cache.get(key, DEFAULT_IMAGE_THEME)[
                "accentColor"
            ]
        fetched = await self.fetch_avatar(uid_s, size=100, timeout_sec=5.0)
        if fetched:
            data_url = await asyncio.to_thread(
                make_thumbnail_data_url, fetched["bytes"], 96, 82
            )
            theme = await asyncio.to_thread(extract_theme_from_bytes, fetched["bytes"])
            if len(self._thumb_cache) > _CACHE_MAX:
                self._thumb_cache.clear()
            self._thumb_cache[key] = (now, data_url)
            self._theme_cache[key] = theme
            return data_url, theme["accentColor"]
        return qq_avatar_url(uid_s, size=100), DEFAULT_IMAGE_THEME["accentColor"]

    def scan_orphans(self) -> dict[str, Any]:
        """Archive unreferenced SHA-256 avatar JPEGs into heads/orphans/YYYY-MM-DD/."""
        refs = self.db.referenced_avatar_hashes()
        self.cfg.heads_dir.mkdir(parents=True, exist_ok=True)
        day_dir = self.cfg.orphans_dir / datetime.now(timezone.utc).strftime("%Y-%m-%d")
        moved = 0
        moved_bytes = 0
        kept = 0
        for p in list(self.cfg.heads_dir.iterdir()):
            if not p.is_file():
                continue
            m = _SHA256_FILE_RE.match(p.name)
            if not m:
                continue
            digest = m.group(1).lower()
            if digest in refs:
                kept += 1
                continue
            day_dir.mkdir(parents=True, exist_ok=True)
            size = p.stat().st_size
            target = day_dir / p.name
            try:
                os.replace(p, target)
                moved += 1
                moved_bytes += size
            except OSError as err:
                logger.warning(f"[{PLUGIN_NAME}] orphan move failed {p.name}: {err}")
        return {"kept": kept, "moved": moved, "moved_bytes": moved_bytes}

    def list_orphans(self) -> dict[str, Any]:
        files: list[dict[str, Any]] = []
        total_bytes = 0
        if not self.cfg.orphans_dir.is_dir():
            return {"count": 0, "total_bytes": 0, "files": []}
        for p in self.cfg.orphans_dir.rglob("*.jpg"):
            if p.is_file():
                sz = p.stat().st_size
                total_bytes += sz
                files.append({"path": str(p), "name": p.name, "size": sz})
        return {"count": len(files), "total_bytes": total_bytes, "files": files}

    def clean_orphans(self) -> dict[str, Any]:
        """Restore still-referenced orphan files; permanently delete truly unused ones."""
        refs = self.db.referenced_avatar_hashes()
        restored = 0
        deleted = 0
        freed_bytes = 0
        if not self.cfg.orphans_dir.is_dir():
            return {"restored": 0, "deleted": 0, "freed_bytes": 0}
        for p in list(self.cfg.orphans_dir.rglob("*.jpg")):
            if not p.is_file():
                continue
            m = _SHA256_FILE_RE.match(p.name)
            digest = m.group(1).lower() if m else None
            if digest and digest in refs:
                target = self.cfg.heads_dir / p.name
                try:
                    os.replace(p, target)
                    restored += 1
                except OSError:
                    pass
                continue
            try:
                sz = p.stat().st_size
                p.unlink()
                deleted += 1
                freed_bytes += sz
            except OSError:
                pass
        # Remove empty date dirs
        for d in sorted(self.cfg.orphans_dir.rglob("*"), reverse=True):
            if d.is_dir():
                try:
                    d.rmdir()
                except OSError:
                    pass
        return {
            "restored": restored,
            "deleted": deleted,
            "freed_bytes": freed_bytes,
        }

    def heads_disk_usage(self) -> dict[str, Any]:
        count = 0
        total = 0
        if self.cfg.heads_dir.is_dir():
            for p in self.cfg.heads_dir.iterdir():
                if p.is_file() and p.suffix.lower() == ".jpg":
                    count += 1
                    try:
                        total += p.stat().st_size
                    except OSError:
                        pass
        return {"count": count, "bytes": total}
