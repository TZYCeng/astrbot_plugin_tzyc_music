"""只用本地临时文件和可控时钟验证清扫，不依赖宿主、网络或真实媒体。"""

import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from core import cache
from core.cache import AUDIO_TTL, CacheStats, FileCache

NOW = 1_800_000_000
QR = "login_qr_" + "c" * 32 + ".png"


class CacheTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.directory = self.root / "cache"
        self.directory.mkdir()
        self.cache = FileCache(self.directory, max_bytes=10, ttl=600)
        clock = patch.object(cache, "time")
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        self.clock.time.return_value = NOW
        self.clock.monotonic.return_value = 0

    def write(self, name, size=1, age=0):
        path = self.directory / name
        path.write_bytes(b"x" * size)
        os.utime(path, (NOW, NOW - age))
        return path

    def test_ttl_and_orphans_before_oldest_first_capacity_eviction(self):
        newest = self.write("playing_" + "a" * 32 + ".png", 6)
        oldest = self.write("selection_12345678.png", 2, age=300)
        audio = self.write("12_abcdef01.flac", 4, age=AUDIO_TTL - 1)
        expired = [
            self.write("comment_00abf021.png", age=600),
            self.write("12_" + "a" * 32 + ".mp3", age=AUDIO_TTL),
            self.write(QR),
        ]
        self.assertEqual(self.cache.sweep(), CacheStats(4, 0, 2, 10))
        self.assertFalse(any(p.exists() for p in [oldest, *expired]))
        self.assertTrue(newest.exists())
        self.assertTrue(audio.exists())
        self.assertEqual(self.cache.sweep(), CacheStats(0, 0, 2, 10))
        self.assertEqual(self.cache.sweep(force=True), CacheStats(2, 0, 0, 0))

    def test_shorter_ttl_applies_to_all_audio_types(self):
        files = FileCache(self.directory, max_bytes=100, ttl=5)
        for ext in ("mp3", "wav", "aac", "flac", "m4a", "ogg"):
            self.write(f"1_deadbeef.{ext}", age=5)
        self.assertEqual(files.sweep(), CacheStats(6, 0, 0, 0))

    def test_manual_and_auto_sweeps_respect_pins_and_grace_under_pressure(self):
        paths = [
            self.directory / name
            for name in ("42_deadbeef.mp3", QR, "playing_01234567.png")
        ]
        for path in paths:
            self.cache.pin(path)
            self.write(path.name, 5, age=999)
        self.write("selection_89abcdef.png")
        self.assertEqual(self.cache.sweep(), CacheStats(1, 0, 3, 15))
        self.cache.release(str(paths[-1]), grace=10)
        self.clock.monotonic.return_value = 9
        self.cache.release(paths[-1])  # 重复释放也不能缩短协议端宽限期。
        self.assertEqual(self.cache.sweep(force=True), CacheStats(0, 0, 3, 15))
        self.clock.monotonic.return_value = 10
        self.assertEqual(self.cache.sweep(), CacheStats(1, 0, 2, 10))
        self.assertFalse(paths[-1].exists())
        self.assertTrue(self.cache.discard(str(paths[1])))
        self.assertTrue(self.cache.discard(paths[1]))
        self.cache.release(paths[0])
        self.assertEqual(self.cache.sweep(force=True), CacheStats(1, 0, 0, 0))

    def test_expired_grace_pruned_even_without_sweeps(self):
        for i in range(30):
            self.clock.monotonic.return_value = i
            path = self.directory / f"playing_{i:08x}.png"
            self.cache.pin(path)
            self.cache.release(path, grace=2)
        self.assertEqual(len(self.cache._protected), 2)

    def test_pin_after_scan_before_unlink_protects_render_in_other_thread(self):
        path = self.write("comment_c001abcd.png")
        scanned, resume = threading.Event(), threading.Event()
        regular = cache._regular

        def pause_scan(target):
            info = regular(target)
            if not scanned.is_set():
                scanned.set()
                self.assertTrue(resume.wait(5))
            return info

        with (
            ThreadPoolExecutor(max_workers=2) as pool,
            patch.object(cache, "_regular", pause_scan),
        ):
            sweep = pool.submit(self.cache.sweep, force=True)
            try:
                self.assertTrue(scanned.wait(5))
                pool.submit(self.cache.pin, path).result(timeout=5)
            finally:
                resume.set()
            self.assertEqual(sweep.result(timeout=5), CacheStats(0, 0, 1, 1))
            self.assertTrue(path.exists())
            self.cache.release(path)
            sweeps = [pool.submit(self.cache.sweep, force=True) for _ in range(2)]
            self.assertEqual(sum(f.result(timeout=5).removed for f in sweeps), 1)

    def test_cleanup_failure_is_counted_and_retryable(self):
        path = self.write("1_01234567.ogg", 8, age=30)
        self.write("selection_01234567.png", 5)
        unlink = Path.unlink

        def deny_oldest(target):
            if target == path:
                raise PermissionError
            unlink(target)

        with patch.object(Path, "unlink", deny_oldest):
            self.assertEqual(self.cache.sweep(), CacheStats(1, 1, 1, 8))
            self.cache.pin(path)
            self.assertFalse(self.cache.discard(path))
        self.assertEqual(self.cache.sweep(force=True), CacheStats(1, 0, 0, 0))

    def test_unrelated_files_credentials_api_and_nested_files_are_never_owned(self):
        api = self.root / "ncm_api_server"
        api.mkdir()
        nested = self.directory / "comment_00000001.png"
        nested.mkdir()
        protected = [
            self.root / "ncm_cookie.txt",
            api / QR,
            self.directory / "ncm_cookie.txt",
            self.directory / "personal.mp3",
            self.directory / "playing_01234567.png.bak",
            nested / QR,
        ]
        for path in protected:
            path.write_bytes(b"keep")
        traversal = self.directory / ".." / api.name / QR
        for path in [*protected, traversal, nested]:
            with self.assertRaises(ValueError):
                self.cache.pin(path)
            self.assertFalse(self.cache.discard(path))
        self.assertEqual(self.cache.sweep(force=True), CacheStats())
        self.assertTrue(all(p.read_bytes() == b"keep" for p in protected))

    def test_reject_symlinks_including_replaced_cache_directory(self):
        other = self.root / "ncm_api_server"
        other.mkdir()
        victim = other / QR
        victim.write_bytes(b"keep")
        link = self.directory / QR
        try:
            link.symlink_to(victim)
        except (OSError, NotImplementedError) as e:
            self.skipTest(f"当前系统不能创建符号链接：{e}")
        with self.assertRaises(ValueError):
            self.cache.pin(link)
        self.assertFalse(self.cache.discard(link))
        self.assertEqual(self.cache.sweep(force=True), CacheStats())
        self.assertTrue(link.is_symlink())
        self.directory.rename(self.root / "old-cache")
        self.directory.symlink_to(other, target_is_directory=True)
        with self.assertRaises(OSError):
            self.cache.pin(link)
        self.assertFalse(self.cache.discard(link))
        self.assertEqual(self.cache.sweep(force=True), CacheStats(failed=1))
        self.assertEqual(victim.read_bytes(), b"keep")
