"""运行预算与插件接线回归。仅使用临时文件、合成字节、可控消息及本机服务。"""

import asyncio
import importlib
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from .support import (
    Config,
    Event,
    StarTools,
    api_module,
    auth,
    fake_cookie,
    fake_query,
    main_module,
)

runtime = importlib.import_module("_ncm_test_plugin.core.runtime")


class LimitsTests(unittest.TestCase):
    def test_schema_defaults_and_invalid_config_do_not_leak(self):
        root = Path(__file__).resolve().parents[1]
        schema = json.loads((root / "_conf_schema.json").read_text(encoding="utf-8"))
        for key, value in vars(runtime.Limits({})).items():
            self.assertEqual(schema[key]["type"], "int")
            self.assertEqual(schema[key]["default"], value, key)
        with self.assertLogs("ncm-tests", "WARNING") as captured:
            limits = runtime.Limits(
                {
                    "render_workers": fake_cookie("secret"),
                    "task_timeout": False,
                    "download_concurrency": "1",
                    "cache_ttl": -1,
                    "max_tasks": 999999,
                    "user_rate_limit": 0,
                }
            )
        self.assertEqual(limits.task_timeout, 55)
        self.assertEqual(limits.download_concurrency, 1)
        self.assertEqual(limits.max_tasks, 16)
        self.assertEqual(limits.render_workers, 2)
        self.assertEqual(limits.cache_ttl, 3600)
        self.assertEqual(limits.user_rate_limit, 0)
        self.assertNotIn("secret", str(captured.output))

    def test_both_windows_are_atomic_and_rejects_do_not_extend_them(self):
        limiter = runtime.RateLimiter(
            runtime.Limits(
                {"rate_window": 10, "user_rate_limit": 1, "group_rate_limit": 1}
            )
        )
        limiter.admit("one", "alice", "red", 0)
        with self.assertRaisesRegex(runtime.Rejected, "你点歌.*9 秒"):
            limiter.admit("one", "alice", "blue", 1)
        with self.assertRaisesRegex(runtime.Rejected, "本群.*8 秒"):
            limiter.admit("one", "bob", "red", 2)
        limiter.admit("one", "bob", "blue", 2)  # 两次拒绝均没有消耗另一个维度
        limiter.admit("two", "alice", "red", 3)
        limiter.admit("one", "alice", "red", 10)
        limiter.prune(20)
        self.assertFalse(limiter._buckets)

    def test_key_capacity_fails_closed_and_disabled_dimensions_allocate_nothing(self):
        limits = runtime.Limits({"group_rate_limit": 0})
        limiter = runtime.RateLimiter(limits)
        limiter.MAX_KEYS = 1
        limiter.admit("one", "alice", "red", 0)
        with self.assertRaisesRegex(runtime.Rejected, "繁忙"):
            limiter.admit("one", "bob", "red", 1)
        limiter.admit("one", "bob", "red", 60)
        limiter.prune(120)
        limits.user_rate_limit = 0
        limiter.admit("one", "charlie", "green", 120)
        self.assertFalse(limiter._buckets)


class Message(Event):
    def __init__(self, user="100", group="1", text=""):
        super().__init__()
        self.user, self.group, self.message_str = user, group, text
        self.unified_msg_origin = (
            f"demo:GroupMessage:{group}" if group else f"demo:FriendMessage:{user}"
        )
        self.stop_event = Mock()

    def get_sender_id(self):
        return self.user

    def get_group_id(self):
        return self.group


