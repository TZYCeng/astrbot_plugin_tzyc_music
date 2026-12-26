"""真实 Pillow + 受控工作线程；无需宿主、网络、外部图片或指定字体。"""

import asyncio
import importlib
import tempfile
import threading
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image, ImageFont

from .support import api_module

renderer = importlib.import_module("_ncm_test_plugin.core.renderer")
RenderPool = importlib.import_module("_ncm_test_plugin.core.render_pool").RenderPool
FileCache = importlib.import_module("_ncm_test_plugin.core.cache").FileCache


def png(size=(8, 4)):
    out = BytesIO()
    Image.new("RGB", size, "red").save(out, "PNG")
    return out.getvalue()


class RendererTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cache = FileCache(self.root, max_bytes=1, ttl=0)
        self.cards = renderer.CardRenderer(self.root, cache=self.cache)

    def test_decode_budget_checked_before_pixel_load(self):
        data = png()
        self.assertEqual(renderer._load_square(data, 2).getpixel((0, 0)), (255, 0, 0))
        fallback = (4, 5, 6)
        for key, limit in (("_MAX_IMAGE_PIXELS", 31), ("_MAX_IMAGE_SIDE", 7)):
            with self.subTest(key=key), patch.object(renderer, key, limit):
                with patch.object(Image.Image, "convert") as convert:
                    image = renderer._load_square(data, 2, fallback)
                    convert.assert_not_called()
                self.assertEqual(image.getpixel((0, 0)), fallback)
        bad = renderer._load_square(b"bad", 2, fallback)
        self.assertEqual(bad.getpixel((0, 0)), fallback)

    def test_real_cards_with_long_multiline_text_and_bounded_canvases(self):
        text = "很长\r\n" * 300_000
        song = api_module.Song(1, text, text, text)
        comment = api_module.Comment(text, text, 123)
        cards = self.cards
        paths = [
            cards.render_selection([song] * 200, [png()], text),
            cards.render_playing(song, b"bad", text, vip="mirror"),
            cards.render_comment(comment, song, png()),
        ]
        self.assertEqual(self.cache.sweep(force=True).removed, 0)
        for path in paths:
            with Image.open(path) as image:
                self.assertEqual(image.format, "PNG")
                self.assertLessEqual(image.width * image.height, 2_000_000)
                self.assertLessEqual(image.height, 1340)
                image.verify()
            self.cache.release(path)
        self.assertEqual(self.cache.sweep(force=True).removed, 3)

    def test_no_system_font_and_no_cache(self):
        default = getattr(ImageFont, "load_default_imagefont", ImageFont.load_default)
        cards = renderer.CardRenderer(self.root)
        song = api_module.Song(1, "第一首", "歌手")
        with patch.object(renderer, "_load_font", return_value=default()):
            path = cards.render_selection([song], [], "测试")
        self.assertTrue(Path(path).is_file())

    def test_no_local_eviction_and_partial_save_is_discarded(self):
        image = Image.new("RGB", (1, 1))
        paths = [self.cards._save(image, "playing") for _ in range(14)]
        self.assertTrue(all(Path(path).exists() for path in paths))

        def fail(path, fmt):
            path.write_bytes(b"partial")
            self.assertEqual(self.cache.sweep(force=True).removed, 0)
            raise OSError("fixture")

        with patch.object(Image.Image, "save", side_effect=fail):
            with self.assertRaisesRegex(OSError, "fixture"):
                self.cards._save(image, "comment")
        self.assertFalse(list(self.root.glob("comment_*.png")))
        for path in paths:
            self.cache.release(path)
        self.assertEqual(self.cache.sweep(force=True).removed, 14)


class PoolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.cache = Mock(spec=FileCache)
        self.pool = RenderPool(1, self.cache)
        self.addAsyncCleanup(self.pool.close)

    async def _consume(self, func):
        async with self.pool.render(func) as path:
            return path

    async def test_release_after_send_including_failure_and_cancellation(self):
        main = threading.get_ident()

        def render(*, value):
            self.assertNotEqual(threading.get_ident(), main)
            return value

        for exc in (None, ValueError, asyncio.CancelledError):
            self.cache.reset_mock()
            with self.subTest(exc=exc):
                try:
                    async with self.pool.render(render, value="fake.png") as path:
                        self.assertEqual(path, "fake.png")
                        self.cache.release.assert_not_called()
                        if exc:
                            raise exc()
                except (ValueError, asyncio.CancelledError) as error:
                    self.assertIs(type(error), exc)
                self.cache.release.assert_called_once_with("fake.png", grace=10)
                self.cache.discard.assert_not_called()

    async def test_cancelled_render_holds_slot_until_thread_finishes(self):
        started = asyncio.Event()
        unblock = threading.Event()
        loop = asyncio.get_running_loop()

        def slow():
            loop.call_soon_threadsafe(started.set)
            if not unblock.wait(5):
                raise TimeoutError("worker blocked")
            return "unused.png"

        executor = self.pool._executor
        with patch.object(executor, "submit", wraps=executor.submit) as submit:
            try:
                first = asyncio.create_task(self._consume(slow))
                await asyncio.wait_for(started.wait(), 2)
                first.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(first, 1)
                second = asyncio.create_task(self._consume(lambda: "next.png"))
                waiting = asyncio.create_task(self._consume(lambda: "queued.png"))
                await asyncio.sleep(0)
                waiting.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await waiting
                self.assertEqual(submit.call_count, 1)
                self.cache.discard.assert_not_called()
            finally:
                unblock.set()
            self.assertEqual(await asyncio.wait_for(second, 2), "next.png")
            self.assertEqual(submit.call_count, 2)
        self.cache.discard.assert_called_once_with("unused.png")
        self.cache.release.assert_called_once_with("next.png", grace=10)

    async def test_late_error_and_close_while_busy(self):
        started = asyncio.Event()
        unblock = threading.Event()
        loop = asyncio.get_running_loop()
        errors = Mock()
        previous = loop.get_exception_handler()
        loop.set_exception_handler(errors)
        self.addCleanup(loop.set_exception_handler, previous)

        def slow_error():
            loop.call_soon_threadsafe(started.set)
            unblock.wait(5)
            raise ValueError("late failure")

        try:
            task = asyncio.create_task(self._consume(slow_error))
            await asyncio.wait_for(started.wait(), 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            waiting = asyncio.create_task(self._consume(lambda: "never.png"))
            closing = asyncio.create_task(self.pool.close())
            await asyncio.sleep(0)
            self.assertFalse(closing.done())
        finally:
            unblock.set()
        await asyncio.wait_for(asyncio.gather(closing, self.pool.close()), 2)
        with self.assertRaises(RuntimeError):
            await waiting
        with self.assertRaises(RuntimeError):
            await self._consume(lambda: "never.png")
        self.cache.discard.assert_not_called()
        self.cache.release.assert_not_called()
        self.assertFalse(self.pool._jobs)
        errors.assert_not_called()
