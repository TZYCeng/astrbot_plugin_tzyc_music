"""Offline search → menu → selection → delivery, using generated silence only."""

import base64
import io
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aiohttp import web
from PIL import Image

from .support import Config, Event, StarTools, api_module, main_module, serve


class MusicLibraryTests(unittest.IsolatedAsyncioTestCase):
    async def test_search_selection_and_fallback_to_complete_media(self):
        # Generate a valid, silent local fixture without bundling a media file.
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as audio:
            audio.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
            audio.writeframes(bytes(1600))
        payload = buffer.getvalue()
        paths = []

        async def handler(request):
            paths.append(request.path)
            if request.path == "/search":
                form = await request.post()
                if form["s"] != "Blue Sky":
                    return web.json_response({"code": 400})
                songs = [{"id": 42, "name": "Blue Sky", "artists": [{"name": "Test"}]}]
                return web.json_response({"code": 200, "result": {"songs": songs}})
            if request.path == "/detail":
                return web.json_response({"songs": []})
            if request.path == "/song/url/v1":
                level = (await request.json())["level"]
                return web.json_response(
                    {
                        "data": [
                            {"url": f"{base}/{level}", "type": "wav", "level": level}
                        ]
                    }
                )
            if request.path == "/higher":
                return web.Response(
                    status=206,
                    body=payload[:32],
                    content_type="audio/wav",
                    headers={"Content-Range": f"bytes 0-31/{len(payload)}"},
                )
            if request.path == "/standard":
                return web.Response(body=payload, content_type="audio/wav")
            raise web.HTTPNotFound()

        async with serve(handler) as base:
            tmp = tempfile.TemporaryDirectory()
            self.addCleanup(tmp.cleanup)
            config = Config(
                ncm_api_base=base,
                quality="higher",
                ncm_web_enabled=False,
                meting_enabled=False,
                ncm_outer_enabled=False,
                send_mode="voice",
                send_play_card=False,
                send_comment_card=False,
                send_lyrics_forward=False,
                load_mode="base64",
            )
            with patch.object(StarTools, "get_data_dir", return_value=Path(tmp.name)):
                plugin = main_module.NcmPlayerPlugin(None, config)
            self.addAsyncCleanup(plugin.terminate)
            plugin.api.SEARCH_URL = base + "/search"
            plugin.api.DETAIL_URL = base + "/detail"
            event = Event()
            event.message_str = "点歌 Blue Sky"
            event.stop_event = lambda: None
            event.bot = AsyncMock()
            self.assertEqual([x async for x in plugin.cmd_diange(event, "Blue")], [])
            self.assertEqual(len(event.messages), 1)
            with Image.open(event.messages[0][0].args[0]) as menu:
                self.assertEqual(menu.size, (780, 296))
                menu.verify()
            event.message_str = "1"
            with patch.object(api_module.asyncio, "sleep", new_callable=AsyncMock):
                await plugin.pick_by_number(event)
            self.assertIsNone(plugin._get_pending(event))
            self.assertIn("/higher", paths)
            self.assertEqual(paths[-1], "/standard")
            event.bot.send_private_msg.assert_awaited_once()
            record = event.bot.send_private_msg.await_args.kwargs["message"][0]
            self.assertEqual(record["type"], "record")
            field = record["data"]["file"]
            self.assertTrue(field.startswith("base64://"))
            self.assertEqual(base64.b64decode(field[9:]), payload)
            self.assertIn("标准 128k", plugin._last_playback)
            self.assertEqual(len(plugin._active_downloads), 1)
            for file in list(plugin._active_downloads):
                plugin._expire_audio(file)
