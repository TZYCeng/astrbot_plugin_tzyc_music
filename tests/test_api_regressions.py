import gzip
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, mock_open, patch

from aiohttp import web

from .support import api_module, auth, fake_cookie, serve

NetEaseAPI = api_module.NetEaseAPI
SearchError = api_module.SearchError


class SearchRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def test_business_error_and_malformed_response_are_not_empty_results(self):
        mode = "business"

        async def handler(request):
            if mode == "business":
                return web.json_response(
                    {"code": 503, "msg": "temporary secret should not escape"}
                )
            return web.json_response({"code": 200})

        async with serve(handler) as base:
            api = NetEaseAPI()
            self.addAsyncCleanup(api.close)
            api.SEARCH_URL = base + "/search"
            with self.assertRaises(SearchError) as business:
                await api.search("test")
            self.assertIn("503", str(business.exception))
            self.assertNotIn("temporary", str(business.exception))

            mode = "malformed"
            with self.assertRaises(SearchError) as malformed:
                await api.search("test")
            self.assertIn("缺少", str(malformed.exception))

    async def test_empty_song_list_remains_a_valid_no_result(self):
        async def handler(request):
            return web.json_response({"code": 200, "result": {"songs": []}})

        async with serve(handler) as base:
            api = NetEaseAPI()
            self.addAsyncCleanup(api.close)
            api.SEARCH_URL = base + "/search"
            self.assertEqual(await api.search("unknown"), [])

    async def test_song_count_zero_without_songs_is_a_valid_no_result(self):
        async def handler(request):
            return web.json_response({"code": 200, "result": {"songCount": 0}})

        async with serve(handler) as base:
            api = NetEaseAPI()
            self.addAsyncCleanup(api.close)
            api.SEARCH_URL = base + "/search"
            self.assertEqual(await api.search("unknown"), [])

    async def test_search_redirect_is_not_followed(self):
        hits = []

        async def handler(request):
            if request.path == "/sink":
                hits.append("sink")
                return web.json_response({"code": 200, "result": {"songs": []}})
            return web.Response(status=307, headers={"Location": base + "/sink"})

        async with serve(handler) as base:
            api = NetEaseAPI()
            self.addAsyncCleanup(api.close)
            api.SEARCH_URL = base + "/search"
            with self.assertRaises(SearchError):
                await api.search("test")
            self.assertEqual(hits, [])


class AuthRequestRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def test_auth_requests_do_not_follow_redirects(self):
        hits = []

        async def handler(request):
            if request.path == "/sink":
                hits.append(request.path)
                return web.json_response({"code": 200, "data": {}})
            return web.Response(status=307, headers={"Location": base + "/sink"})

        async with serve(handler) as base:
            api = NetEaseAPI(ncm_api_base=base, cookie=fake_cookie("fixture"))
            self.addAsyncCleanup(api.close)
            with self.assertRaisesRegex(RuntimeError, "重定向"):
                await api._api_request("/login/status")
            with self.assertRaisesRegex(RuntimeError, "重定向"):
                await api.qr_check("key")
            with self.assertRaises(ValueError):
                await api.send_captcha("13800000000")
            with self.assertRaises(ValueError):
                await api.login_cellphone("13800000000", "1234")
            with self.assertRaisesRegex(RuntimeError, "重定向"):
                await api._get(
                    base + "/private", auth=True, cookie=fake_cookie("fixture")
                )
            self.assertEqual(hits, [])


class AccountProbeRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_account_state_is_not_an_explicit_logout(self):
        async def status(request):
            return web.json_response(payload)

        async def unavailable(request):
            return web.Response(status=503)

        async with serve(status) as first, serve(unavailable) as second:
            api = NetEaseAPI(cookie=fake_cookie("fixture"))
            self.addAsyncCleanup(api.close)
            api.set_api_sources([("状态服务", first), ("故障服务", second)])
            api.account = auth.AccountState(
                login_valid=True, vip=True, uid="old-account"
            )
            for payload in (
                {},
                {"code": 200, "data": {}},
                {"data": {"code": 200}},
                {"data": {"account": {}}},
            ):
                with self.subTest(payload=payload):
                    self.assertTrue(await api.probe_login(force=True))
                    self.assertEqual(api.account.reason, "stale")
                    self.assertEqual(api.account.uid, "old-account")
                    self.assertTrue(api.account.vip)

            payload = {"data": {"code": 200, "account": None}}
            self.assertFalse(await api.probe_login(force=True))
            self.assertEqual(api.account.reason, "no_account")
            self.assertIn("明确拒绝", api.account.error)

    async def test_explicit_rejection_is_not_hidden_by_other_service_failure(self):
        async def rejected(request):
            return web.json_response({"data": {"code": 301}})

        async def unavailable(request):
            return web.Response(status=503)

        async with serve(rejected) as first, serve(unavailable) as second:
            api = NetEaseAPI(cookie=fake_cookie("fixture"))
            self.addAsyncCleanup(api.close)
            api.set_api_sources([("拒绝服务", first), ("故障服务", second)])
            api.account = auth.AccountState(
                login_valid=True,
                vip=True,
                membership="VIP",
                uid="old-account",
            )
            self.assertFalse(await api.probe_login(force=True))
            self.assertFalse(api.account.login_valid)
            self.assertEqual(api.account.reason, "bad_code")
            self.assertIn("明确拒绝", api.account.error)

    async def test_pure_network_failure_preserves_old_state_with_stale_marker(self):
        async def unavailable(request):
            return web.Response(status=503)

        async with serve(unavailable) as first, serve(unavailable) as second:
            api = NetEaseAPI(cookie=fake_cookie("fixture"))
            self.addAsyncCleanup(api.close)
            api.set_api_sources([("故障一", first), ("故障二", second)])
            api.account = auth.AccountState(
                login_valid=True,
                vip=True,
                membership="VIP",
                uid="old-account",
            )
            self.assertTrue(await api.probe_login(force=True))
            self.assertTrue(api.account.login_valid)
            self.assertTrue(api.account.vip)
            self.assertEqual(api.account.uid, "old-account")
            self.assertEqual(api.account.reason, "stale")
            self.assertIn("暂不可用", api.account.error)


class DownloadRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def test_full_206_accepts_case_insensitive_range_unit(self):
        async def handler(request):
            return web.Response(
                status=206,
                body=b"audio fixture",
                headers={"Content-Range": "Bytes 0-12/13"},
                content_type="audio/mpeg",
            )

        async with serve(handler) as base:
            api = NetEaseAPI()
            self.addAsyncCleanup(api.close)
            with patch.object(api_module, "open", mock_open(), create=True):
                written = await api.download(
                    base + "/full-range", "full-range.mp3", max_mb=1, timeout=1
                )
            self.assertEqual(written, len(b"audio fixture"))

    async def test_partial_206_is_rejected_but_full_fixture_is_accepted(self):
        async def handler(request):
            if request.path == "/partial":
                return web.Response(
                    status=206,
                    body=b"x" * 1024,
                    headers={"Content-Range": "bytes 0-1023/5000000"},
                    content_type="audio/mpeg",
                )
            if request.path == "/gzip":
                return web.Response(
                    body=gzip.compress(b"audio fixture"),
                    headers={
                        "Content-Encoding": "gzip",
                        "Content-Type": "audio/mpeg",
                    },
                )
            return web.Response(body=b"audio fixture", content_type="audio/mpeg")

        async with serve(handler) as base:
            api = NetEaseAPI()
            self.addAsyncCleanup(api.close)
            with tempfile.TemporaryDirectory() as tmp:
                dest = str(Path(tmp) / "partial.mp3")
                with patch.object(api_module.asyncio, "sleep", new_callable=AsyncMock):
                    with self.assertRaisesRegex(ValueError, "部分内容"):
                        await api.download(base + "/partial", dest, max_mb=1, timeout=1)
                self.assertFalse(Path(dest).exists())

                full = str(Path(tmp) / "full.mp3")
                written = await api.download(base + "/full", full, max_mb=1, timeout=1)
                self.assertEqual(written, len(b"audio fixture"))
                self.assertEqual(Path(full).read_bytes(), b"audio fixture")

                compressed = str(Path(tmp) / "compressed.mp3")
                written = await api.download(
                    base + "/gzip", compressed, max_mb=1, timeout=1
                )
                self.assertEqual(written, len(b"audio fixture"))
                self.assertEqual(Path(compressed).read_bytes(), b"audio fixture")

    async def test_short_probe_accepts_partial_206_and_rejects_explicit_error_body(
        self,
    ):
        async def handler(request):
            if request.path == "/partial":
                return web.Response(
                    status=206,
                    body=b"x" * 1024,
                    headers={"Content-Range": "bytes 0-1023/5000000"},
                    content_type="audio/mpeg",
                )
            return web.Response(
                body=b"<html><body>not found</body>", content_type="audio/mpeg"
            )

        async with serve(handler) as base:
            api = NetEaseAPI()
            self.addAsyncCleanup(api.close)
            self.assertTrue(await api.check_audio_url(base + "/partial"))
            self.assertFalse(await api.check_audio_url(base + "/error"))


if __name__ == "__main__":
    unittest.main()
