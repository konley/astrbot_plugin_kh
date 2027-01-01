"""Behavior tests for policy, DB, avatars, fulltext gate, stats, wordcloud, poke, guess, templates."""

from __future__ import annotations

import hashlib
import importlib
import io
import json
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from PIL import Image

PLUGIN_DIR = Path(__file__).resolve().parents[1]
PARENT_DIR = PLUGIN_DIR.parent
if str(PARENT_DIR) not in sys.path:
    sys.path.insert(0, str(PARENT_DIR))


def _ensure_astrbot_stubs() -> None:
    """Provide minimal astrbot & quart stubs so plugin modules import cleanly offline."""
    if "astrbot" not in sys.modules:
        astrbot = types.ModuleType("astrbot")
        api = types.ModuleType("astrbot.api")
        api.logger = MagicMock()
        event_mod = types.ModuleType("astrbot.api.event")
        event_mod.AstrMessageEvent = object
        filt = types.SimpleNamespace(
            EventMessageType=types.SimpleNamespace(ALL="ALL"),
            event_message_type=lambda *a, **kw: (lambda fn: fn),
        )
        event_mod.filter = filt
        star_mod = types.ModuleType("astrbot.api.star")

        class _Star:
            def __init__(self, context=None):
                self.context = context

        star_mod.Context = object
        star_mod.Star = _Star
        star_mod.StarTools = types.SimpleNamespace(get_data_dir=lambda name: Path("/tmp") / name)
        star_mod.register = lambda *a, **kw: (lambda cls: cls)

        sys.modules["astrbot"] = astrbot
        sys.modules["astrbot.api"] = api
        sys.modules["astrbot.api.event"] = event_mod
        sys.modules["astrbot.api.star"] = star_mod


_ensure_astrbot_stubs()

pkg = PLUGIN_DIR.name
cfg_mod = importlib.import_module(f"{pkg}.core.config")
policy_mod = importlib.import_module(f"{pkg}.core.policy")
db_mod = importlib.import_module(f"{pkg}.core.db")
av_mod = importlib.import_module(f"{pkg}.core.avatars")
ft_mod = importlib.import_module(f"{pkg}.core.fulltext")
onebot_mod = importlib.import_module(f"{pkg}.core.onebot")
rend_mod = importlib.import_module(f"{pkg}.core.renderer")
se_mod = importlib.import_module(f"{pkg}.services.stats_event")
bots_mod = importlib.import_module(f"{pkg}.services.stats_bots")
cov_mod = importlib.import_module(f"{pkg}.services.stats_coverage")
rec_mod = importlib.import_module(f"{pkg}.services.stats_recorder")
wc_mod = importlib.import_module(f"{pkg}.services.stats_wordcloud")
poke_mod = importlib.import_module(f"{pkg}.services.poke")
guess_mod = importlib.import_module(f"{pkg}.services.guess_member")
hist_mod = importlib.import_module(f"{pkg}.services.history_renderer")
main_mod = importlib.import_module(f"{pkg}.main")


def _make_cfg(tmp_path: Path, overrides: dict | None = None):
    raw = {
        "command_prefix": "/",
        "group_blacklist": ["100001"],
        "message_stats_enabled": True,
        "message_stats_retain_text": False,
        "linked_groups": ["100,200"],
        **(overrides or {}),
    }
    cfg = cfg_mod.KhConfig(raw, PLUGIN_DIR, tmp_path)
    cfg.ensure_dirs()
    return cfg


