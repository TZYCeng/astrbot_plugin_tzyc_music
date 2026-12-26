"""只用受控假进程、内存管道和模拟文件操作测服务生命周期。"""

import asyncio
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from .support import fake_cookie, server_module


class Process:
    def __init__(self):
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        self.returncode = None
        self.exited = asyncio.Event()
        self.terminate = Mock(side_effect=lambda: self.exit(-15))
        self.kill = Mock(side_effect=lambda: self.exit(-9))

    async def wait(self):
        await self.exited.wait()
        return self.returncode

    def exit(self, code):
        self.returncode = code
        self.exited.set()


class ServerMonitorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.proc = Process()
        self.notify = Mock()
        self.server = server_module.EmbeddedNcmServer(
            Path.cwd() / "fake-server", on_exit=self.notify
        )
        self.addAsyncCleanup(self.server.stop)
        self.stack.enter_context(patch.object(Path, "mkdir"))
        self.stack.enter_context(patch.object(self.server, "_check_port"))
        self.ensure = self.stack.enter_context(
            patch.object(self.server, "ensure_binary")
        )
        self.spawn = self.stack.enter_context(
            patch.object(asyncio, "create_subprocess_exec", return_value=self.proc)
        )

        async def ready():
            self.server.version = server_module.RELEASE_TAG

        self.ready = self.stack.enter_context(
            patch.object(self.server, "_wait_ready", side_effect=ready)
        )

    async def test_child_environment_is_allowlisted(self):
        host = {
            "LANG": "C",
            "SERVICE_TOKEN": "fixture",
            "EXTRA": "fixture",
            "HTTP_PROXY": "fixture",
        }
        with patch.dict(server_module.os.environ, host, clear=True):
            await self.server.start()
        self.assertIs(self.spawn.await_args.kwargs["stdin"], asyncio.subprocess.DEVNULL)
        child = self.spawn.await_args.kwargs["env"]
        self.assertEqual(set(child), {"LANG", "TMP", "TEMP", "TMPDIR", "HOST", "PORT"})
        self.assertEqual(child["LANG"], "C")
        self.assertEqual(child["HOST"], "127.0.0.1")

    async def test_unexpected_exit_revokes_once_and_clears_streams(self):
        await self.server.start()
        await self.server.start()
        self.spawn.assert_awaited_once()
        watcher = self.server._watch_task
        readers = tuple(self.server._log_tasks)
        self.proc.exit(17)
        await asyncio.wait_for(watcher, 1)
        self.assertIsNone(self.server.process)
        self.assertIsNone(self.server._watch_task)
        self.assertEqual(self.server._log_tasks, [])
        self.assertTrue(all(task.done() for task in readers))
        self.assertEqual(self.server.version, "")
        self.assertEqual(self.server.last_exit_code, 17)
        self.assertEqual(self.server.state, "异常退出")
        self.assertIn("17", self.server.last_error)
        await self.server.stop()
        self.notify.assert_called_once_with(17)
        self.proc.terminate.assert_not_called()

    async def test_restart_before_old_watcher_runs(self):
        await self.server.start()
        old = self.server._watch_task
        self.proc.exit(0)
        replacement = Process()
        self.spawn.return_value = replacement
        await self.server.start()
        self.assertTrue(old.done())
        self.notify.assert_called_once_with(0)
        self.assertIs(self.server.process, replacement)
        self.assertIsNone(self.server.last_exit_code)
        self.assertEqual(self.server.last_error, "")
        self.assertEqual(self.server.state, "运行中")
        await self.server.stop()
        replacement.terminate.assert_called_once()
        self.notify.assert_called_once_with(0)

    async def test_callback_exception_cannot_leak_or_interrupt_cleanup(self):
        self.notify.side_effect = RuntimeError("https://example.invalid/private/secret")
        await self.server.start()
        watcher = self.server._watch_task
        with patch.object(server_module.logger, "warning") as warn:
            self.proc.exit(0)
            await asyncio.wait_for(watcher, 1)
        self.assertNotIn("secret", str(warn.call_args_list) + self.server.last_error)
        self.notify.assert_called_once_with(0)
        self.assertFalse(self.server._log_tasks)

    async def test_exit_before_ready_is_start_failure_not_callback(self):
        self.ready.side_effect = lambda: self.proc.exit(23)
        with self.assertRaises(RuntimeError):
            await self.server.start()
        self.notify.assert_not_called()
        self.assertEqual(self.server.last_exit_code, 23)
        self.assertEqual(self.server.state, "启动失败")
        self.assertIsNone(self.server.process)
        self.assertIsNone(self.server._watch_task)

    async def test_start_failure_never_echoes_exception(self):
        self.ready.side_effect = ValueError("QR key=secret\nhttps://example.invalid/")
        with self.assertRaises(RuntimeError) as error:
            await self.server.start()
        self.assertNotIn("secret", str(error.exception) + self.server.last_error)
        self.proc.terminate.assert_called_once()
        self.notify.assert_not_called()

    async def test_double_cancel_during_spawn_still_reaps_process(self):
        entered, finish = asyncio.Event(), asyncio.Event()

        async def delayed(*args, **kwargs):
            entered.set()
            await finish.wait()
            return self.proc

        self.spawn.side_effect = delayed
        start = asyncio.create_task(self.server.start())
        await asyncio.wait_for(entered.wait(), 1)
        start.cancel()
        await asyncio.sleep(0)
        start.cancel()
        finish.set()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(start, 1)
        self.proc.terminate.assert_called_once()
        self.ready.assert_not_awaited()
        self.notify.assert_not_called()
        self.assertIsNone(self.server.process)
        self.assertFalse(self.server._log_tasks)

    async def test_cancelled_manual_stop_escalates_to_kill(self):
        terminated = asyncio.Event()
        self.proc.terminate.side_effect = terminated.set
        await self.server.start()
        watcher = self.server._watch_task
        with patch.object(server_module, "_STOP_TIMEOUT", 0.03):
            stop = asyncio.create_task(self.server.stop())
            await asyncio.wait_for(terminated.wait(), 1)
            stop.cancel()
            await asyncio.sleep(0)
            stop.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(stop, 1)
        self.proc.kill.assert_called_once()
        self.notify.assert_not_called()
        self.assertTrue(watcher.done())
        self.assertEqual(self.server.state, "已停止")
        self.assertIsNone(self.server.process)
        self.assertFalse(self.server._log_tasks)

    async def test_kill_timeout_keeps_handle_and_prevents_removal(self):
        self.proc.terminate.side_effect = self.proc.kill.side_effect = None
        await self.server.start()
        with (
            patch.object(server_module, "_STOP_TIMEOUT", 0.01),
            patch.object(self.server, "_remove_files") as delete,
        ):
            try:
                with self.assertRaisesRegex(RuntimeError, "timeout"):
                    await asyncio.wait_for(self.server.remove(), 1)
                delete.assert_not_awaited()
                self.assertIs(self.server.process, self.proc)
                self.assertEqual(self.server.state, "停止失败")
                self.notify.assert_not_called()
            finally:
                self.proc.exit(-9)

    async def test_cancelled_remove_holds_lock_until_worker_returns(self):
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        release = threading.Event()

        def delete(_):
            loop.call_soon_threadsafe(entered.set)
            release.wait(timeout=3)

        with (
            patch.object(Path, "exists", return_value=True),
            patch.object(server_module.shutil, "rmtree", side_effect=delete),
        ):
            remove = asyncio.create_task(self.server.remove())
            try:
                await asyncio.wait_for(entered.wait(), 1)
                remove.cancel()
                await asyncio.sleep(0)
                self.assertTrue(self.server._lock.locked())
                self.assertFalse(remove.done())
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(remove, 1)
        self.assertFalse(self.server._lock.locked())

    async def test_cancelled_download_cleans_part(self):
        entered = asyncio.Event()
        part = self.server.bin_path.with_name(self.server.bin_path.name + ".part")
        self.ensure.side_effect = server_module.EmbeddedNcmServer.ensure_binary.__get__(
            self.server
        )

        async def stalled(url, tmp, size):
            self.assertEqual(tmp, part)
            entered.set()
            await asyncio.Event().wait()

        with (
            patch.object(self.server, "_verify_binary", return_value=False),
            patch.object(self.server, "_download", side_effect=stalled),
            patch.object(Path, "unlink", autospec=True) as unlink,
        ):
            start = asyncio.create_task(self.server.start())
            await asyncio.wait_for(entered.wait(), 1)
            unlink.reset_mock()
            start.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(start, 1)
            unlink.assert_called_once_with(part, missing_ok=True)
        self.spawn.assert_not_awaited()

    async def test_only_fixed_events_survive_split_multiline_and_long_logs(self):
        self.server.log_output = True
        stream = AsyncMock()
        stream.read.side_effect = [
            b"service star",
            b"ted\r\nQR-key:\nsecret\nhttps://example.invalid/",
            b"secret\n" + fake_cookie("secret").encode() + b"\n",
            b'{"unikey": "secret",\n"qrimg": "data:image/png;base64,secret"}\n',
            b"x" * 4096,
            b"x" * 4096,
            b"EACCES\nEADDRINUSE\n\xffsecret",
            b"",
        ]
        with patch.object(server_module.logger, "info") as log:
            await self.server._read_logs(stream)
        expected = {"[API 启动]", "[API 端口占用]", "[未识别 API 日志已省略]"}
        self.assertEqual(set(self.server.recent_logs), expected)
        self.assertEqual(
            {call.args[0] for call in log.call_args_list},
            {f"[ncm_api] {event}" for event in expected},
        )
