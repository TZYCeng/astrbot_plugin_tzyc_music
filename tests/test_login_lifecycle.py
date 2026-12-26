"""离线验证登录的任务归属、迟到响应、截止时间及私聊边界。"""

import asyncio
import base64
import importlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from .support import (
    Config,
    Event,
    StarTools,
    auth,
    ephemeral_key_file,
    fake_cookie,
    main_module,
)


async def collect(command):
    return "\n".join([text async for text in command])


class Waiter:
    """宿主等待和消息回调是两个任务；等待结束不自动杀死回调。"""

    def __init__(self):
        self.ready = asyncio.Event()
        self.done = asyncio.get_running_loop().create_future()

    def __call__(self, *, timeout):
        def decorate(handler):
            async def wait(event):
                self.handler = handler
                self.ready.set()
                await self.done

            return wait

        return decorate

    def stop(self):
        if not self.done.done():
            self.done.set_result(None)

    async def reply(self, message, event=None):
        if event is None:
            event = Event()
        event.message_str = message
        event.stop_event = Mock()
        await self.handler(self, event)
        return event


class LoginLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with patch.object(StarTools, "get_data_dir", return_value=Path(tmp.name)):
            self.plugin = main_module.NcmPlayerPlugin(
                None,
                Config(
                    ncm_cookie_key_file=ephemeral_key_file(Path(tmp.name)),
                    ncm_api_base="http://127.0.0.1:1",
                ),
            )
        self.addAsyncCleanup(self.plugin.terminate)
        self.event = Event()
        self.event.message_str = "/网易云验证码登录"
        self.candidate = SimpleNamespace(
            cookie=auth.Cookie(fake_cookie("fixture")),
            account=auth.AccountState(login_valid=True, uid="fixture"),
            probe_login=AsyncMock(return_value=True),
            close=AsyncMock(),
        )

    async def test_qr_diagnostics_and_sms_require_admin_private_chat(self):
        p = self.plugin
        p._probe_accounts = AsyncMock()
        p._run_login = AsyncMock()
        for private, admin in ((False, True), (True, False)):
            self.event.is_private_chat = Mock(return_value=private)
            self.event.is_admin = Mock(return_value=admin)
            for cmd in (p.cmd_login, p.cmd_diagnose, p.cmd_captcha_login):
                self.assertIn("管理员私聊", await collect(cmd(self.event)))
        p._run_login.assert_not_awaited()
        p._probe_accounts.assert_not_awaited()
        self.assertEqual(self.event.messages, [])

    async def test_stale_diagnostics_identify_previous_state(self):
        p = self.plugin
        p.api.set_api_sources([])
        p.api.account = auth.AccountState(login_valid=True, reason="stale")
        p._probe_accounts = AsyncMock()
        result = await collect(p.cmd_diagnose(self.event))
        self.assertIn("Astrbot Seio娘的音乐库 · 网易云诊断", result)
        self.assertIn("上次状态：已登录", result)
        self.assertNotIn("API 登录账号：已登录", result)

    async def test_unload_rejects_late_probe_even_outside_managed_task(self):
        p = self.plugin
        entered, release = asyncio.Event(), asyncio.Event()

        async def probe(force):
            entered.set()
            await release.wait()
            return True

        self.candidate.probe_login = probe
        task = asyncio.create_task(
            p._save_login(self.candidate.cookie, self.candidate, 0, "扫码")
        )
        await asyncio.wait_for(entered.wait(), 1)
        await p.terminate()
        p.cookie_file.write_text("new-instance")
        release.set()
        self.assertIn("取消", await asyncio.wait_for(task, 1))
        self.assertEqual(p.cookie_file.read_text(), "new-instance")
        self.assertFalse(p.api.cookie)
        self.assertIn("关闭", await collect(p.cmd_login(self.event)))

    async def test_logout_after_unload_preserves_new_instance_login(self):
        p = self.plugin
        await p.terminate()
        p.cookie_file.write_text("new-instance")
        result = await collect(p.cmd_logout(self.event))
        self.assertEqual(p.cookie_file.read_text(), "new-instance")
        self.assertNotIn("已清除", result)

    async def test_maintenance_resumed_after_unload_has_no_side_effects(self):
        p = self.plugin
        p.cfg.save_config = Mock()
        p.embedded.remove = AsyncMock()
        p.embedded.reinstall = AsyncMock(return_value=p.embedded.base_url)
        p._probe_accounts = AsyncMock()
        commands = (p.cmd_delete_api(self.event), p.cmd_reinstall_api(self.event))
        for command in commands:
            await anext(command)  # 宿主发送进度消息期间，插件可能已被卸载。
        await p.terminate()
        for command in commands:
            await collect(command)
        p.cfg.save_config.assert_not_called()
        p.embedded.remove.assert_not_awaited()
        p.embedded.reinstall.assert_not_awaited()
        p._probe_accounts.assert_not_awaited()

    async def test_logout_before_first_reply_releases_login_slot(self):
        p = self.plugin
        waiter = Waiter()
        with patch.object(main_module, "session_waiter", waiter):
            sms = asyncio.create_task(collect(p.cmd_captcha_login(self.event)))
            await asyncio.wait_for(waiter.ready.wait(), 1)
            self.assertIn("进行中", await collect(p.cmd_login(self.event)))
            await asyncio.wait_for(collect(p.cmd_logout(Event())), 1)
            self.assertIn("取消", await asyncio.wait_for(sms, 1))
            self.assertTrue(waiter.done.cancelled())
            self.assertIsNone(p._login_task)
            p._login_flow = AsyncMock(return_value="new-login")
            self.assertEqual(await collect(p.cmd_login(self.event)), "new-login")

    async def _start_sms_with_previous_login(self):
        p, waiter = self.plugin, Waiter()
        p.api.set_cookie(fake_cookie("previous"))
        self.assertTrue(p.login_store.commit(p.api.cookie, lambda: True))
        p.api.send_captcha = AsyncMock()
        with patch.object(main_module, "session_waiter", waiter):
            task = asyncio.create_task(collect(p.cmd_captcha_login(self.event)))
            await asyncio.wait_for(waiter.ready.wait(), 1)
        return waiter, task

    async def test_sms_first_reply_logout_clears_login_and_releases_waiter(self):
        p = self.plugin
        waiter, task = await self._start_sms_with_previous_login()
        # 同一私聊中的命令由宿主交给等待器，不再另行调用 cmd_logout。
        await asyncio.wait_for(waiter.reply("/网易云退出登录"), 1)
        await asyncio.wait_for(task, 1)
        p.api.send_captcha.assert_not_awaited()
        self.assertTrue(waiter.done.done())
        self.assertIsNone(p._login_task)
        self.assertFalse(p.cookie_file.exists())
        self.assertFalse(p.api.cookie)

    async def test_sms_logout_requires_same_private_admin(self):
        p = self.plugin
        waiter, task = await self._start_sms_with_previous_login()
        for field, value in (
            ("is_admin", Mock(return_value=False)),
            ("is_private_chat", Mock(return_value=False)),
            ("get_sender_id", Mock(return_value="other")),
            ("unified_msg_origin", "other:private:123"),
        ):
            with self.subTest(field=field):
                event = Event()
                setattr(event, field, value)
                await waiter.reply("/网易云退出登录", event)
                self.assertFalse(waiter.done.done())
        await waiter.reply("取消")
        await asyncio.wait_for(task, 1)
        self.assertEqual(p.login_store.load(), auth.Cookie(fake_cookie("previous")))
        self.assertEqual(p.api.cookie, auth.Cookie(fake_cookie("previous")))

    async def test_sms_maintenance_commands_prompt_to_cancel_first(self):
        p = self.plugin
        p._manage_api = AsyncMock()
        waiter, task = await self._start_sms_with_previous_login()
        for command in ("/网易云删除API", "/网易云重装API"):
            with self.subTest(command=command):
                reply = await waiter.reply(command)
                self.assertRegex("".join(reply.messages), "先.*取消")
                self.assertFalse(waiter.done.done())
        await waiter.reply("取消")
        await asyncio.wait_for(task, 1)
        p._manage_api.assert_not_awaited()
        self.assertEqual(p.login_store.load(), auth.Cookie(fake_cookie("previous")))

    async def test_sms_logout_during_code_check_discards_late_success(self):
        p, entered = self.plugin, asyncio.Event()

        async def late_cookie(*args, **kwargs):
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return self.candidate.cookie

        p.api.login_cellphone = late_cookie
        p._verify_login = AsyncMock()
        waiter, task = await self._start_sms_with_previous_login()
        await waiter.reply("13800000000")
        pending = asyncio.create_task(waiter.reply("1234"))
        await asyncio.wait_for(entered.wait(), 1)
        await asyncio.wait_for(waiter.reply("/网易云退出登录"), 1)
        await asyncio.wait_for(task, 1)
        await asyncio.wait_for(pending, 1)
        p._verify_login.assert_not_awaited()
        self.assertFalse(p.cookie_file.exists())
        self.assertFalse(p.api.cookie)
        self.assertIsNone(p._login_task)

    async def test_host_cancellation_propagates_and_releases_waiter(self):
        p, waiter = self.plugin, Waiter()
        with patch.object(main_module, "session_waiter", waiter):
            task = asyncio.create_task(collect(p.cmd_captcha_login(self.event)))
            await asyncio.wait_for(waiter.ready.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)
        self.assertTrue(waiter.done.cancelled())
        self.assertIsNone(p._login_task)
        self.assertFalse(p.cookie_file.exists())

    async def test_exclusive_cookie_write_never_removes_preexisting_file(self):
        p = self.plugin
        existing = p.data_dir / "ncm_cookie_collision.tmp"
        existing.write_text("other-writer")
        with patch(
            "_ncm_test_plugin.core.credentials.NamedTemporaryFile",
            side_effect=FileExistsError,
        ):
            result = await p._save_login(
                self.candidate.cookie, self.candidate, 0, "扫码"
            )
        self.assertIn("保存失败", result)
        self.assertEqual(existing.read_text(), "other-writer")
        self.assertFalse(p.cookie_file.exists())

    async def test_maintenance_revokes_even_if_probe_swallows_cancellation(self):
        p = self.plugin
        entered = asyncio.Event()

        async def probe(force):
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return True  # 迟到成功不能恢复提交资格。

        async def flow(event, generation):
            return await p._verify_login(
                fake_cookie("fixture"), "local", generation, "扫码"
            )

        self.candidate.probe_login = probe
        p._login_flow = flow
        p._probe_accounts = AsyncMock()
        p.embedded.reinstall = AsyncMock(return_value=p.embedded.base_url)
        p.cookie_file.write_text("previous")
        with patch.object(main_module, "NetEaseAPI", return_value=self.candidate):
            task = asyncio.create_task(collect(p.cmd_login(self.event)))
            await asyncio.wait_for(entered.wait(), 1)
            await asyncio.wait_for(p._manage_api(True), 1)
            self.assertIn("取消", await asyncio.wait_for(task, 1))
        self.candidate.close.assert_awaited_once()
        self.assertEqual(p.cookie_file.read_text(), "previous")
        self.assertIsNone(p._login_task)

    async def test_sms_timeout_does_not_commit_late_callback(self):
        p = self.plugin
        waiter, entered = Waiter(), asyncio.Event()

        async def late_cookie(*args, **kwargs):
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return self.candidate.cookie

        p.api.send_captcha = AsyncMock()
        p.api.login_cellphone = late_cookie
        p._verify_login = AsyncMock()
        with patch.object(main_module, "session_waiter", waiter):
            task = asyncio.create_task(collect(p.cmd_captcha_login(self.event)))
            await asyncio.wait_for(waiter.ready.wait(), 1)
            await waiter.reply("13800000000")
            reply = asyncio.create_task(waiter.reply("1234"))
            await asyncio.wait_for(entered.wait(), 1)
            waiter.done.set_exception(asyncio.TimeoutError())
            self.assertIn("超时", await asyncio.wait_for(task, 1))
            await asyncio.wait_for(reply, 1)
        p._verify_login.assert_not_awaited()
        self.assertFalse(p.cookie_file.exists())
        self.assertIsNone(p._login_task)

    async def test_sms_success_commits_once_and_closes_candidate(self):
        p, waiter = self.plugin, Waiter()
        p.api.send_captcha = AsyncMock()
        p.api.login_cellphone = AsyncMock(return_value=self.candidate.cookie)
        with (
            patch.object(main_module, "session_waiter", waiter),
            patch.object(main_module, "NetEaseAPI", return_value=self.candidate),
        ):
            task = asyncio.create_task(collect(p.cmd_captcha_login(self.event)))
            await asyncio.wait_for(waiter.ready.wait(), 1)
            await waiter.reply("13800000000")
            await waiter.reply("1234")
            self.assertIn("登录成功", await asyncio.wait_for(task, 1))
        self.candidate.probe_login.assert_awaited_once_with(force=True)
        self.candidate.close.assert_awaited_once()
        self.assertEqual(p.login_store.load(), self.candidate.cookie)
        if os.name == "posix":
            self.assertEqual(p.cookie_file.stat().st_mode & 0o777, 0o600)

    async def test_qr_total_deadline_cancels_slow_poll_and_removes_image(self):
        p = self.plugin
        self.assertEqual(p._LOGIN_TIMEOUT, 180)
        p._LOGIN_TIMEOUT = 0.1
        p.api.qr_key = AsyncMock(return_value=auth.LoginValue(os.urandom(16).hex()))
        payload = os.urandom(24)
        p.api.qr_create = AsyncMock(
            return_value=auth.LoginValue(
                "data:image/png;base64," + base64.b64encode(payload).decode("ascii")
            )
        )
        blocked = asyncio.Event()

        async def check(*args, **kwargs):
            self.assertIsInstance(args[0], auth.LoginValue)
            self.assertFalse(list(p.cache_dir.iterdir()))
            blocked.set()
            await asyncio.Event().wait()

        p.api.qr_check = check
        with patch.object(main_module.asyncio, "sleep", new_callable=AsyncMock):
            result = await asyncio.wait_for(collect(p.cmd_login(self.event)), 1)
        self.assertTrue(blocked.is_set())
        self.assertIn("超时", result)
        self.assertIsNone(p._login_task)
        self.assertFalse(list(p.cache_dir.iterdir()))

    async def test_failed_probe_and_expiry_before_replace_preserve_previous(self):
        p = self.plugin
        p.cookie_file.write_text("previous")
        self.candidate.probe_login.return_value = False
        await p._save_login(self.candidate.cookie, self.candidate, 0, "扫码")
        self.assertEqual(p.cookie_file.read_text(), "previous")
        self.candidate.probe_login.return_value = True
        with patch.object(p, "_login_current", side_effect=[True, False]):
            result = await p._save_login(
                self.candidate.cookie, self.candidate, 0, "扫码"
            )
        self.assertIn("超时", result)
        self.assertEqual(p.cookie_file.read_text(), "previous")
        self.assertFalse(list(p.data_dir.glob("*.tmp")))
        self.assertFalse(p.api.cookie)


class OfflineBoundaryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.credentials = importlib.import_module(main_module.LoginStore.__module__)
        self.path = Mock(spec=Path)
        self.path.exists.return_value = True
        self.path.is_symlink.return_value = False
        self.cookie = auth.Cookie(fake_cookie(os.urandom(16).hex()))

    def test_default_and_business_endpoints(self):
        root = Path(__file__).resolve().parents[1]
        schema = json.loads((root / "_conf_schema.json").read_text(encoding="utf-8"))
        endpoints = ["http_proxy", "ncm_api_base", "ncm_api_embedded_mirror"]
        for value in [
            *(schema[key]["default"] for key in endpoints),
            *schema["ncm_api_github_accelerators"]["default"],
        ]:
            self.assertEqual(main_module.public_endpoint(value), value)
        base = "https://example.org/music"
        for value in (
            schema["meting_api"]["default"],
            base + "?server=netease&type=url&id=1&br=320&level=high",
            base + "?source=music&platform=web&format=json&quality=high",
        ):
            self.assertEqual(main_module.public_endpoint(value, query=True), value)
        for bad in (
            False,
            [],
            "http://host:0",
            "http://host:",
            base + "#",
            base + "?x=1",
        ):
            with self.assertRaises(ValueError):
                main_module.public_endpoint(bad, query=True)
        with self.assertRaises(ValueError):
            main_module.public_endpoint(base + "?type=url")

    def test_invalid_config_stops_before_storage(self):
        for field in (
            "meting_api",
            "http_proxy",
            "ncm_api_base",
            "ncm_api_embedded_mirror",
        ):
            with (
                patch.object(StarTools, "get_data_dir", return_value=Path.cwd()),
                patch.object(main_module, "LoginStore") as store,
                patch.object(Path, "mkdir") as mkdir,
                self.assertRaises(ValueError),
            ):
                main_module.NcmPlayerPlugin(None, Config({field: "https://host:0"}))
            store.assert_not_called()
            mkdir.assert_not_called()

    def test_legacy_and_bad_key_are_not_imported(self):
        c = self.credentials
        cfg = Config(ncm_web_cookie=self.cookie.as_header())
        self.assertFalse(c.web_login(cfg))
        self.assertNotIn("ncm_web_cookie", cfg)
        key = c.Fernet.generate_key()
        with patch.object(c, "_read_file", return_value=key + b"!"):
            store = c.LoginStore(self.path, "unused")
        self.assertFalse(store.persistent)
        with patch.object(c, "NamedTemporaryFile") as tmp:
            self.assertTrue(store.commit(self.cookie, lambda: True))
            tmp.assert_not_called()
        with patch.object(c, "_read_file", return_value=key):
            store = c.LoginStore(self.path, "unused")
        self.assertTrue(store.persistent)
        raw = self.cookie.as_header().encode()
        other = c.Fernet(c.Fernet.generate_key())
        for data in (raw, c._FORMAT + other.encrypt(raw), c._FORMAT):
            with patch.object(c, "_read_file", return_value=data):
                self.assertFalse(store.load())
        with patch.object(c, "_read_file", side_effect=PermissionError):
            self.assertFalse(store.load())
            self.assertFalse(c.LoginStore(self.path, "unused").persistent)
        with patch.object(c, "NamedTemporaryFile", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                store.commit(self.cookie, lambda: True)

    async def test_qr_requires_in_memory_component(self):
        p = SimpleNamespace(_login_base="", _login_current=lambda _: True, api=Mock())
        p.api.qr_key = AsyncMock(return_value=auth.LoginValue(os.urandom(16).hex()))
        payload = os.urandom(24)
        p.api.qr_create = AsyncMock(
            return_value=auth.LoginValue(
                "data:image/png;base64," + base64.b64encode(payload).decode("ascii")
            )
        )
        p.api.qr_check = AsyncMock()
        for component in (object(), Mock(fromBytes=Mock(return_value=None))):
            event = Event()
            with patch.object(main_module, "Image", component):
                result = await main_module.NcmPlayerPlugin._login_flow(p, event, 0)
            self.assertIn("失败", result)
            self.assertFalse(event.messages)
            p.api.qr_check.assert_not_awaited()
