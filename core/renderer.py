"""Singleton lazy Playwright Chromium renderer with Jinja2 and bundled fonts."""

from __future__ import annotations

import asyncio
import json
import tempfile
import time
from pathlib import Path
from typing import Any

from astrbot.api import logger
from jinja2 import Environment, FileSystemLoader, select_autoescape

from .config import PLUGIN_NAME, KhConfig

# Exact unicode-range slices from upstream yhArcadia/kh-plugin (components/render.js)
# CRITICAL: without unicode-range on KHEmoji, digits/punctuation render as wide emoji glyphs!
_EMOJI_FONT_SLICES: tuple[tuple[str, str], ...] = (
    ("0.woff2", "U+1f1e6-1f1ff"),
    (
        "1.woff2",
        "U+200d, U+2620, U+26a7, U+fe0f, U+1f308, U+1f38c, U+1f3c1, U+1f3f3-1f3f4, "
        "U+1f6a9, U+e0062-e0063, U+e0065, U+e0067, U+e006c, U+e006e, U+e0073-e0074, U+e0077, U+e007f",
    ),
    (
        "2.woff2",
        "U+23, U+2a, U+30-39, U+a9, U+ae, U+200d, U+203c, U+2049, U+20e3, U+2122, U+2139, "
        "U+2194-2199, U+21a9-21aa, U+23cf, U+23e9-23ef, U+23f8-23fa, U+24c2, U+25aa-25ab, "
        "U+25b6, U+25c0, U+25fb-25fe, U+2611, U+2622-2623, U+2626, U+262a, U+262e-262f, "
        "U+2638, U+2640, U+2642, U+2648-2653, U+2660, U+2663, U+2665-2666, U+2668, U+267b, "
        "U+267e-267f, U+2695, U+269b-269c, U+26a0, U+26a7, U+26aa-26ab, U+26ce, U+26d4, "
        "U+2705, U+2714, U+2716, U+271d, U+2721, U+2733-2734, U+2747, U+274c, U+274e, "
        "U+2753-2755, U+2757, U+2764, U+2795-2797, U+27a1, U+27b0, U+27bf, U+2934-2935, "
        "U+2b05-2b07, U+2b1b-2b1c, U+2b55, U+3030, U+303d, U+3297, U+3299, U+fe0f, "
        "U+1f170-1f171, U+1f17e-1f17f, U+1f18e, U+1f191-1f19a, U+1f201-1f202, U+1f21a, "
        "U+1f22f, U+1f232-1f23a, U+1f250-1f251, U+1f310, U+1f3a6, U+1f3b5-1f3b6, U+1f3bc, "
        "U+1f3e7, U+1f441, U+1f499-1f49c, U+1f49f-1f4a0, U+1f4ac-1f4ad, U+1f4b1-1f4b2, "
        "U+1f4b9, U+1f4db, U+1f4f2-1f4f6, U+1f500-1f507, U+1f515, U+1f518-1f524, "
        "U+1f52f-1f53d, U+1f549, U+1f54e, U+1f5a4, U+1f5e8, U+1f5ef, U+1f6ab, U+1f6ad-1f6b1, "
        "U+1f6b3, U+1f6b7-1f6bc, U+1f6be, U+1f6c2-1f6c5, U+1f6d0-1f6d1, U+1f6d7, U+1f6dc, "
        "U+1f7e0-1f7eb, U+1f7f0, U+1f90d-1f90e, U+1f9d1-1f9d2, U+1f9e1, U+1fa75-1fa77, U+1faaf",
    ),
    (
        "3.woff2",
        "U+200d, U+231a-231b, U+2328, U+23f0-23f3, U+2602, U+260e, U+2692, U+2694, "
        "U+2696-2697, U+2699, U+26b0-26b1, U+26cf, U+26d1, U+26d3, U+2702, U+2709, U+270f, "
        "U+2712, U+fe0f, U+1f302, U+1f321, U+1f392-1f393, U+1f3a9, U+1f3bd, U+1f3ee, "
        "U+1f3f7, U+1f3fa, U+1f451-1f462, U+1f484, U+1f489-1f48a, U+1f48c-1f48e, U+1f4a1, "
        "U+1f4a3, U+1f4a5, U+1f4b0, U+1f4b3-1f4b8, U+1f4bb-1f4da, U+1f4dc-1f4f1, U+1f4ff, "
        "U+1f508-1f514, U+1f516-1f517, U+1f526-1f529, U+1f52c-1f52e, U+1f550-1f567, "
        "U+1f56f-1f570, U+1f576, U+1f587, U+1f58a-1f58d, U+1f5a5, U+1f5a8, U+1f5b1-1f5b2, "
        "U+1f5c2-1f5c4, U+1f5d1-1f5d3, U+1f5dc-1f5de, U+1f5e1, U+1f5f3, U+1f6aa, U+1f6ac, "
        "U+1f6bd, U+1f6bf, U+1f6c1, U+1f6cb, U+1f6cd-1f6cf, U+1f6d2, U+1f6e0-1f6e1, "
        "U+1f6f0, U+1f97b-1f97f, U+1f9af, U+1f9ba, U+1f9e2-1f9e6, U+1f9ea-1f9ec, "
        "U+1f9ee-1f9f4, U+1f9f7-1f9ff, U+1fa71-1fa74, U+1fa79-1fa7b, U+1fa86, U+1fa8e-1fa8f, "
        "U+1fa91-1fa93, U+1fa96, U+1fa99-1faa0, U+1faa2-1faa7, U+1faaa-1faae",
    ),
    (
        "4.woff2",
        "U+265f, U+26bd-26be, U+26f3, U+26f8, U+fe0f, U+1f004, U+1f0cf, U+1f380-1f384, "
        "U+1f386-1f38b, U+1f38d-1f391, U+1f396-1f397, U+1f399-1f39b, U+1f39e-1f39f, "
        "U+1f3a3-1f3a5, U+1f3a7-1f3a9, U+1f3ab-1f3b4, U+1f3b7-1f3bb, U+1f3bd-1f3c0, "
        "U+1f3c5-1f3c6, U+1f3c8-1f3c9, U+1f3cf-1f3d3, U+1f3f8-1f3f9, U+1f47e, U+1f4e2, "
        "U+1f4f7-1f4fd, U+1f52b, U+1f579, U+1f58c-1f58d, U+1f5bc, U+1f6f7, U+1f6f9, "
        "U+1f6fc, U+1f93f, U+1f941, U+1f945, U+1f947-1f94f, U+1f9e7-1f9e9, U+1f9f5-1f9f6, "
        "U+1fa70-1fa71, U+1fa80-1fa81, U+1fa83-1fa85, U+1fa87-1fa8a, U+1fa94-1fa95, "
        "U+1fa97-1fa98, U+1faa1, U+1faa9, U+1fadf",
    ),
    (
        "5.woff2",
        "U+2693, U+26e9-26ea, U+26f1-26f2, U+26f4-26f5, U+26fa, U+26fd, U+2708, U+fe0f, "
        "U+1f301, U+1f303, U+1f306-1f307, U+1f309, U+1f310, U+1f3a0-1f3a2, U+1f3aa, "
        "U+1f3cd-1f3ce, U+1f3d5, U+1f3d7-1f3db, U+1f3df-1f3e6, U+1f3e8-1f3ed, U+1f3ef-1f3f0, "
        "U+1f488, U+1f492, U+1f4ba, U+1f54b-1f54d, U+1f5fa-1f5ff, U+1f680-1f6a2, "
        "U+1f6a4-1f6a8, U+1f6b2, U+1f6d1, U+1f6d5-1f6d6, U+1f6dd-1f6df, U+1f6e2-1f6e5, "
        "U+1f6e9, U+1f6eb-1f6ec, U+1f6f3-1f6f6, U+1f6f8, U+1f6fa-1f6fb, U+1f9bc-1f9bd, "
        "U+1f9ed, U+1f9f3, U+1fa7c",
    ),
    (
        "6.woff2",
        "U+200d, U+2615, U+fe0f, U+1f32d-1f330, U+1f336, U+1f33d, U+1f344-1f37f, U+1f382, "
        "U+1f52a, U+1f7e9, U+1f7eb, U+1f942-1f944, U+1f950-1f96f, U+1f99e, U+1f9aa, "
        "U+1f9c0-1f9cb, U+1fad0-1fadc",
    ),
    (
        "7.woff2",
        "U+200d, U+2600-2601, U+2603-2604, U+2614, U+2618, U+26a1, U+26c4-26c5, U+26c8, "
        "U+26f0, U+2728, U+2744, U+2b1b, U+2b50, U+fe0f, U+1f300, U+1f304-1f305, U+1f308, "
        "U+1f30a-1f30f, U+1f311-1f321, U+1f324-1f32c, U+1f331-1f335, U+1f337-1f33c, "
        "U+1f33e-1f344, U+1f3d4, U+1f3d6, U+1f3dc-1f3de, U+1f3f5, U+1f400-1f43f, U+1f490, "
        "U+1f4a7, U+1f4ae, U+1f525, U+1f54a, U+1f573, U+1f577-1f578, U+1f648-1f64a, "
        "U+1f6d8, U+1f940, U+1f980-1f9ae, U+1f9ba, U+1fa90, U+1faa8, U+1fab0-1fabf, "
        "U+1facd-1facf, U+1fae7",
    ),
    (
        "8.woff2",
        "U+200d, U+2640, U+2642, U+2695-2696, U+26f7, U+26f9, U+2708, U+2764, U+27a1, "
        "U+fe0f, U+1f33e, U+1f373, U+1f37c, U+1f384-1f385, U+1f393, U+1f3a4, U+1f3a8, "
        "U+1f3c2-1f3c4, U+1f3c7, U+1f3ca-1f3cc, U+1f3eb, U+1f3ed, U+1f3fb-1f3ff, U+1f430, "
        "U+1f466-1f469, U+1f46b-1f478, U+1f47c, U+1f481-1f483, U+1f486-1f487, U+1f48b, "
        "U+1f48f, U+1f491, U+1f4bb-1f4bc, U+1f527, U+1f52c, U+1f574-1f575, U+1f57a, "
        "U+1f645-1f647, U+1f64b, U+1f64d-1f64e, U+1f680, U+1f692, U+1f6a3, U+1f6b4-1f6b6, "
        "U+1f6c0, U+1f6cc, U+1f91d, U+1f926, U+1f930-1f931, U+1f934-1f93a, U+1f93c-1f93e, "
        "U+1f977, U+1f9af-1f9b3, U+1f9b8-1f9b9, U+1f9bc-1f9bd, U+1f9cc-1f9cf, U+1f9d1-1f9df, "
        "U+1fa70, U+1fa82, U+1fac3-1fac5, U+1fac8, U+1faef",
    ),
    (
        "9.woff2",
        "U+200d, U+2194-2195, U+2603, U+261d, U+2620, U+2639-263a, U+2665, U+26a1, "
        "U+26c4, U+270a-270d, U+2728, U+2763-2764, U+2b50, U+fe0f, U+1f31a-1f31f, "
        "U+1f32b, U+1f389-1f38a, U+1f3fb-1f3ff, U+1f440-1f450, U+1f463-1f465, "
        "U+1f479-1f47b, U+1f47d-1f480, U+1f485, U+1f48b-1f48c, U+1f493-1f49f, U+1f4a2, "
        "U+1f4a4-1f4a6, U+1f4a8-1f4ab, U+1f4af, U+1f525, U+1f573, U+1f590, U+1f595-1f596, "
        "U+1f5a4, U+1f5e3, U+1f600-1f644, U+1f648-1f64a, U+1f64c, U+1f64f, U+1f90c-1f925, "
        "U+1f927-1f92f, U+1f932-1f933, U+1f970-1f976, U+1f978-1f97a, U+1f9a0, U+1f9b4-1f9b7, "
        "U+1f9bb, U+1f9be-1f9bf, U+1f9d0, U+1f9e0-1f9e1, U+1fa75-1fa79, U+1fac0-1fac2, "
        "U+1fac6, U+1fae0-1fae6, U+1fae8-1faea, U+1faef-1fafa",
    ),
    ("10.woff2", "U+1f6d9, U+1fa8b-1fa8d, U+1facc, U+1fadd, U+1faeb"),
)