async def collect(handler):
    return "\n".join([line async for line in handler])


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = Config(
            ncm_web_enabled=False,
            meting_enabled=False,
            ncm_outer_enabled=False,
            send_mode="card",
            send_play_card=False,
            send_comment_card=False,
            send_lyrics_forward=False,
            download_concurrency=1,
        )
        with patch.object(StarTools, "get_data_dir", return_value=Path(tmp.name)):
            p = self.plugin = main_module.NcmPlayerPlugin(None, self.cfg)
        self.addAsyncCleanup(p.terminate)
        self.song = api_module.Song(12, "fixture", "artist")
        self.play = api_module.PlayInfo(
            "https://media.invalid/song" + fake_query(), source="web"
        )
        p.api.search = AsyncMock(return_value=[self.song])
        p.renderer.render_selection = Mock(return_value="selection.png")
        p.sender.send = AsyncMock(return_value="卡片")

        async def candidates(*args):
            yield self.play

        p.api.iter_play_info = Mock(side_effect=candidates)

    async def test_all_entry_points_share_quotas_and_followup_is_already_paid(self):
        p = self.plugin
        p.limits.user_rate_limit = p.limits.group_rate_limit = 1
        event = Message(text="我想听测试")
        await p.listen_keyword(event)
        self.assertIsNotNone(p._get_pending(event))
        self.assertIn(
            "你点歌", await collect(p.cmd_play_first(Message(group="2"), "test"))
        )
        self.assertIn("本群", await p.search_songs(Message(user="200"), "test"))
        self.assertIn("你点歌", await p.play_song(Message(group=""), "test"))
        self.assertIsNotNone(p._get_pending(event))
        self.assertIn("音乐分享卡片", await p.play_song(event, index=1))
        self.assertIsNone(p._get_pending(event))
        self.assertIn(
            "音乐分享卡片", await p.play_song(Message(user="200", group=""), "test")
        )
        self.assertEqual(p.api.search.await_count, 2)
        self.assertEqual(p.runtime.counts["rejected"], 3)
        self.assertEqual(p.runtime.counts["card"], 2)

    async def test_busy_rejection_keeps_menu_and_does_not_charge(self):
        p = self.plugin
        p.limits.max_tasks = p.limits.user_rate_limit = 1
        ev = Message()
        await p.search_songs(ev, "menu")
        started = asyncio.Event()

        async def stalled(*args, **kwargs):
            started.set()
            await asyncio.Event().wait()

        p.api.search.side_effect = stalled
        task = asyncio.create_task(p.play_song(Message("200"), "hold"))
        await asyncio.wait_for(started.wait(), 2)
        self.assertIn("繁忙", await p.play_song(ev, index=1))
        self.assertIn("繁忙", await p.play_song(Message("300"), "wait"))
        self.assertTrue(p._get_pending(ev))
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        p.api.search.side_effect = None
        self.assertIn("卡片", await p.play_song(ev, index=1))
        self.assertIn("卡片", await p.play_song(Message("300"), "retry"))
        self.assertFalse(p.runtime.jobs)
        self.assertFalse(p._selection_requests)

    async def test_pending_capacity_cancels_only_oldest_timer(self):
        p = self.plugin
        p.limits.pending_limit = 1
        a, b = Message(), Message("200")
        await collect(p.cmd_diange(a, "A"))
        old = p._selection_tasks[p._pend_key(a)]
        await collect(p.cmd_diange(b, "B"))
        await asyncio.gather(old, return_exceptions=True)
        self.assertTrue(old.cancelled())
        self.assertIsNone(p._get_pending(a))
        self.assertEqual(p._get_pending(b), [self.song])
        self.assertEqual(len(p._selection_tasks), 1)
        self.assertEqual(len(a.messages), 1)

    async def test_one_deadline_includes_search_and_continuous_download(self):
        p = self.plugin
        self.cfg["send_mode"] = "voice"
        p.limits.task_timeout = 0.18
        pieces = []

        async def search(*args, **kwargs):
            await asyncio.sleep(0.04)
            return [self.song]

        async def trickle(url, dest, **kwargs):
            with Path(dest).open("wb") as stream:
                while True:
                    stream.write(b"x")
                    pieces.append(dest)
                    await asyncio.sleep(0.005)

        p.api.search.side_effect = search
        p.api.download = AsyncMock(side_effect=trickle)
        with patch.object(runtime.asyncio, "wait", wraps=asyncio.wait) as timer:
            result = await asyncio.wait_for(p.play_song(Message(), "fixture"), 2)
            timer.assert_awaited_once()
            self.assertEqual(timer.await_args.kwargs["timeout"], p.limits.task_timeout)
        self.assertIn("任务超时", result)
        self.assertTrue(pieces)
        self.assertFalse(Path(pieces[0]).exists())
        self.assertFalse(p._active_downloads)
        self.assertFalse(p.runtime.jobs)
        self.assertFalse(p.runtime.downloads.locked())
        p.sender.send.assert_not_awaited()
        trace = p.runtime.history[-1]
        self.assertEqual((trace.stage, trace.code), ("download", "deadline"))
        self.assertIn("search", trace.costs)
        self.assertEqual(trace.attempts, 1)

    async def test_waiting_for_download_slot_counts_toward_deadline(self):
        p = self.plugin
        self.cfg.update(send_mode="voice", load_mode="url")
        p.limits.task_timeout = 0.08
        p.api.check_audio_url = AsyncMock(return_value=True)
        async with p.runtime.downloads:
            replies = await asyncio.wait_for(
                collect(p.cmd_play_first(Message(), "test")), 2
            )
        self.assertIn("任务超时", replies)
        self.assertEqual(p.runtime.history[-1].stage, "probe")
        p.api.check_audio_url.assert_not_awaited()
        self.assertFalse(p.runtime.downloads.locked())

    async def test_images_and_audio_share_concurrency_and_cancellation_releases_slot(
        self,
    ):
        p = self.plugin
        entered = asyncio.Event()

        async def download(url, dest, **kwargs):
            entered.set()
            await asyncio.Event().wait()

        p.api.download = AsyncMock(side_effect=download)
        p.api.fetch_bytes = AsyncMock(return_value=b"fixture")
        audio = asyncio.create_task(p._download(self.song, self.play))
        await asyncio.wait_for(entered.wait(), 2)
        image = asyncio.create_task(p._fetch_image("fixture:image"))
        await asyncio.sleep(0)
        p.api.fetch_bytes.assert_not_awaited()
        audio.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await audio
        self.assertEqual(await asyncio.wait_for(image, 1), b"fixture")
        self.assertFalse(p._active_downloads)

    async def test_audio_reservation_blocks_overcommit_and_is_released(self):
        p = self.plugin
        p.cache.max_bytes = 1024

        async def download(url, dest, *, max_mb, timeout):
            self.assertEqual(max_mb * 1024 * 1024, 1024)
            Path(dest).write_bytes(bytes(1024))
            return 1024

        p.api.download = AsyncMock(side_effect=download)
        first = Path(await p._download(self.song, self.play))
        self.assertIsNone(await p._download(self.song, self.play))
        p.api.download.assert_awaited_once()
        await collect(p.cmd_clear_cache(Event()))
        self.assertTrue(first.is_file())
        p._expire_audio(first)
        second = Path(await p._download(self.song, self.play))
        p._expire_audio(second)
        self.assertFalse(p._active_downloads)

    async def test_slow_send_or_optional_timeout_has_accurate_delivery_status(self):
        p = self.plugin
        p.limits.task_timeout = 0.08

        async def stalled(*args, **kwargs):
            await asyncio.Event().wait()

        p.sender.send.side_effect = stalled
        self.assertIn("未确认", await p.play_song(Message(), "test"))
        self.assertEqual(p.runtime.history[-1].stage, "send")
        p.sender.send.side_effect = None
        self.cfg["send_comment_card"] = True
        p._send_comment_card = stalled
        self.assertIn("主消息已提交", await p.play_song(Message(), "test"))
        self.assertEqual(p.sender.send.await_count, 2)
        job = p.runtime.history[-1]
        self.assertEqual(
            (job.status, job.delivery, job.stage), ("timeout", "card", "comment")
        )

    async def test_startup_sweeps_orphans_and_shutdown_joins_the_loop(self):
        p = self.plugin
        orphan = p.cache_dir / ("login_qr_" + "a" * 32 + ".png")
        orphan.write_bytes(b"fixture")
        done = asyncio.Event()
        loop = asyncio.get_running_loop()
        sweep = p.cache.sweep
        main = threading.get_ident()

        def observe():
            self.assertNotEqual(threading.get_ident(), main)
            stats = sweep()
            loop.call_soon_threadsafe(done.set)
            return stats

        with patch.object(p.cache, "sweep", side_effect=observe):
            await p.initialize()
            await asyncio.wait_for(done.wait(), 2)
            await asyncio.wait_for(p.terminate(), 2)
        self.assertFalse(orphan.exists())
        self.assertTrue(p._cache_task.done())
        self.assertTrue(p.api.session.closed)

    async def test_menu_image_stays_pinned_until_send_finishes(self):
        p = self.plugin
        loop = threading.get_ident()
        path = p.cache_dir / "selection_12345678.png"

        def render(*args):
            self.assertNotEqual(threading.get_ident(), loop)
            p.cache.pin(path)
            path.write_bytes(b"fake png")
            return str(path)

        async def send(result):
            self.assertTrue(path.exists())
            self.assertEqual(p.cache.sweep(force=True).removed, 0)
            self.assertTrue(path.exists())

        p.renderer.render_selection = render
        ev = Message()
        ev.send = AsyncMock(side_effect=send)
        await p.search_songs(ev, "test")
        self.assertEqual(p.runtime.history[-1].stage, "menu")
        self.assertTrue(path.exists())
        await collect(p.cmd_clear_cache(ev))
        self.assertTrue(path.exists())

    async def test_maintenance_timeout_and_termination_interrupt_reinstall(self):
        p = self.plugin
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def stuck():
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        p.embedded.reinstall = AsyncMock(side_effect=stuck)
        p.limits.maintenance_timeout = 0.08
        self.assertIn("超时", await asyncio.wait_for(p._manage_api(True), 2))
        self.assertTrue(cancelled.is_set())
        started.clear()
        cancelled.clear()
        p.limits.maintenance_timeout = 600
        task = asyncio.create_task(p._manage_api(True))
        await asyncio.wait_for(started.wait(), 2)
        await asyncio.wait_for(p.terminate(), 2)
        self.assertIn("取消", await task)
        self.assertTrue(cancelled.is_set())
        self.assertFalse(p._service_lock.locked())
        self.assertFalse(p._maintenance_lock.locked())
        self.assertTrue(p.api.session.closed)

    async def test_exit_revokes_address_and_inflight_login_not_external_service(self):
        p = self.plugin
        p.cfg["ncm_api_base"] = "https://external.invalid"
        p._update_sources(p.embedded.base_url)
        started = asyncio.Event()

        async def wait_for_scan(*args, **kwargs):
            started.set()
            await asyncio.Event().wait()

        p.api.qr_key = AsyncMock(side_effect=wait_for_scan)
        task = asyncio.create_task(p._run_login(Event(), sms=False))
        await asyncio.wait_for(started.wait(), 2)
        p.embedded._on_exit(7)
        self.assertIn("取消", await asyncio.wait_for(task, 2))
        self.assertEqual(p.api.api_sources, [("外部 API", "https://external.invalid")])
        self.assertFalse(p.cookie_file.exists())

    async def test_shutdown_cancels_owned_download_and_rejects_new_requests(self):
        p = self.plugin
        self.cfg["send_mode"] = "voice"
        writing = asyncio.Event()

        async def hold(url, dest, **kwargs):
            Path(dest).write_bytes(b"incomplete")
            writing.set()
            await asyncio.Event().wait()

        p.api.download = hold
        playing = asyncio.create_task(p.play_song(Message(), "test"))
        await asyncio.wait_for(writing.wait(), 2)
        await asyncio.wait_for(p.terminate(), 2)
        with self.assertRaises(asyncio.CancelledError):
            await playing
        self.assertFalse(p.runtime.jobs)
        self.assertFalse(p._active_downloads)
        self.assertEqual(list(p.cache_dir.iterdir()), [])
        self.assertIn("取消", await p.play_song(Message(), "test"))
        p.api.search.assert_awaited_once()

    async def test_bounded_history_and_logs_exclude_untrusted_fields(self):
        p = self.plugin
        p.limits.user_rate_limit = 0
        self.song.name = "https://media.invalid/file" + fake_query()
        self.song.artists = "13800000000"
        p.api.account = auth.AccountState(uid="1234", nickname=fake_cookie("secret"))
        p._probe_accounts = AsyncMock()
        self.cfg["send_mode"] = "voice_card"
        p.api.download = AsyncMock(side_effect=OSError(fake_cookie("secret")))
        with self.assertLogs("ncm-tests", "INFO") as captured:
            await p.play_song(Message(), "private-query")
            self.assertEqual(p.runtime.history[-1].code, "io")
            p.api.search.return_value = []
            for _ in range(34):
                await p.play_song(Message(), "private-query")
            report = await collect(p.cmd_diagnose(Event()))
        self.assertEqual(len(p.runtime.history), 32)
        self.assertEqual(p.runtime.counts["empty"], 34)
        self.assertEqual(report.count("elapsed_ms="), 5)
        output = report + str(captured.output)
        self.assertIn("source=web", output)
        self.assertIn("delivery=card", output)
        for secret in ("private-query", "media.invalid", "secret", "13800000000"):
            self.assertNotIn(secret, output)
