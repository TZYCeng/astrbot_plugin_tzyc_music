"""按消息方式准备媒体、发送及降级；不用真实账号、协议端或外部音源。"""

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from .support import Config, Event, StarTools, api_module, main_module


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = Config(
            ncm_web_enabled=False,
            meting_enabled=False,
            ncm_outer_enabled=False,
            send_play_card=True,
            send_comment_card=False,
            send_lyrics_forward=False,
        )
        with patch.object(StarTools, "get_data_dir", return_value=Path(tmp.name)):
            p = self.plugin = main_module.NcmPlayerPlugin(None, self.cfg)
        self.addAsyncCleanup(p.terminate)
        self.song = api_module.Song(42, "测试歌曲", "测试歌手")
        self.play = api_module.PlayInfo(
            url="https://example.invalid/test", level="standard", source="web"
        )

        async def candidates(*args):
            yield self.play

        p.api.iter_play_info = Mock(side_effect=candidates)
        p.api.check_audio_url = AsyncMock(return_value=False)
        p._download = AsyncMock(return_value=None)
        p.api.fetch_bytes = AsyncMock(return_value=None)
        p.renderer.render_playing = Mock(return_value="cover.png")
        p._notify_login_invalid = AsyncMock()
        p._send_comment_card = AsyncMock()
        p._send_lyrics_forward = AsyncMock()
        self.event = Event()
        self.event.bot = AsyncMock()

    async def test_card_only_never_prepares_audio_or_renders_quality(self):
        p = self.plugin
        self.cfg.update(
            send_mode="card", send_comment_card=True, send_lyrics_forward=True
        )
        for mode in ("file", "base64", "url"):
            with self.subTest(mode=mode):
                self.cfg["load_mode"] = mode
                self.event.bot.reset_mock()
                result = await p._play(self.event, self.song)
                self.event.bot.send_private_msg.assert_awaited_once_with(
                    user_id=123,
                    message=[{"type": "music", "data": {"type": "163", "id": "42"}}],
                )
                self.assertIn("音乐分享卡片", result)
                self.assertNotIn("音质", result)
                self.assertNotIn("来源", result)
                self.assertNotIn("失败", result)
        p.api.iter_play_info.assert_not_called()
        p._download.assert_not_awaited()
        p.api.check_audio_url.assert_not_awaited()
        p._notify_login_invalid.assert_not_awaited()
        p.api.fetch_bytes.assert_not_awaited()
        p.renderer.render_playing.assert_not_called()
        self.assertEqual(p._send_comment_card.await_count, 3)
        self.assertEqual(p._send_lyrics_forward.await_count, 3)
        self.assertFalse(self.event.messages)

    async def test_group_card_survives_audio_failure_in_auto_and_combinations(self):
        p = self.plugin
        self.event.get_group_id = lambda: "456"
        for mode in ("auto", "voice_card", "file_card", "voice_file_card"):
            with self.subTest(mode=mode):
                self.cfg["send_mode"] = mode
                self.event.bot.reset_mock()
                result = await p._play(self.event, self.song)
                self.assertIn("未能获取完整音频", result)
                self.assertIn("音乐分享卡片", result)
                self.assertNotIn("音质", result)
                self.assertIn(result, p._last_playback)
                self.event.bot.send_group_msg.assert_awaited_once_with(
                    group_id=456,
                    message=[{"type": "music", "data": {"type": "163", "id": "42"}}],
                )
                self.event.bot.upload_group_file.assert_not_awaited()
        self.assertEqual(p._download.await_count, 4)
        p.renderer.render_playing.assert_not_called()
        self.assertFalse(self.event.messages)

    async def test_no_candidates_still_attempts_card_before_link(self):
        p = self.plugin
        del p.api.iter_play_info  # 真实迭代器，所有音源均已关闭。
        self.event.bot.send_private_msg.side_effect = RuntimeError("rejected")
        result = await p._play(self.event, self.song)
        self.event.bot.send_private_msg.assert_awaited_once()
        self.assertIn("链接", result)
        self.assertNotIn("音质", result)
        self.assertEqual(len(self.event.messages), 1)
        self.assertIn(self.song.page_url, self.event.messages[0])

    async def test_media_only_modes_do_not_add_a_card(self):
        for mode in ("voice", "file", "voice_file"):
            with self.subTest(mode=mode):
                self.cfg["send_mode"] = mode
                self.event.messages.clear()
                result = await self.plugin._play(self.event, self.song)
                self.assertIn("链接", result)
                self.assertEqual(len(self.event.messages), 1)
                self.assertIn(self.song.page_url, self.event.messages[0])
        self.event.bot.send_private_msg.assert_not_awaited()

    async def test_url_file_card_skips_impossible_file_and_probe(self):
        self.cfg.update(load_mode="url", send_mode="file_card")
        result = await self.plugin._play(self.event, self.song)
        self.plugin.api.iter_play_info.assert_not_called()
        self.event.bot.upload_private_file.assert_not_awaited()
        self.assertIn("音乐分享卡片", result)
        self.assertNotIn("音质", result)

    async def test_url_probe_failure_falls_back_to_card(self):
        self.cfg.update(load_mode="url", send_mode="auto")
        result = await self.plugin._play(self.event, self.song)
        self.plugin.api.check_audio_url.assert_awaited_once_with(self.play.url)
        self.plugin._download.assert_not_awaited()
        self.assertIn("音乐分享卡片", result)
        self.assertNotIn("音质", result)

    async def test_audio_rejection_does_not_claim_audio_sent(self):
        self.cfg.update(load_mode="url", send_mode="auto")
        self.plugin.api.check_audio_url.return_value = True
        send = self.event.bot.send_private_msg
        send.side_effect = [RuntimeError("rejected"), None]
        result = await self.plugin._play(self.event, self.song)
        types = [c.kwargs["message"][0]["type"] for c in send.await_args_list]
        self.assertEqual(types, ["record", "music"])
        self.assertIn("音乐分享卡片", result)
        self.assertIn("音频投递未确认", result)
        self.assertNotIn("音质", result)
        self.assertNotIn("来源", result)
        self.plugin.renderer.render_playing.assert_not_called()
        self.assertFalse(self.event.messages)

    async def test_rejected_audio_and_card_never_add_cover_to_link(self):
        self.cfg.update(load_mode="url", send_mode="auto")
        self.plugin.api.check_audio_url.return_value = True
        send = self.event.bot.send_private_msg
        send.side_effect = RuntimeError("rejected")
        send_link = self.event.send
        for link_accepted in (True, False):
            with self.subTest(link_accepted=link_accepted):
                send.reset_mock()
                self.event.messages.clear()
                self.event.send = AsyncMock(
                    side_effect=send_link if link_accepted else RuntimeError("rejected")
                )
                result = await self.plugin._play(self.event, self.song)
                types = [c.kwargs["message"][0]["type"] for c in send.await_args_list]
                self.assertEqual(types, ["record", "music"])
                self.plugin.renderer.render_playing.assert_not_called()
                self.event.send.assert_awaited_once()
                if link_accepted:
                    self.assertIn("链接", result)
                    self.assertEqual(len(self.event.messages), 1)
                    self.assertIn(self.song.page_url, self.event.messages[0])
                else:
                    self.assertIn("投递失败", result)

    async def test_auto_stops_after_voice_and_combination_keeps_both(self):
        p = self.plugin
        self.cfg["load_mode"] = "url"
        p.api.check_audio_url.return_value = True
        send = self.event.bot.send_private_msg
        order = Mock()
        order.attach_mock(send, "deliver")
        order.attach_mock(p.renderer.render_playing, "cover")
        for mode, types in (("auto", ["record"]), ("voice_card", ["record", "music"])):
            with self.subTest(mode=mode):
                self.cfg["send_mode"] = mode
                self.event.messages.clear()
                order.reset_mock()
                result = await p._play(self.event, self.song)
                self.assertEqual(
                    [c.kwargs["message"][0]["type"] for c in send.await_args_list],
                    types,
                )
                self.assertEqual(
                    [c[0] for c in order.mock_calls],
                    ["deliver"] * len(types) + ["cover"],
                )
                self.assertEqual(len(self.event.messages), 1)  # 独立的 CD 封面图。
                self.assertIn("语音", result)
                self.assertIn("标准 128k", result)
                self.assertIn("官方网页", result)

    async def test_successful_file_delivery_also_gets_a_cover(self):
        self.cfg.update(load_mode="file", send_mode="file")
        self.plugin._download.return_value = Path("test.mp3")
        self.plugin.sender._try_file = AsyncMock()
        result = await self.plugin._play(self.event, self.song)
        self.plugin.sender._try_file.assert_awaited_once()
        self.assertIn("文件", result)
        self.plugin.renderer.render_playing.assert_called_once()
        self.assertEqual(len(self.event.messages), 1)

    async def test_auto_prefers_file_over_card_after_voice_failure(self):
        sender = self.plugin.sender
        sender._try_record = AsyncMock(side_effect=RuntimeError("rejected"))
        sender._try_file = AsyncMock()
        sender._try_card = AsyncMock()
        result = await sender.send(self.event, self.song, self.play, "test.mp3")
        self.assertEqual(result, "文件")
        sender._try_file.assert_awaited_once_with(
            self.event, self.song, "test.mp3", "mp3"
        )
        sender._try_card.assert_not_awaited()
        self.assertFalse(self.event.messages)

    async def test_delivery_plan_stays_stable_during_probe(self):
        self.cfg.update(load_mode="url", send_mode="voice", send_play_card=False)

        async def probe(url):
            self.cfg.update(load_mode="file", send_mode="card")
            return True

        self.plugin.api.check_audio_url.side_effect = probe
        result = await self.plugin._play(self.event, self.song)
        self.assertIn("语音", result)
        self.event.bot.send_private_msg.assert_awaited_once_with(
            user_id=123, message=[{"type": "record", "data": {"file": self.play.url}}]
        )

    async def test_terminal_failure_suppresses_extras_and_exception_details(self):
        self.cfg.update(
            send_mode="card", send_comment_card=True, send_lyrics_forward=True
        )
        event = Event()  # 无原生卡片能力。
        event.send = AsyncMock(side_effect=RuntimeError("sensitive-detail"))
        result = await self.plugin._play(event, self.song)
        self.assertIn("投递失败", result)
        self.assertNotIn("已发送", result)
        self.assertNotIn("sensitive-detail", self.plugin._last_playback)
        event.send.assert_awaited_once()
        self.plugin._send_comment_card.assert_not_awaited()
        self.plugin._send_lyrics_forward.assert_not_awaited()

    async def test_card_and_final_link_both_respect_timeout(self):
        self.cfg["send_mode"] = "card"
        self.plugin.sender.send_timeout = 0.02

        async def hang(*args, **kwargs):
            await asyncio.Event().wait()

        self.event.bot.send_private_msg.side_effect = hang
        self.event.send = AsyncMock(side_effect=hang)
        result = await asyncio.wait_for(self.plugin._play(self.event, self.song), 1)
        self.event.bot.send_private_msg.assert_awaited_once()
        self.event.send.assert_awaited_once()
        self.assertIn("投递超时", result)
        self.assertIn("未确认", result)
        self.assertNotIn("已发送", result)

    async def test_cancellation_is_not_a_delivery_failure_or_fallback(self):
        self.cfg["send_mode"] = "card"
        self.event.bot.send_private_msg.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await self.plugin._play(self.event, self.song)
        self.assertFalse(self.event.messages)
