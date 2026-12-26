"""只使用回环 aiohttp 服务和本地字节夹具，绝不请求公网。"""

import asyncio
import gzip
import importlib
import unittest
from unittest.mock import AsyncMock, patch

import aiohttp
from aiohttp import web

from .support import api_module, fake_cookie, fake_query, serve

http = importlib.import_module("_ncm_test_plugin.core.http")
errors = importlib.import_module("_ncm_test_plugin.core.errors")
NetEaseAPI = api_module.NetEaseAPI


class HttpTests(unittest.IsolatedAsyncioTestCase):
    async def test_session_cookie_isolation_proxy_and_redirects(self):
        requests = []

        async def handler(request):
            requests.append((request.path, request.headers.get("Cookie")))
            if request.path == "/start":
                return web.Response(
                    status=307,
                    headers={"Location": "/end", "Set-Cookie": fake_cookie("private")},
                )
            return web.Response(text='{"ok":true}')

        proxy = "http://127.0.0.1:1"
        async with serve(handler) as base, http.HttpClient(proxy=proxy) as client:
            self.assertIsInstance(client.session.cookie_jar, aiohttp.DummyCookieJar)
            self.assertEqual(client.session.timeout.total, 15)
            for host in (
                "localhost.",
                "LOCALHOST",
                "127.1.2.3",
                "[::1]",
                "[::ffff:127.0.0.1]",
            ):
                self.assertIsNone(client.proxy_for("http://" + host))
            self.assertEqual(client.proxy_for("https://example.invalid"), proxy)
            self.assertEqual(
                await client.json("GET", base + "/start", timeout=2), {"ok": True}
            )
            self.assertEqual(requests, [("/start", None), ("/end", None)])
            for method, options in (
                ("POST", {}),
                ("GET", {"headers": {"coOKIE": fake_cookie("private")}}),
                ("GET", {"headers": {"Authorization": "fixture"}}),
                ("GET", {"allow_redirects": False}),
            ):
                with self.assertRaises(errors.RequestError) as caught:
                    await client.json(method, base + "/start", **options)
                self.assertEqual(errors.error_code(caught.exception), "redirect")
            self.assertEqual([path for path, _ in requests].count("/end"), 1)
        self.assertTrue(client.session.closed)

    async def test_errors_and_json_stream_limit_are_sanitized(self):
        async def handler(request):
            if request.path == "/http":
                return web.Response(status=502, reason="secret")
            if request.path == "/size":
                return web.Response(body=b'"' + b"x" * 32 + b'"')
            return web.Response(text="secret")

        async with serve(handler) as base, http.HttpClient() as client:
            with patch.object(http, "_JSON_MAX_BYTES", 32):
                for expected in ("http", "json", "size"):
                    with self.assertRaises(errors.RequestError) as caught:
                        await client.json("GET", f"{base}/{expected}" + fake_query())
                    self.assertEqual(errors.error_code(caught.exception), expected)
                    self.assertNotIn("secret", str(caught.exception))
                    self.assertNotIn(base, str(caught.exception))

    async def test_stream_limit_and_range_resume(self):
        async def handler(request):
            return web.Response(
                status=206,
                headers={"Content-Range": "bytes 2-5/6"},
                body=b"data",
            )

        async with serve(handler) as base, http.HttpClient() as client:
            async with client.request(
                "GET",
                base,
                headers={"Range": "bytes=2-"},
                timeout=aiohttp.ClientTimeout(total=2),
            ) as resp:
                chunks = [
                    part
                    async for part in client.iter_bytes(resp, limit=4, chunk_size=2)
                ]
                self.assertEqual(b"".join(chunks), b"data")
            async with client.request("GET", base) as resp:
                with self.assertRaisesRegex(ValueError, "部分内容"):
                    await client.read_bytes(resp, limit=6)

    async def test_timeout_cancellation_and_unknown_exceptions(self):
        class SecretException(Exception):
            def __str__(self):
                raise AssertionError("不应读取异常正文")

        self.assertEqual(errors.error_code(SecretException()), "unknown")
        self.assertEqual(
            errors.error_code(errors.RequestError(code="secret")), "request"
        )
        async with http.HttpClient() as client:
            for exc, code in (
                (asyncio.TimeoutError("secret"), "timeout"),
                (aiohttp.ClientConnectionError("secret"), "network"),
            ):
                with patch.object(client.session, "request", side_effect=exc):
                    with self.assertRaises(errors.RequestError) as caught:
                        await client.json("GET", "http://localhost/")
                    self.assertEqual(errors.error_code(caught.exception), code)
                    self.assertNotIn("secret", str(caught.exception))
            with patch.object(
                client.session, "request", side_effect=asyncio.CancelledError
            ):
                with self.assertRaises(asyncio.CancelledError):
                    await client.json("GET", "http://localhost/")


class ApiBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def test_version_only_returns_validated_text_without_login(self):
        received = []

        async def handler(request):
            received.append(
                (
                    request.method,
                    request.path,
                    request.headers.get("Cookie"),
                    await request.json(),
                )
            )
            return web.json_response({"code": 200, "data": {"version": version}})

        api = NetEaseAPI(cookie=fake_cookie("secret"))
        self.addAsyncCleanup(api.close)
        async with serve(handler) as base:
            for version in ("4.40.1", "v4.40.1"):
                self.assertEqual(await api.service_version(base + "/"), version)
            for version in (None, 3, "4.0.1\nsecret", "http://secret", "secret"):
                with self.assertRaises(errors.RequestError) as caught:
                    await api.service_version(base)
                self.assertNotIn("secret", str(caught.exception))
            self.assertEqual(
                set((method, path) for method, path, *_ in received),
                {("POST", "/inner/version")},
            )
            self.assertTrue(
                all(
                    not cookie and body == {"cookie": {}}
                    for _, _, cookie, body in received
                )
            )

    async def test_image_limit_mime_and_empty_url(self):
        exact = b"x" * (1 << 20)

        async def handler(request):
            if request.path == "/chunked":
                resp = web.StreamResponse(headers={"Content-Type": "image/png"})
                await resp.prepare(request)
                await resp.write(exact)
                await resp.write(b"x")
                return resp
            if request.path == "/compressed":
                return web.Response(
                    body=gzip.compress(exact + b"x"),
                    headers={"Content-Encoding": "gzip", "Content-Type": "image/png"},
                )
            if request.path == "/mime":
                return web.Response(text="secret")
            if request.path == "/empty":
                return web.Response(body=b"", content_type="image/png")
            body = exact if request.path == "/exact" else exact + b"x"
            return web.Response(body=body, content_type="image/png")

        api = NetEaseAPI(proxy="http://127.0.0.1:1", image_max_mb=1)
        self.addAsyncCleanup(api.close)
        self.assertIs(api.session, api.http.session)
        with patch.object(api.http, "request") as request:
            for url in ("", "  ", None):
                self.assertIsNone(await api.fetch_bytes(url))
            request.assert_not_called()
        async with serve(handler) as base:
            self.assertEqual(await api.fetch_bytes(base + "/exact"), exact)
            for path, code in (
                ("oversize", "size"),
                ("chunked", "size"),
                ("compressed", "size"),
                ("mime", "mime"),
                ("empty", "incomplete"),
            ):
                with self.assertLogs(api_module.logger, "WARNING") as logs:
                    self.assertIsNone(
                        await api.fetch_bytes(f"{base}/{path}" + fake_query())
                    )
                self.assertIn(code, logs.output[0])
                self.assertNotIn("secret", logs.output[0])
                self.assertNotIn(base, logs.output[0])

    async def test_revoked_embedded_source_is_not_reused_by_suspended_iterator(self):
        hits = []

        async def handler(request):
            hits.append(request.path)
            if request.path == "/login/status":
                return web.json_response({"data": {"account": {"id": 1}}})
            if request.path == "/vip/info":
                return web.json_response(
                    {"code": 200, "data": {"userId": 1, "vipType": 1}}
                )
            return web.json_response(
                {"data": [{"url": "http://example.invalid/fixture"}]}
            )

        api = NetEaseAPI(cookie=fake_cookie("secret"), web_enabled=False)
        self.addAsyncCleanup(api.close)
        async with serve(handler) as base:
            api.set_api_sources([("内置 API", base)])
            iterator = api.iter_play_info(1, "higher")
            self.assertEqual((await anext(iterator)).source, "ncm")
            before = list(hits)
            api.set_api_sources([])
            self.assertEqual([play.source async for play in iterator], ["outer"])
            with self.assertRaises(errors.RequestError):
                await api._probe_account(api.cookie, "内置 API", base)
            self.assertEqual(hits, before)

    async def test_diagnostics_trace_and_retry_never_show_credentials(self):
        hits = []

        async def handler(request):
            hits.append(request.path)
            return web.Response(status=503, reason="secret")

        api = NetEaseAPI(cookie=fake_cookie("secret"), web_enabled=False)
        self.addAsyncCleanup(api.close)
        self.assertEqual(api.image_max_mb, 4)
        async with serve(handler) as base:
            api.set_api_sources([(base + "" + fake_query(), base)])
            trace = api_module.PlaybackTrace()
            trace.record(base, fake_cookie("secret"))
            play = await anext(api.iter_play_info(1, "standard", trace))
            self.assertEqual(trace.last_code, "http")
            self.assertIn("http", trace.summary)
            self.assertEqual(play.source, "outer")
            with patch.object(
                api_module.asyncio, "sleep", new_callable=AsyncMock
            ) as delay:
                with self.assertLogs(api_module.logger, "WARNING") as logs:
                    with self.assertRaises(errors.RequestError):
                        await api.download(
                            base + "/test" + fake_query(), "unused", 1, 2
                        )
                delay.assert_awaited_once_with(3)
            self.assertEqual(hits.count("/test"), 2)
            for text in (
                api.account.error,
                trace.summary,
                play.fallback_reason,
                *logs.output,
            ):
                self.assertNotIn("secret", text)
                self.assertNotIn(base, text)