class KhRenderer:
    """Renders Jinja2 HTML templates to PNG bytes using a single lazy Chromium instance."""

    def __init__(self, cfg: KhConfig) -> None:
        self.cfg = cfg
        self.env = Environment(
            loader=FileSystemLoader(str(cfg.templates_dir)),
            autoescape=select_autoescape(["html", "xml"]),
            trim_blocks=True,
            lstrip_blocks=True,
        )
        self._font_css_cache: str | None = None
        self._pw: Any = None
        self._browser: Any = None
        self._sem = asyncio.Semaphore(1)
        self._last_used = 0.0
        self._reaper_task: asyncio.Task[None] | None = None
        self._closing = False

    def bundled_font_css(self) -> str:
        if self._font_css_cache is not None:
            return self._font_css_cache
        fonts_dir = self.cfg.fonts_dir
        rules: list[str] = []

        def _add_slices(subdir: str, family: str) -> None:
            folder = fonts_dir / subdir
            slices_file = folder / "slices.json"
            if not slices_file.is_file():
                return
            try:
                slices = json.loads(slices_file.read_text(encoding="utf-8"))
                for item in slices:
                    if isinstance(item, (list, tuple)) and len(item) >= 2:
                        fname, urange = str(item[0]), str(item[1])
                    elif isinstance(item, dict):
                        fname = str(item.get("file") or "")
                        urange = str(item.get("unicodeRange") or "")
                    else:
                        continue
                    wf = folder / fname
                    if not wf.is_file():
                        continue
                    url = wf.resolve().as_uri()
                    rules.append(
                        f'@font-face{{font-family:"{family}";src:url("{url}") format("woff2");'
                        f"font-weight:100 900;font-style:normal;font-display:block;"
                        f"unicode-range:{urange};}}"
                    )
            except Exception as err:
                logger.warning(f"[{PLUGIN_NAME}] font slice load error ({subdir}): {err}")

        _add_slices("roboto-vf", "KHUnified")
        _add_slices("noto-sans-sc-vf", "KHUnified")

        emoji_dir = fonts_dir / "noto-color-emoji-v50"
        if emoji_dir.is_dir():
            for fname, urange in _EMOJI_FONT_SLICES:
                wf = emoji_dir / fname
                if wf.is_file():
                    rules.append(
                        f'@font-face{{font-family:"KHEmoji";src:url("{wf.resolve().as_uri()}") format("woff2");'
                        f"font-weight:100 900;font-style:normal;font-display:block;"
                        f"unicode-range:{urange};}}"
                    )

        sans_stack = (
            '"KHUnified","KHEmoji","Apple Color Emoji","Segoe UI Emoji",'
            '"Noto Color Emoji","Noto Sans CJK SC","Noto Sans CJK KR",sans-serif'
        )
        mono_stack = f'"SFMono-Regular",Consolas,"Liberation Mono",monospace,{sans_stack}'
        rules.append(
            f":root{{--kh-font-sans:{sans_stack};--kh-font-mono:{mono_stack};}}"
            f"body,button,input,select,textarea{{font-family:var(--kh-font-sans);}}"
        )
        self._font_css_cache = "".join(rules)
        return self._font_css_cache

    @staticmethod
    def body_scale(percent: int | float) -> str:
        scale = max(0.5, min(3.0, float(percent) / 100.0))
        return f"transform:scale({scale:.2f});"

    def render_html(self, template_name: str, data: dict[str, Any]) -> str:
        tmpl = self.env.get_template(template_name)
        ctx = dict(data)
        ctx.setdefault("khFontCss", self.bundled_font_css())
        return tmpl.render(**ctx)

    async def _ensure_browser(self) -> Any:
        if self._browser is not None:
            try:
                if self._browser.is_connected():
                    return self._browser
            except Exception:
                pass
            await self._close_browser_unlocked()
        from playwright.async_api import async_playwright

        self._pw = await async_playwright().start()
        self._browser = await self._pw.chromium.launch(
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
                "--disable-background-networking",
                "--font-render-hinting=none",
            ],
        )
        self._last_used = time.monotonic()
        if self._reaper_task is None or self._reaper_task.done():
            self._reaper_task = asyncio.create_task(self._idle_reaper())
        logger.info(f"[{PLUGIN_NAME}] Playwright Chromium started")
        return self._browser

    async def _close_browser_unlocked(self) -> None:
        if self._browser is not None:
            try:
                await self._browser.close()
            except Exception:
                pass
            self._browser = None
        if self._pw is not None:
            try:
                await self._pw.stop()
            except Exception:
                pass
            self._pw = None
            logger.info(f"[{PLUGIN_NAME}] Playwright Chromium closed (idle/terminate)")

    async def _idle_reaper(self) -> None:
        while not self._closing:
            await asyncio.sleep(30)
            if self._browser is None:
                return
            idle = time.monotonic() - self._last_used
            if idle >= self.cfg.browser_idle_seconds:
                if not self._sem.locked():
                    async with self._sem:
                        if (
                            self._browser is not None
                            and (time.monotonic() - self._last_used)
                            >= self.cfg.browser_idle_seconds
                        ):
                            await self._close_browser_unlocked()
                            return

    async def close(self) -> None:
        self._closing = True
        if self._reaper_task is not None:
            self._reaper_task.cancel()
            self._reaper_task = None
        async with self._sem:
            await self._close_browser_unlocked()

    async def screenshot(
        self,
        template_name: str,
        data: dict[str, Any],
        *,
        viewport_width: int = 1280,
        viewport_height: int = 800,
        device_scale_factor: float = 1.0,
        wait_ms: int = 120,
        timeout_ms: int = 30000,
    ) -> bytes:
        html = self.render_html(template_name, data)
        return await self.screenshot_html(
            html,
            viewport_width=viewport_width,
            viewport_height=viewport_height,
            device_scale_factor=device_scale_factor,
            wait_ms=wait_ms,
            timeout_ms=timeout_ms,
        )

    async def screenshot_html(
        self,
        html: str,
        *,
        viewport_width: int = 1280,
        viewport_height: int = 800,
        device_scale_factor: float = 1.0,
        wait_ms: int = 120,
        timeout_ms: int = 30000,
    ) -> bytes:
        # Write temp HTML inside a temp file so file:// font URLs load cleanly.
        tmp_path: Path | None = None
        async with self._sem:
            self._last_used = time.monotonic()
            browser = await self._ensure_browser()
            context = await browser.new_context(
                viewport={"width": viewport_width, "height": viewport_height},
                device_scale_factor=device_scale_factor,
            )
            page = await context.new_page()
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    suffix=".html",
                    prefix="kh_render_",
                    delete=False,
                ) as tf:
                    tf.write(html)
                    tmp_path = Path(tf.name)
                await page.goto(
                    tmp_path.resolve().as_uri(),
                    wait_until="load",
                    timeout=timeout_ms,
                )
                await page.evaluate("() => document.fonts ? document.fonts.ready : true")
                try:
                    await page.wait_for_function(
                        """() => {
                            const c = document.getElementById('word-cloud');
                            if (!c) return true;
                            const card = document.getElementById('word-cloud-card');
                            if (card) {
                                const words = window.__REPORT_DATA__?.wordCloud?.words;
                                if (!Array.isArray(words) || !words.length) return true;
                                return Boolean(c.dataset.statsMs);
                            }
                            return c.width > 300;
                        }""",
                        timeout=min(4000, timeout_ms),
                    )
                except Exception:
                    pass
                if wait_ms > 0:
                    await page.wait_for_timeout(wait_ms)
                container = await page.query_selector(".container, .card, .page, body")
                if container is not None:
                    box = await container.bounding_box()
                    if box and box["width"] > 10 and box["height"] > 10:
                        return await page.screenshot(
                            clip={
                                "x": max(0, box["x"]),
                                "y": max(0, box["y"]),
                                "width": box["width"],
                                "height": box["height"],
                            },
                            full_page=True,
                            type="png",
                            timeout=timeout_ms,
                        )
                return await page.screenshot(full_page=True, type="png", timeout=timeout_ms)
            finally:
                self._last_used = time.monotonic()
                await context.close()
                if tmp_path is not None and tmp_path.exists():
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass

    async def run_in_page(self, fn, timeout_ms: int = 60000):
        """Acquire the singleton browser and execute async fn(page) inside a fresh context."""
        async with self._sem:
            self._last_used = time.monotonic()
            browser = await self._ensure_browser()
            context = await browser.new_context(viewport={"width": 1200, "height": 900})
            page = await context.new_page()
            page.set_default_timeout(timeout_ms)
            try:
                return await fn(page)
            finally:
                self._last_used = time.monotonic()
                await context.close()