def _make_png_bytes(color=(120, 80, 200)) -> bytes:
    im = Image.new("RGB", (128, 128), color=color)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def test_prefix_and_blacklist_policy(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    assert cfg.command_prefix == "/"
    assert policy_mod.is_group_blacklisted("100001", cfg) is True
    # Blacklisted groups MUST STILL passively record!
    assert policy_mod.is_group_allowed_for_record("100001", cfg) is True
    # Proactive push, leave notice, and poke are suppressed in blacklisted groups
    assert policy_mod.should_notify_for_changes("100001", ["avatar"], cfg) is False
    assert policy_mod.is_leave_notice_enabled("100001", cfg) is False
    assert policy_mod.is_poke_group_eligible("100001", cfg) is False
    # Linked groups union
    assert policy_mod.get_linked_group_union("100", cfg) == ["100", "200"]
    # Command matcher recognizes / targets and distinguishes kh vs KH
    assert main_mod.KhPlugin._looks_like_kh_command("kh") is True
    assert main_mod.KhPlugin._looks_like_kh_command("KH") is True
    assert main_mod.KhPlugin._looks_like_kh_command("开合") is True
    assert main_mod.KhPlugin._looks_like_kh_command("换头大王") is True
    assert main_mod.KhPlugin._looks_like_kh_command("kh拉黑群 123456") is True
    assert main_mod.KhPlugin._looks_like_kh_command("help") is False
    assert main_mod.KhPlugin._looks_like_kh_command("status") is False


def test_recall_permission_policy() -> None:
    assert policy_mod.can_recall_tracked_message("requester_or_admin", "10", "10", False, "member") is True
    assert policy_mod.can_recall_tracked_message("requester_or_admin", "20", "10", False, "member") is False
    assert policy_mod.can_recall_tracked_message("requester_or_admin", "20", "10", False, "admin") is True
    assert policy_mod.can_recall_tracked_message("admin_only", "10", "10", False, "member") is False
    assert policy_mod.can_recall_tracked_message("admin_only", "10", "20", True, "member") is True
    assert policy_mod.can_recall_tracked_message("anyone", "99", "10", False, "member") is True


def test_fulltext_consent_gate_exact_hash(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path, {"message_stats_retain_text": True})
    gate = ft_mod.FulltextGate(cfg)
    assert gate.can_retain_text("100") is False
    # Write valid consent text with BOM + single trailing newline
    cfg.fulltext_path.write_bytes(("\ufeff" + ft_mod.CONSENT_TEXT + "\n").encode("utf-8"))
    assert hashlib.sha256(ft_mod.CONSENT_TEXT.encode("utf-8")).hexdigest() == ft_mod.FULLTEXT_HASH
    assert gate.is_consent_file_valid(force=True) is True
    assert gate.can_retain_text("100") is True
    # Double trailing newline MUST fail
    cfg.fulltext_path.write_text(ft_mod.CONSENT_TEXT + "\n\n", encoding="utf-8")
    assert gate.is_consent_file_valid(force=True) is False


def test_sqlite_identity_remarks_and_probe_write(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    db = db_mod.KhDatabase(cfg.db_path)
    db.open()
    try:
        for i in range(1, 5):
            db.append_identity_record(
                "100",
                "42",
                {"nickname": f"n{i}", "card": f"c{i}", "role": "member", "record_ts": 1700000000 + i},
                max_save_length=3,
            )
        hist = db.get_history("100", "42")
        assert [r["nickname"] for r in hist] == ["n2", "n3", "n4"]

        deleted, invalid = db.delete_records_by_indices("100", "42", [2, 9])
        assert deleted == [2]
        assert invalid == [9]
        assert [r["nickname"] for r in db.get_history("100", "42")] == ["n2", "n4"]

        db.add_remark("100", "42", "first")
        db.add_remark("100", "42", "second")
        assert db.delete_remark_by_index("100", "42", 1) is True
        assert [r["content"] for r in db.get_remarks("100", "42")] == ["second"]

        # Ensure probe_write NEVER downgrades user_version!
        ver_before = db.conn.execute("PRAGMA user_version").fetchone()[0]
        assert db.probe_write() is True
        ver_after = db.conn.execute("PRAGMA user_version").fetchone()[0]
        assert ver_before == ver_after == db_mod.CURRENT_SCHEMA_VERSION
    finally:
        db.close()


def test_avatar_store_dedup_orphan_and_path_traversal(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    db = db_mod.KhDatabase(cfg.db_path)
    db.open()
    avatars = av_mod.AvatarStore(cfg, db)
    try:
        raw = _make_png_bytes((200, 70, 90))
        h1 = avatars.save_avatar_bytes(raw)
        h2 = avatars.save_avatar_bytes(raw)
        assert h1 == h2
        assert avatars.path_for_hash(h1) is not None
        assert avatars.path_for_hash("../../etc/passwd") is None
        theme = av_mod.extract_theme_from_bytes(raw)
        assert theme["accentColor"].startswith("#")

        # Unreferenced avatar moves to orphans and gets deleted on clean
        res = avatars.scan_orphans()
        assert res["moved"] == 1
        assert avatars.list_orphans()["count"] == 1
        clean = avatars.clean_orphans()
        assert clean["deleted"] == 1
        assert avatars.list_orphans()["count"] == 0
    finally:
        db.close()


def test_stats_normalization_recall_coverage_and_wordcloud(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path, {"message_stats_retain_text": True})
    cfg.fulltext_path.write_text(ft_mod.CONSENT_TEXT, encoding="utf-8")
    gate = ft_mod.FulltextGate(cfg)
    db = db_mod.KhDatabase(cfg.db_path)
    db.open()
    avatars = av_mod.AvatarStore(cfg, db)
    bots = bots_mod.BotRegistry(cfg)
    rend = rend_mod.KhRenderer(cfg)
    rec = rec_mod.StatsRecorder(cfg, db, gate)
    wc = wc_mod.WordcloudService(cfg, db, avatars, bots, gate, rend)
    try:
        ev = {
            "message_type": "group",
            "group_id": 100001,  # blacklisted group MUST still record!
            "user_id": 123456,
            "self_id": 999999,
            "message_id": 777,
            "time": 1730000000,
            "sender": {"nickname": "Tester", "card": "测试员", "role": "member"},
            "message": [
                {"type": "text", "data": {"text": "今天疯狂星期四去吃烧烤疯狂星期四"}},
                {"type": "at", "data": {"qq": "654321"}},
            ],
        }
        item = se_mod.normalize_group_message(ev, cfg, gate)
        assert item is not None
        assert item["group_id"] == 100001
        assert item["text"] is not None
        assert rec._write_batch([item]) == 1

        # Verify wordcloud & dict reload
        cloud = wc.build_wordcloud_data(100001, 1729000000, 1731000000, min_count=1)
        assert any(w["text"] == "疯狂星期四" for w in cloud)
        added, _ = wc.update_dict("stopWords", "add", ["烧烤"])
        assert added == ["烧烤"]
        cloud2 = wc.build_wordcloud_data(100001, 1729000000, 1731000000, min_count=1)
        assert not any(w["text"] == "烧烤" for w in cloud2)
        wc.update_dict("stopWords", "del", ["烧烤"])

        # Recall scrubs text & prevents re-insert
        rec.recall(100001, 777)
        assert db.query_one("SELECT COUNT(*) AS c FROM message_texts")["c"] == 0
        rec._write_batch([item])
        assert db.query_one("SELECT COUNT(*) AS c FROM message_texts")["c"] == 0

        # Coverage merge & gaps
        cov_mod.record_coverage(db, 100001, "metrics", 100, 200)
        cov_mod.record_coverage(db, 100001, "metrics", 180, 300)
        gaps = cov_mod.gaps_for(0, 400, cov_mod.coverage_rows(db, 100001, "metrics", 400))
        assert gaps == [{"from_at": 0, "to_at": 100}, {"from_at": 300, "to_at": 400}]

        # Bots exclusion SQL & mosaic
        bots.add(654321, "botA", "admin")
        sql = bots.not_bot_sql("user_id")
        assert "654321" in sql
        mosaic = bots_mod.build_qq_mosaic("654321")
        assert mosaic["width"] > 0 and len(mosaic["cells"]) > 0
    finally:
        db.close()


def test_poke_cooldown_guess_images_and_ssrf(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path, {"poke_cooldown_seconds": 30, "poke_cooldown_messages": 2})
    db = db_mod.KhDatabase(cfg.db_path)
    db.open()
    avatars = av_mod.AvatarStore(cfg, db)
    rend = rend_mod.KhRenderer(cfg)
    hr = hist_mod.HistoryRenderer(cfg, db, avatars, rend)
    tracker = importlib.import_module(f"{pkg}.core.tracker").MessageTracker(db)
    poke = poke_mod.PokeService(cfg, db, hr, tracker)
    try:
        r1 = poke._try_reserve("100", "1", "2")
        assert r1 is not None
        poke._commit(r1)
        # Immediate retry blocked by cooldown
        assert poke._try_reserve("100", "1", "2") is None
        # Recall with mismatched token does NOT clear cooldown
        poke.mark_recalled("100", "2", "wrong-token")
        assert poke._try_reserve("100", "1", "2") is None
        # Recall with matching token clears target cooldown
        poke.mark_recalled("100", "2", r1["token"])

        raw = _make_png_bytes((40, 120, 220))
        crop = guess_mod.render_crop_webp(raw, (10, 10, 60, 60))
        mosaic = guess_mod.render_mosaic_webp(raw)
        reveal = guess_mod.render_reveal_webp(raw, [(10, 10, 60, 60)])
        assert crop and mosaic and reveal
        assert "主色调" in guess_mod.describe_avatar_color(raw)

        # Ensure bundled font CSS actually loaded roboto/noto slices AND emoji unicode-ranges!
        css = rend.bundled_font_css()
        assert "noto-sans-sc-" in css
        assert "roboto-" in css
        assert "U+1f600-1f644" in css
        assert "unicode-range:;" not in css

        # SSRF guard blocks loopback & private IPs
        assert onebot_mod.is_safe_public_url("http://127.0.0.1/secret") is False
        assert onebot_mod.is_safe_public_url("http://localhost:6185/") is False
        assert onebot_mod.is_safe_public_url("file:///etc/passwd") is False
    finally:
        db.close()


def test_backfill_uses_real_seq_order_and_message_seq_anchor(tmp_path: Path) -> None:
    import asyncio
    import time

    bf_mod = importlib.import_module(f"{pkg}.services.stats_backfill")
    cfg = _make_cfg(tmp_path)
    db = db_mod.KhDatabase(cfg.db_path)
    db.open()
    gate = ft_mod.FulltextGate(cfg)
    rec = rec_mod.StatsRecorder(cfg, db, gate)
    svc = bf_mod.BackfillService(cfg, db, rec, gate)
    now = int(time.time())

    # Simulate NapCat: message_seq is a random/signed int32 hash (NOT monotonic!),
    # while real_seq is the true monotonically increasing group sequence number.
    page1 = [
        {"message_id": 100003, "message_seq": 100003, "real_seq": "1003", "time": now - 60, "user_id": 10, "message": [{"type": "text", "data": {"text": "newest"}}]},
        {"message_id": 9000000, "message_seq": 9000000, "real_seq": "1002", "time": now - 120, "user_id": 10, "message": [{"type": "text", "data": {"text": "mid"}}]},
        {"message_id": -555555, "message_seq": -555555, "real_seq": "1001", "time": now - 180, "user_id": 10, "message": [{"type": "text", "data": {"text": "p1_oldest"}}]},
    ]
    page2 = [
        {"message_id": -555555, "message_seq": -555555, "real_seq": "1001", "time": now - 180, "user_id": 10, "message": [{"type": "text", "data": {"text": "p1_oldest"}}]},
        {"message_id": 7777777, "message_seq": 7777777, "real_seq": "1000", "time": now - 10 * 86400, "user_id": 10, "message": [{"type": "text", "data": {"text": "older_than_window"}}]},
    ]
    calls: list[dict] = []

    class _FakeNapCat:
        async def call_action(self, action, **params):
            if action == "get_version_info":
                return {"app_name": "NapCat.Onebot"}
            if action == "get_group_msg_history":
                calls.append(dict(params))
                if "message_seq" not in params:
                    return {"messages": page1}
                assert params["message_seq"] == -555555
                return {"messages": page2}
            return None

    async def _fast_sleep(_sec):
        return None

    try:
        orig_sleep = bf_mod.asyncio.sleep
        bf_mod.asyncio.sleep = _fast_sleep
        try:
            res = asyncio.run(svc.backfill_group(_FakeNapCat(), 100002, days=7, force=False, max_pages=5))
        finally:
            bf_mod.asyncio.sleep = orig_sleep

        assert res["ok"] is True
        assert res["pages"] == 2
        assert res["inserted"] == 4
        assert len(calls) == 2
        assert "message_seq" not in calls[0]
        assert calls[1]["message_seq"] == -555555
        # Must NOT have falsely recorded a history_floor!
        assert db.query_one("SELECT * FROM history_floor WHERE group_id = 100002") is None

        # A stalled full page (next_order >= before_order) MUST abort instead of poisoning history_floor
        stalled_calls = 0

        class _StalledNapCat:
            async def call_action(self, action, **params):
                nonlocal stalled_calls
                if action == "get_version_info":
                    return {"app_name": "NapCat.Onebot"}
                if action == "get_group_msg_history":
                    stalled_calls += 1
                    return {"messages": page1}
                return None

        bf_mod.asyncio.sleep = _fast_sleep
        try:
            res2 = asyncio.run(svc.backfill_group(_StalledNapCat(), 999999, days=7, force=False, max_pages=5))
        finally:
            bf_mod.asyncio.sleep = orig_sleep
        assert res2["ok"] is False
        assert stalled_calls == 2
        assert db.query_one("SELECT * FROM history_floor WHERE group_id = 999999") is None
    finally:
        db.close()


def test_backfill_checkpoint_resume_and_adaptive_page_size(tmp_path: Path) -> None:
    import asyncio
    import time

    bf_mod = importlib.import_module(f"{pkg}.services.stats_backfill")
    cov_mod_local = importlib.import_module(f"{pkg}.services.stats_coverage")
    cfg = _make_cfg(tmp_path)
    db = db_mod.KhDatabase(cfg.db_path)
    db.open()
    gate = ft_mod.FulltextGate(cfg)
    rec = rec_mod.StatsRecorder(cfg, db, gate)
    svc = bf_mod.BackfillService(cfg, db, rec, gate)
    now = int(time.time())

    # Part 1: Verify adaptive page_size backoff on timeout, recovery on success, and cap after 2 timeouts.
    sizer = bf_mod._AdaptivePageSizer(bf_mod._MANUAL_NAPCAT_LADDER, bf_mod._MANUAL_NAPCAT_START)
    assert sizer.current == 1000
    can_retry, nxt = sizer.on_timeout(100)
    assert can_retry is True and nxt == 500
    assert sizer.on_success(100) == 1000  # 1 clean page at <1000 steps back up
    assert sizer.on_success(100) is None  # >=1000 requires 2 clean pages
    assert sizer.on_success(100) == 2000
    assert sizer.on_timeout(100)[1] == 1000
    assert sizer.on_success(100) is None
    assert sizer.on_success(100) == 2000
    assert sizer.on_timeout(100)[1] == 1000  # 2nd timeout at 2000 caps max <= 1000
    assert sizer.on_success(100) is None
    assert sizer.on_success(100) is None
    assert sizer.current == 1000

    # Part 2: Verify checkpoint persistence + resume across two runs + v1.1.1 boundary bootstrap.
    def _msg(real_seq: int, msg_seq: int, ts: int) -> dict:
        return {
            "message_id": msg_seq,
            "message_seq": msg_seq,
            "real_seq": str(real_seq),
            "time": ts,
            "user_id": 10,
            "message": [{"type": "text", "data": {"text": f"m{real_seq}"}}],
        }

    # Pre-seed a v1.1.1-style covered window [now-2d, now] with oldest msg at real_seq=500, message_seq=-42
    boundary_ts = now - 2 * 86400
    seed_item = se_mod.normalize_group_message(
        {**_msg(500, -42, boundary_ts), "group_id": 200, "message_type": "group"}, cfg, gate
    )
    assert seed_item is not None
    rec._write_batch([seed_item])
    cov_mod_local.record_coverage(db, 200, "metrics", boundary_ts, now, source="backfill")

    calls: list[dict] = []

    class _DeepNapCat:
        async def call_action(self, action, **params):
            if action == "get_version_info":
                return {"app_name": "NapCat.Onebot"}
            if action == "get_group_msg_history":
                calls.append(dict(params))
                seq = params.get("message_seq")
                if seq == -42:
                    # First resume hits transient timeout once, then succeeds on retry with smaller page_size
                    if len(calls) == 1:
                        raise asyncio.TimeoutError()
                    return {"messages": [_msg(500, -42, boundary_ts), _msg(499, 9001, boundary_ts - 86400)]}
                if seq == 9001:
                    # Next run MUST jump directly to saved checkpoint 9001 (skipping -42 and latest!)
                    return {"messages": [_msg(499, 9001, boundary_ts - 86400), _msg(498, 9002, now - 8 * 86400)]}
                raise AssertionError(f"unexpected anchor: {params}")
            return None

    async def _fast_sleep(_sec):
        return None

    try:
        orig_sleep = bf_mod.asyncio.sleep
        bf_mod.asyncio.sleep = _fast_sleep
        try:
            # Run 1: max_pages=1 should bootstrap from boundary msg (-42), backoff on timeout (1000->500),
            # fetch page ending at 9001, and save gap_scan checkpoint.
            res1 = asyncio.run(svc.backfill_group(_DeepNapCat(), 200, days=7, max_pages=1))
            assert res1["ok"] is True
            assert res1["pages"] == 1
            assert res1["resumed"] is True
            assert calls[0]["message_seq"] == -42 and calls[0]["count"] == 1000
            assert calls[1]["message_seq"] == -42 and calls[1]["count"] == 500
            assert svc._load_cursor(200, 0)["anchor"] == 9001

            # Run 2: MUST resume straight from saved cursor 9001 without touching latest or -42!
            res2 = asyncio.run(svc.backfill_group(_DeepNapCat(), 200, days=7, max_pages=3))
            assert res2["ok"] is True
            assert res2["pages"] == 1
            assert res2["resumed"] is True
            assert calls[2]["message_seq"] == 9001
            assert res2["oldest_at"] == now - 8 * 86400
        finally:
            bf_mod.asyncio.sleep = orig_sleep

        # Part 3: Expired anchor falls back to latest instead of failing or poisoning floor.
        expired_calls: list[dict] = []

        class _ExpiredAnchorNapCat:
            async def call_action(self, action, **params):
                if action == "get_version_info":
                    return {"app_name": "NapCat.Onebot"}
                if action == "get_group_msg_history":
                    expired_calls.append(dict(params))
                    if params.get("message_seq") == 12345:
                        raise RuntimeError("消息不存在")
                    return {"messages": [_msg(10, 888, now - 10 * 86400)]}
                return None

        svc._save_cursor(300, 0, 12345, 50, boundary_ts)
        cov_mod_local.record_coverage(db, 300, "metrics", boundary_ts, now, source="backfill")
        bf_mod.asyncio.sleep = _fast_sleep
        try:
            res3 = asyncio.run(svc.backfill_group(_ExpiredAnchorNapCat(), 300, days=7, max_pages=3))
        finally:
            bf_mod.asyncio.sleep = orig_sleep
        assert res3["ok"] is True
        assert expired_calls[0].get("message_seq") == 12345
        assert "message_seq" not in expired_calls[1]
    finally:
        db.close()


def test_guess_member_three_tier_active_pool(tmp_path: Path) -> None:
    import asyncio
    import time

    cfg = _make_cfg(
        tmp_path,
        {
            "guess_window_days": 7,
            "guess_pool_size": 5,
            "guess_use_honor": True,
            "user_blacklist": ["777"],
        },
    )
    db = db_mod.KhDatabase(cfg.db_path)
    db.open()
    avatars = av_mod.AvatarStore(cfg, db)
    bots = bots_mod.BotRegistry(cfg)
    bots.add(888, "KnownBot", "admin")
    rec = rec_mod.StatsRecorder(cfg, db, ft_mod.FulltextGate(cfg))
    svc = guess_mod.GuessMemberService(cfg, db, avatars, bots)
    now = int(time.time())
    try:
        # Insert 1 active regular in SQLite (Tier 1)
        item = se_mod.normalize_group_message(
            {
                "message_type": "group",
                "group_id": 100,
                "user_id": 101,
                "self_id": 999,
                "message_id": 1,
                "time": now - 3600,
                "sender": {"nickname": "TopTalker"},
                "message": [{"type": "text", "data": {"text": "hi"}}],
            },
            cfg,
            ft_mod.FulltextGate(cfg),
        )
        assert item is not None
        rec._write_batch([item])

        class _FakeBot:
            async def call_action(self, action, **params):
                if action == "get_group_member_list":
                    return [
                        {"user_id": 101, "nickname": "TopTalker", "level": 50, "last_sent_time": now - 3600},
                        {"user_id": 201, "nickname": "DragonKing", "level": 40, "last_sent_time": now - 5000},
                        {"user_id": 202, "nickname": "FireMember", "level": 20, "last_sent_time": now - 8000},
                        {"user_id": 301, "nickname": "HighLvActive", "level": 99, "last_sent_time": now - 86400},
                        {"user_id": 302, "nickname": "LowLvPasser", "level": 1, "last_sent_time": now - 60},
                        {"user_id": 303, "nickname": "MidLvActive", "level": 35, "last_sent_time": now - 7200},
                        {"user_id": 777, "nickname": "Blacklisted", "level": 100, "last_sent_time": now - 10},
                        {"user_id": 888, "nickname": "KnownBot", "level": 100, "last_sent_time": now - 10},
                        {"user_id": 999, "nickname": "SelfBot", "level": 100, "last_sent_time": now - 10},
                    ]
                if action == "get_group_honor_info":
                    assert params.get("type") == "all"
                    return {
                        "current_talkative": {"user_id": 201, "nickname": "DragonKing"},
                        "performer_list": [
                            {"user_id": 202, "nickname": "FireMember"},
                            {"user_id": 888, "nickname": "KnownBot"},
                        ],
                    }
                return None

        cands, label = asyncio.run(svc._pick_candidates(_FakeBot(), "100", self_id="999"))
        ids = [c["user_id"] for c in cands]
        # Tier 1: 101; Tier 2: 201, 202 (888 excluded as bot); Tier 3: 301 (lv99), 303 (lv35) beat 302 (lv1)!
        assert ids == ["101", "201", "202", "301", "303"]
        assert "近7天发言 1 人" in label
        assert "群荣誉 2 人" in label
        assert "近期活跃 2 人" in label
    finally:
        db.close()


def test_all_12_jinja_templates_render(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    rend = rend_mod.KhRenderer(cfg)
    samples = {
        "bots.html": {
            "bots": [{"index": 1, "id": "123", "displayId": "不在本群", "name": "Bot", "initial": "B", "avatar": "", "masked": True, "mosaic": bots_mod.build_qq_mosaic("123"), "added": "2026-01-01"}],
            "total": 1, "bodyScale": "", "footer": "f",
        },
        "chat.html": {
            "history": [{"isSystemMessage": True, "content": "sys"}, {"isSystemMessage": False, "avatar": "", "nickname": "A", "badgeText": "LV1", "badgeColor": "#ccc", "badgeTextColor": "#fff", "content": "<b>hi</b>"}],
            "groupName": "G", "bodyScale": "", "footer": "f",
        },
        "gaps.html": {
            "groupId": "1", "groupName": "G", "days": 3, "rangeText": "近3天",
            "coverageText": "90%", "gapCount": 1, "gapTotalText": "1小时", "maxGapText": "1小时",
            "bars": [{"kind": "cover", "left": 0, "width": 80}], "dayRows": [{"label": "12-26", "coverage": 90, "gaps": 1}],
            "gaps": [{"when": "a~b", "duration": "1小时", "messages": 0}], "moreGapText": "", "autoNote": "n", "bodyScale": "", "footer": "f",
        },
        "help.html": {
            "pluginName": "kh", "title": "t", "subtitle": "s", "sections": [{"title": "S", "items": ["<code>/kh</code>"]}], "bodyScale": "", "footer": "f",
        },
        "profile-avatar.html": {
            "displayName": "A", "displayTitle": "头像时长查询", "targetUid": "1", "avatarUrl": "", "durationStr": "1天",
            "startTimeStr": "2026-01-01", "avatarBorderColor": "#ddd", "durationCardBg": "#eee", "durationCardBorder": "#ccc",
            "historyAvatarPositions": [{"avatar": "", "leftPx": 0, "hiddenCount": 0, "avatarPalette": {"avatarBorderColor": "#ddd"}}],
            "historyTrackHeight": 82, "bodyScale": "", "footer": "f",
        },
        "rank.html": {
            "groupName": "G", "title": "换头大王", "subtitleExtra": "sub", "limit": 50, "rankType": "avatar",
            "list": [{"uid": "1", "displayName": "A", "score": 3, "displayScore": "3次", "isLeft": False, "promoted": True, "originalRank": 1, "barWidth": 100, "avatar": "", "showSilenceMarker": True, "silenceMarkerLeft": 50}],
            "hasSilenceMarker": True, "bodyScale": "", "footer": "f",
        },
        "rhythm.html": {
            "title": "作息", "subtitle": "s", "single": True,
            "columns": [{"key": "night", "title": "熬夜榜", "hint": "h", "items": [{"rank": 1, "name": "A", "avatar": "", "score": 50, "scoreText": "50%", "detail": "d"}]}],
            "bodyScale": "", "footer": "f",
        },
        "stats-group.html": {
            "groupId": "1", "groupName": "G", "rangeText": "近30天", "startDate": "2026-11-27", "endDate": "2026-12-27",
            "total": 10, "totalText": "10", "chars": 100, "charsText": "100", "avgChars": 10, "activeDays": 5, "totalDays": 30, "activeRate": "16.7%",
            "coverageRate": "80%", "trend": "+10%", "types": [{"name": "文字", "percent": 100, "color": "#38bdf8"}],
            "lengthDistribution": [{"label": "1-4字", "percent": 50}],
            "ranking": [{"rank": 1, "name": "A", "avatar": "", "count": 10, "countText": "10", "charsText": "100", "barWidth": 100}],
            "powerTiers": [{"name": "核心", "percent": 100, "color": "#38bdf8"}], "powerSummary": "1人",
            "bestPairs": [{"leftName": "A", "rightName": "B", "leftAvatar": "", "rightAvatar": "", "count": 2, "leftWidth": 50, "rightWidth": 50}],
            "rhythm": {"night": [{"rank": 1, "name": "A", "avatar": "", "score": 50, "scoreText": "50%"}], "early": [], "health": []},
            "peakDay": {"date": "12-26", "count": 5},
            "highlights": {"peakHour": {"time": "12-26 22时", "count": 3}, "peakImage": {"date": "12-26", "count": 1}, "streak": {"days": 2}},
            "chartDataJson": json.dumps({"total": 10, "hours": [1]*24, "workdayHours": [1]*24, "weekendHours": [1]*24, "weekdayHours": [[1]*24]*7, "days60": [{"date": "12-26", "missing": False, "hours": [1]*24}]*60, "calendarMonths": [{"name": "12月", "startWd": 2, "days": [1]*31}], "wordCloud": {"words": [{"text": "hello", "count": 5}]}}),
            "footer": "f",
        },
        "stats-member.html": {
            "groupId": "1", "groupName": "G", "nickname": "A", "avatar": "", "rangeText": "近30天", "startDate": "2026-11-27", "endDate": "2026-12-27",
            "total": 10, "totalText": "10", "chars": 100, "charsText": "100", "avgChars": 10, "dailyAvg": 0.3,
            "activeDays": 5, "totalDays": 30, "activeRate": "16.7%", "rank": 1, "shareText": "100%", "trend": "+10%",
            "tags": [{"name": "群友", "class": "tag-blue"}], "types": [{"name": "文字", "percent": 100, "color": "#38bdf8"}],
            "lengthDistribution": [{"label": "1-4字", "percent": 100}],
            "myInteractions": [{"name": "B", "avatar": "", "count": 1, "barWidth": 100, "mutual": True}],
            "interactionsToMe": [{"name": "B", "avatar": "", "count": 1, "barWidth": 100, "mutual": True}],
            "rhythm": {"night": {"rank": 1, "total": 1, "score": 50, "scoreText": "50%", "detail": "d"}, "early": {"rank": 1, "total": 1, "score": 0, "scoreText": "0%", "detail": "d"}, "health": {"rank": 1, "total": 1, "score": 70, "scoreText": "70分", "detail": "d"}},
            "peakDay": {"count": 5},
            "highlights": {"peakHour": {"time": "12-26 22时", "count": 3}, "peakImage": {"date": "12-26", "count": 1}, "streak": {"days": 2}},
            "chartDataJson": json.dumps({"total": 10, "hours": [1]*24, "groupHours": [2]*24, "workdayHours": [1]*24, "weekendHours": [1]*24, "weekdayHours": [[1]*24]*7, "days60": [{"date": "12-26", "missing": False, "hours": [1]*24}]*60, "calendarMonths": [{"name": "12月", "startWd": 2, "days": [1]*31}], "radar": {"talk": 0.5, "depth": 0.5, "face": 0.5, "night": 0.5, "interact": 0.5}, "radarAvg": {"talk": 0.4, "depth": 0.4, "face": 0.4, "night": 0.4, "interact": 0.4}, "wordCloud": {"words": [{"text": "hello", "count": 5}]}}),
            "footer": "f",
        },
        "stats-relation.html": {
            "target": "G", "stats": "s", "people": 2, "total": 2, "kinds": {"at": 1, "reply": 1},
            "nodes": [
                {"index": 0, "id": "1001", "name": "A", "avatar": "", "accentColor": "#333", "color": "#333", "in": 1, "out": 1, "total": 2, "focus": False},
                {"index": 1, "id": "1002", "name": "B", "avatar": "", "accentColor": "#666", "color": "#666", "in": 1, "out": 1, "total": 2, "focus": False},
            ],
            "lines": [{"from": "1001", "to": "1002", "n": 1}, {"from": "1002", "to": "1001", "n": 1}],
            "mutual": [{"a": "1001", "b": "1002", "aName": "A", "bName": "B", "aAvatar": "", "bAvatar": "", "aColor": "#333", "bColor": "#666", "nA": 1, "nB": 1, "n": 2}],
            "footer": "f",
        },
        "version.html": {
            "pluginName": "kh", "releases": [{"version": "1.0.0", "date": "2026-12-27", "highlights": ["ok"]}], "bodyScale": "", "footer": "f",
        },
        "wordcloud.html": {
            "mode": "wordcloud", "title": "t", "subtitle": "s", "totalCount": 5, "userCount": 0, "keyword": "", "rankLimit": 20,
            "wordRank": [{"rank": 1, "text": "hello", "count": 5, "barWidth": 100}], "keywordRank": [],
            "cloudJson": json.dumps([{"text": "hello", "count": 5, "weight": 1.0}]), "footer": "f",
        },
    }
    rendered: dict[str, str] = {}
    for name, ctx in samples.items():
        html = rend.render_html(name, ctx)
        assert len(html) > 200, f"template {name} rendered too short"
        assert "KHUnified" in html
        rendered[name] = html
    # Regression checks for Jinja2 .length bugs and CSS class mismatches
    assert "还没有加入任何人机" not in rendered["bots.html"]
    assert 'class="row"' in rendered["bots.html"]
    assert "这段时间没有空洞" not in rendered["gaps.html"]
    assert 'class="gap-item"' in rendered["gaps.html"]
    assert 'class="bar cover"' in rendered["gaps.html"]
    assert 'class="history-track"' in rendered["profile-avatar.html"]
    assert '<h1 class="title">熬夜榜</h1>' in rendered["rhythm.html"]
    assert '<ul class="notes">' in rendered["version.html"]
    assert ".bar.qq_asc" in rendered["rank.html"]
    assert ".bar.qq_desc" in rendered["rank.html"]


def test_stats_analytics_chart_data_schema_and_limits(tmp_path: Path) -> None:
    import asyncio
    import time

    cfg = _make_cfg(tmp_path)
    db = db_mod.KhDatabase(cfg.db_path)
    try:
        analytics_mod = importlib.import_module(f"{pkg}.services.stats_analytics")
        avatars = av_mod.AvatarStore(cfg, db)
        bots = bots_mod.BotRegistry(cfg)
        fg = ft_mod.FulltextGate(cfg)
        rend = rend_mod.KhRenderer(cfg)
        wc = wc_mod.WordcloudService(cfg, db, avatars, bots, fg, rend)
        svc = analytics_mod.StatsAnalyticsService(cfg, db, avatars, bots, fg, wc, rend)

        now = int(time.time())
        gid = 100
        # Seed 12 members so Top10 and Top5 limits are exercised, plus a mutual pair
        for idx in range(1, 13):
            uid = 1000 + idx
            n_msgs = 25 if idx == 1 else (5 if idx <= 3 else 1)
            for m in range(n_msgs):
                ts = now - (m * 3600) - (idx * 10)
                dt_i = int(time.strftime("%Y%m%d", time.localtime(ts)))
                hr_i = int(time.strftime("%Y%m%d%H", time.localtime(ts)))
                db.execute(
                    """
                    INSERT INTO messages(group_id, user_id, dedupe_key, occurred_at, local_date, local_hour, local_month,
                        primary_type, text_chars, image_count, face_count, emoji_count, at_count, reply_count, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 'text', 10, 0, 0, 0, 1, 0, ?)
                    """,
                    (gid, uid, f"k-{uid}-{m}", ts, dt_i, hr_i, dt_i // 100, now),
                )
        # User 1001 mentions 1002..1008; user 1002 only mentions 1001 once (still mutual!)
        d_now = int(time.strftime("%Y%m%d", time.localtime(now)))
        row_id = 1
        for target_idx in range(2, 9):
            db.execute(
                "INSERT INTO message_mentions(message_row_id, group_id, user_id, kind, target_id, occurred_at, local_date, n) VALUES (?, ?, 1001, 'at', ?, ?, ?, ?)",
                (row_id, gid, 1000 + target_idx, now - 60, d_now, 10 - target_idx),
            )
            row_id += 1
        db.execute(
            "INSERT INTO message_mentions(message_row_id, group_id, user_id, kind, target_id, occurred_at, local_date, n) VALUES (?, ?, 1002, 'reply', 1001, ?, ?, 1)",
            (row_id, gid, now - 30, d_now),
        )
        row_id += 1
        # Add 6 filler senders to 1001 so 1002 sits outside Top 5 of in_rows
        for sender_idx in range(3, 9):
            db.execute(
                "INSERT INTO message_mentions(message_row_id, group_id, user_id, kind, target_id, occurred_at, local_date, n) VALUES (?, ?, ?, 'at', 1001, ?, ?, 5)",
                (row_id, gid, 1000 + sender_idx, now - 40, d_now),
            )
            row_id += 1
        db.execute(
            "INSERT INTO stats_coverage(group_id, kind, from_at, to_at, source, updated_at) VALUES (?, 'metrics', ?, ?, 'live', ?)",
            (gid, now - 10 * 86400, now, now),
        )

        captured: list[tuple[str, dict]] = []

        async def _fake_screenshot(tmpl_name, data, **kwargs):
            captured.append((tmpl_name, data))
            return b"PNG"

        rend.screenshot = _fake_screenshot  # type: ignore[method-assign]

        asyncio.run(svc.render_member_stats(gid, "TestGroup", 1001, days=30))
        asyncio.run(svc.render_group_stats(gid, "TestGroup", days=30))

        m_name, m_data = captured[0]
        g_name, g_data = captured[1]
        assert m_name == "stats-member.html"
        assert g_name == "stats-group.html"

        assert m_data["activeRate"].endswith("%")
        assert m_data["shareText"].endswith("%")
        assert len(m_data["myInteractions"]) == 5
        assert len(m_data["interactionsToMe"]) == 5
        # 1002 only replied once (outside Top 5 incoming) but must still be flagged mutual
        peer_1002 = next(it for it in m_data["myInteractions"] if it["name"] == "1002")
        assert peer_1002["mutual"] is True
        assert all(t["class"] != "tag-rose" for t in m_data["tags"])

        m_chart = json.loads(m_data["chartDataJson"])
        assert m_chart["total"] == 25
        assert len(m_chart["hours"]) == 24
        assert len(m_chart["groupHours"]) == 24
        assert len(m_chart["workdayHours"]) == 24
        assert len(m_chart["weekendHours"]) == 24
        assert len(m_chart["weekdayHours"]) == 7 and all(len(r) == 24 for r in m_chart["weekdayHours"])
        assert len(m_chart["days60"]) == 60
        assert set(m_chart["days60"][0].keys()) == {"date", "missing", "hours"}
        assert len(m_chart["days60"][0]["hours"]) == 24
        assert len(m_chart["calendarMonths"]) == 12
        assert set(m_chart["calendarMonths"][0].keys()) == {"name", "startWd", "days"}
        assert set(m_chart["radar"].keys()) == {"talk", "depth", "face", "night", "interact"}
        assert set(m_chart["radarAvg"].keys()) == {"talk", "depth", "face", "night", "interact"}
        assert "words" in m_chart["wordCloud"]

        assert g_data["activeRate"].endswith("%")
        assert g_data["coverageRate"].endswith("%")
        assert len(g_data["ranking"]) == 10
        g_chart = json.loads(g_data["chartDataJson"])
        assert g_chart["total"] == g_data["total"]
        assert len(g_chart["days60"]) == 60
        assert len(g_chart["calendarMonths"]) == 12
        assert "words" in g_chart["wordCloud"]

        # Relation graph KPI consistency: kinds.at + kinds.reply == total (subgraph edges)
        asyncio.run(svc.render_relation_graph(gid, "TestGroup", days=30, limit=5))
        r_name, r_data = captured[2]
        assert r_name == "stats-relation.html"
        assert r_data["kinds"]["at"] + r_data["kinds"]["reply"] == r_data["total"]

        # Gap report rangeText should show actual time window (not duplicated "最近 3 天")
        gap_svc = cov_mod.GapReportService(cfg, db, rend)
        gap_data = gap_svc.build_gap_report(gid, "TestGroup", days=3)
        assert "→" in gap_data["rangeText"]
        assert "最近" not in gap_data["rangeText"]
        assert all(b["kind"] in ("cover", "gap") for b in gap_data["bars"])
    finally:
        db.close()
