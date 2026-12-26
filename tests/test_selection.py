"""选歌入口的离线回归：仅用可控假消息、假搜索，不接入真实宿主或音源。"""

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from .support import Config, Event, StarTools, api_module, main_module


class Message(Event):
    def __init__(self, text="", sender="a", room="group", *, wake=False):
        super().__init__()
        self.message_str = text
        self.sender = sender
        self.unified_msg_origin = f"fake:GroupMessage:{room}"
        self.is_at_or_wake_command = wake
        self.stopped = False

    def get_sender_id(self):
        return self.sender

    def stop_event(self):
        self.stopped = True


async def collect(handler):
    return [message async for message in handler]


class SelectionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with patch.object(StarTools, "get_data_dir", return_value=Path(tmp.name)):
            self.plugin = main_module.NcmPlayerPlugin(None, Config())
        self.addAsyncCleanup(self.plugin.terminate)
        self.songs = [api_module.Song(i, f"测试{i}", "歌手") for i in (1, 2)]
        self.plugin.api.search = AsyncMock(return_value=self.songs)
        self.plugin.api.fetch_bytes = AsyncMock(return_value=None)
        self.plugin.renderer.render_selection = Mock(return_value="test.png")
        self.plugin._play = AsyncMock(return_value="仅返回链接")

    async def test_shared_room_waiting_is_user_scoped_without_default_waiter(self):
        p = self.plugin
        a, b = Message("点歌 A"), Message("点歌 B", sender="b")
        with patch.object(main_module, "session_waiter") as waiter:
            await collect(p.cmd_diange(a))
            await collect(p.cmd_diange(b))
            waiter.assert_not_called()
        for ev in (
            Message("/天气 北京"),
            Message("闲聊"),
            Message("3"),
            Message("0"),
            Message("1", sender="c"),
            Message("1", room="elsewhere"),
            Message("取消", sender="c"),
            Message("2", sender=""),
        ):
            await p.pick_by_number(ev)
            self.assertFalse(ev.stopped, ev.message_str)
        self.assertEqual(len(p.pending), 2)
        cancel = Message("取消", sender="b")
        await p.pick_by_number(cancel)
        self.assertTrue(cancel.stopped)
        self.assertEqual(cancel.messages, ["已取消点歌"])
        self.assertIsNone(p._get_pending(b))
        self.assertIsNotNone(p._get_pending(a))
        one, two = Message("2"), Message("2")
        await asyncio.gather(p.pick_by_number(one), p.pick_by_number(two))
        self.assertNotEqual(one.stopped, two.stopped)
        p._play.assert_awaited_once_with(one if one.stopped else two, self.songs[1])
        self.assertFalse(p.pending)
        self.assertFalse(p._selection_tasks)

    async def test_stripped_command_prefix_and_multiword_remainder(self):
        p = self.plugin
        for cmd in ("点歌", "直接点歌"):
            for prefix in ("/", ""):
                with self.subTest(cmd=cmd, prefix=prefix):
                    p.api.search.reset_mock()
                    p._play.reset_mock()
                    ev = Message(f"{prefix}{cmd}  Blue Sky 歌手", wake=True)
                    await p.listen_keyword(ev)
                    self.assertFalse(ev.stopped)
                    p.api.search.assert_not_awaited()
                    if cmd == "点歌":
                        await collect(p.cmd_diange(ev, "Blue"))
                        self.assertIsNotNone(p._get_pending(ev))
                        p._play.assert_not_awaited()
                    else:
                        await collect(p.cmd_play_first(ev, "Blue"))
                        p._play.assert_awaited_once_with(ev, self.songs[0])
                        self.assertIsNone(p._get_pending(ev))
                    p.api.search.assert_awaited_once_with(
                        "Blue Sky 歌手", limit=5 if cmd == "点歌" else 1
                    )

    async def test_natural_language_and_cancel_are_not_command_only(self):
        p = self.plugin
        for text in ("我想听你的意见", "播放列表", "想听什么", "/点歌 测试"):
            ev = Message(text)
            await p.listen_keyword(ev)
            self.assertFalse(ev.stopped)
        p.api.search.assert_not_awaited()
        for text in ("请来一首测试", "点歌 测试", "我想听《测试》"):
            ev = Message(text)
            await p.listen_keyword(ev)
            self.assertTrue(ev.stopped)
            p.api.search.assert_awaited_with("测试", limit=5)
            cancel = Message("算了")
            await p.pick_by_number(cancel)
            self.assertTrue(cancel.stopped)
            self.assertIsNone(p._get_pending(ev))
        p.cfg["enable_keyword_listen"] = False
        off = Message("我要听测试")
        await p.listen_keyword(off)
        self.assertFalse(off.stopped)
        await collect(p.cmd_diange(Message("点歌 测试")))
        await p.pick_by_number(Message("1"))
        p._play.assert_awaited_once()

    async def test_command_and_regular_expiry_have_distinct_deadlines_and_notices(self):
        p = self.plugin
        loop = asyncio.get_running_loop()
        for is_command, ttl in ((True, 120), (False, 300)):
            with self.subTest(command=is_command):
                ev = Message("点歌 测试")
                before = loop.time()
                await p._search_and_render(ev, "测试", command=is_command)
                key = p._pend_key(ev)
                deadline = p.pending[key][0]
                self.assertGreaterEqual(deadline, before + ttl)
                self.assertLessEqual(deadline, loop.time() + ttl)
                old_task = p._selection_tasks[key]
                ttl_field = "COMMAND_EXPIRE" if is_command else "PENDING_EXPIRE"
                with patch.object(main_module, ttl_field, 0):
                    await p._search_and_render(ev, "替换", command=is_command)
                late = Message("1")
                await p.pick_by_number(late)
                self.assertFalse(late.stopped)
                # 限时子任务返回入口前，零秒计时器可能已执行并自行移除。
                if timer := p._selection_tasks.get(key):
                    await asyncio.wait_for(timer, 1)
                self.assertTrue(old_task.cancelled())
                self.assertFalse(p.pending)
                self.assertFalse(p._selection_tasks)
                self.assertEqual(
                    ev.messages.count("点歌等待超时，已取消"), int(is_command)
                )

    async def test_clearing_and_closing_cancel_notifications_and_pending_searches(self):
        p = self.plugin
        first = Message("点歌 测试")
        await collect(p.cmd_diange(first))
        timer = p._selection_tasks[p._pend_key(first)]
        entered, release = asyncio.Event(), asyncio.Event()

        async def delayed(*args, **kwargs):
            entered.set()
            await release.wait()
            return self.songs

        searching = Message(sender="b")
        p.api.search.side_effect = delayed
        inflight = asyncio.create_task(p._search_and_render(searching, "测试"))
        await asyncio.wait_for(entered.wait(), 1)
        await collect(p.cmd_clear_cache(first))
        release.set()
        self.assertIsNone(await inflight)
        self.assertTrue(timer.cancelled())
        self.assertFalse(searching.messages)
        self.assertFalse(p.pending)
        self.assertFalse(p._selection_tasks)
        await collect(p.cmd_diange(first))
        timer = p._selection_tasks[p._pend_key(first)]
        p._close_selections()
        await asyncio.gather(timer, return_exceptions=True)
        self.assertTrue(timer.cancelled())
        self.assertIsNone(await p._search_and_render(first, "已关闭"))
        self.assertFalse(p.pending)
        self.assertNotIn("点歌等待超时，已取消", first.messages)

    async def test_slow_search_or_cover_cannot_replace_newer_results(self):
        p = self.plugin
        for stage in ("search", "cover"):
            with self.subTest(stage=stage):
                entered, release = asyncio.Event(), asyncio.Event()
                old = Message("点歌 旧")
                new = Message("点歌 新")
                older = api_module.Song(3, "旧", "歌手", pic_url="fixture:cover")

                async def pause(*args, **kwargs):
                    entered.set()
                    await release.wait()

                async def search(keyword, limit):
                    if keyword == "旧" and stage == "search":
                        await pause()
                    return [older] if keyword == "旧" else self.songs

                p.api.search.side_effect = search
                p.api.fetch_bytes.side_effect = pause if stage == "cover" else None
                slow = asyncio.create_task(p._search_and_render(old, "旧"))
                try:
                    await asyncio.wait_for(entered.wait(), 1)
                    await asyncio.wait_for(collect(p.cmd_diange(new)), 1)
                finally:
                    release.set()
                    result = await asyncio.wait_for(slow, 1)
                self.assertIsNone(result)
                self.assertEqual(p._get_pending(new), self.songs)
                self.assertFalse(old.messages)
                self.assertFalse(p._selection_requests)

    async def test_slow_menu_send_keeps_last_visible_menu_in_sync_with_pending(self):
        p = self.plugin
        old, new = Message(), Message()
        new.messages = old.messages  # 同一会话，按实际送达而非开始发送的顺序记录。
        sending, searched, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        send = old.send

        async def slow_send(result):
            sending.set()
            await release.wait()
            await send(result)

        async def search(keyword, limit):
            if keyword == "新":
                searched.set()
            return [api_module.Song(1, keyword, "歌手")]

        async def replace(keyword):
            await sending.wait()
            return await p._search_and_render(new, keyword)

        async def unblock():
            await searched.wait()
            # 另一位用户的选单应能独立投递，不能被全群共用一把锁挡住。
            await p._search_and_render(Message(sender="b"), "其他")
            release.set()

        old.send = slow_send
        p.api.search.side_effect = search
        p.renderer.render_selection.side_effect = lambda songs, *_: songs[0].name
        results = await asyncio.wait_for(
            asyncio.gather(
                p._search_and_render(old, "旧"),
                replace("中"),
                replace("新"),
                unblock(),
            ),
            2,
        )
        self.assertEqual(results[:2], [None, None])
        visible = [chain[0].args[0] for chain in new.messages]
        self.assertEqual(visible, ["旧", "新"])  # 排队期间失效的「中」不应发送。
        pending = p._get_pending(new)
        self.assertEqual(pending[0].name, visible[-1])
        reply = Message("1")
        await p.pick_by_number(reply)
        p._play.assert_awaited_once_with(reply, pending[0])
        self.assertFalse(p._selection_requests)

    async def test_stalled_menu_send_times_out_and_releases_next_request(self):
        p = self.plugin
        old, new = Message(), Message()
        sending = asyncio.Event()

        async def stalled_send(result):
            sending.set()
            await asyncio.Event().wait()

        async def replace():
            await sending.wait()
            return await p._search_and_render(new, "新")

        p.sender.send_timeout = 0.05
        old.send = AsyncMock(side_effect=stalled_send)
        results = await asyncio.wait_for(
            asyncio.gather(p._search_and_render(old, "旧"), replace()), 2
        )
        old.send.assert_awaited_once()
        self.assertEqual(results, [None, self.songs])
        self.assertEqual(len(new.messages), 1)
        self.assertEqual(p._get_pending(new), self.songs)
        self.assertFalse(p._selection_requests)

    async def test_llm_invalid_index_never_falls_back_to_supplied_song_name(self):
        p = self.plugin
        for state, index in (("越界", 3), ("已消费", 1), ("过期", 1)):
            with self.subTest(state=state):
                ev = Message(sender=state)
                ttl = 0 if state == "过期" else 300
                with patch.object(main_module, "PENDING_EXPIRE", ttl):
                    await p.search_songs(ev, "测试")
                if state == "已消费":
                    reply = Message("1", sender=state)
                    p._play.reset_mock()
                    await p.pick_by_number(reply)
                    p._play.assert_awaited_once_with(reply, self.songs[0])
                p.api.search.reset_mock()
                p._play.reset_mock()
                result = await p.play_song(ev, song_name="测试1", index=index)
                p.api.search.assert_not_awaited()
                p._play.assert_not_awaited()
                self.assertRegex(result, "过期|无效")
                if state == "越界":
                    self.assertEqual(p._get_pending(ev), self.songs)

    async def test_llm_selection_consumption_and_text_fallback(self):
        p = self.plugin
        p.renderer.render_selection.side_effect = ValueError("fixture")
        ev = Message()
        summary = await p.search_songs(ev, "测试")
        self.assertNotIn("图片", summary)
        self.assertIn("回复序号", ev.messages[0])
        self.assertEqual(await p.play_song(ev, index=1), "仅返回链接")
        self.assertIn("过期", await p.play_song(ev, index=1))
        self.assertFalse(p._selection_tasks)
        p._play.assert_awaited_once_with(ev, self.songs[0])
        self.assertEqual(await p.play_song(ev, "测试"), "仅返回链接")

    async def test_search_error_is_not_empty_result_or_raw_error(self):
        p = self.plugin
        for error in (RuntimeError("private exception detail"), None):
            with self.subTest(error=error is not None):
                p.api.search.side_effect = error
                p.api.search.return_value = []
                ev = Message("点歌 测试")
                await collect(p.cmd_diange(ev))
                replies = list(ev.messages)
                replies += await collect(p.cmd_play_first(Message("直接点歌 测试")))
                replies.append(await p.search_songs(Message(), "测试"))
                replies.append(await p.play_song(Message(), "测试"))
                self.assertEqual(len(replies), 4)
                for reply in replies:
                    self.assertIn("搜索服务异常" if error else "没有找到", reply)
                    self.assertNotIn("private exception detail", reply)
                self.assertFalse(p.pending)
                self.assertFalse(p._selection_requests)
