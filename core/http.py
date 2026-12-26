"""插件 HTTP 边界：无共享 Cookie、显式代理与重定向策略、有界响应。"""

import asyncio
import ipaddress
import json
import re
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from urllib.parse import parse_qsl, urlsplit

import aiohttp

from .errors import RequestError, ResponseError, error_code

_JSON_MAX_BYTES = 4 * 1024 * 1024
_CREDENTIAL_HEADERS = {"cookie", "authorization", "proxy-authorization"}


def public_endpoint(value: str | None, *, query: bool = False) -> str:
    """Only public HTTP endpoints belong in persistent configuration."""
    if value is None:
        return ""
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return ""
        try:
            parts = urlsplit(value)
            _ = parts.port
            if (
                parts.scheme in {"http", "https"}
                and parts.hostname
                and "#" not in value
                and "\\" not in value
                and not parts.netloc.endswith(":")
                and parts.port != 0
                and not any(c in parts.netloc for c in "@%")
                and not any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value)
                and (
                    not parts.query
                    or (
                        query
                        and all(
                            name.casefold()
                            in {
                                "type",
                                "server",
                                "id",
                                "source",
                                "platform",
                                "format",
                                "quality",
                                "br",
                                "level",
                            }
                            for name, _ in parse_qsl(
                                parts.query, keep_blank_values=True, strict_parsing=True
                            )
                        )
                    )
                )
            ):
                return value
        except ValueError:
            pass
    raise ValueError("服务地址必须是无认证信息的公开 HTTP(S) 地址。")


def _timeout(value: float | aiohttp.ClientTimeout) -> aiohttp.ClientTimeout:
    if isinstance(value, aiohttp.ClientTimeout):
        return value
    return aiohttp.ClientTimeout(total=value)


def download_timeout(seconds: int) -> aiohttp.ClientTimeout:
    """下载只约束连接及读取停滞，整次点歌另有共享截止时间。"""
    return aiohttp.ClientTimeout(
        total=None, connect=10, sock_connect=10, sock_read=seconds
    )


class HttpClient:
    def __init__(
        self,
        proxy: str | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: float | aiohttp.ClientTimeout = 15,
    ):
        self.proxy = public_endpoint(proxy) or None
        # 不保存任何 Set-Cookie，避免账号切换或公开请求混入旧登录态。
        self.session = aiohttp.ClientSession(
            headers=headers,
            cookie_jar=aiohttp.DummyCookieJar(),
            timeout=_timeout(timeout),
        )

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.close()

    async def close(self):
        await self.session.close()

    def proxy_for(self, url: str) -> str | None:
        host = (urlsplit(url).hostname or "").rstrip(".")
        if host.lower() == "localhost":
            return None
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            return self.proxy
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
            address = address.ipv4_mapped
        return None if address.is_loopback else self.proxy

    @asynccontextmanager
    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        timeout: float | aiohttp.ClientTimeout | None = None,
        allow_redirects: bool = True,
        **kwargs,
    ) -> AsyncIterator[aiohttp.ClientResponse]:
        """仅公开 GET 可以跳转；即使误传 allow_redirects 也不转发凭据。"""
        try:
            public_get = (
                method.upper() == "GET"
                and urlsplit(url).username is None
                and not any(
                    key.lower() in _CREDENTIAL_HEADERS
                    for group in (self.session.headers, headers or {})
                    for key in group
                )
                and not any(
                    key in kwargs for key in ("auth", "cookies", "data", "json")
                )
            )
            if timeout is not None:
                kwargs["timeout"] = _timeout(timeout)
            response = await self.session.request(
                method,
                url,
                proxy=self.proxy_for(url),
                headers=headers,
                allow_redirects=allow_redirects and public_get,
                **kwargs,
            )
        except Exception as exc:
            raise RequestError(code=error_code(exc)) from None

        # 仅包装传输异常，不吞掉调用方的业务异常、磁盘错误或取消信号。
        try:
            async with response:
                if 300 <= response.status < 400:
                    raise RequestError("请求拒绝重定向", code="redirect")
                if not 200 <= response.status < 300:
                    raise RequestError("HTTP 状态异常", code="http")
                yield response
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise RequestError(code=error_code(exc)) from None

    @staticmethod
    async def read_sample(resp: aiohttp.ClientResponse, size: int) -> bytes:
        """探测只读前缀，不以完整对象的长度判断是否超限。"""
        if size <= 0:
            raise ValueError("采样长度必须为正数")
        return await resp.content.read(size)

    @staticmethod
    def _expected_length(
        resp: aiohttp.ClientResponse, require_full: bool
    ) -> int | None:
        # 未请求断点续传时，206 必须覆盖整个对象。压缩响应只校验范围，
        # Content-Length/Range 的传输长度不能与自动解压后的字节数比较。
        length = resp.content_length
        if require_full and resp.status == 206:
            match = re.fullmatch(
                r"bytes ([0-9]{1,20})-([0-9]{1,20})/([0-9]{1,20})",
                resp.headers.get("Content-Range", ""),
                flags=re.IGNORECASE,
            )
            if not match or int(match[1]) != 0 or int(match[2]) + 1 != int(match[3]):
                raise ResponseError("响应仅包含部分内容", code="incomplete")
            total = int(match[3])
            if length is not None and length != total:
                raise ResponseError(
                    "响应长度与 Content-Range 不一致", code="incomplete"
                )
            length = total
        return None if resp.headers.get("Content-Encoding") else length

    @classmethod
    async def iter_bytes(
        cls,
        resp: aiohttp.ClientResponse,
        *,
        limit: int,
        chunk_size: int = 65536,
        require_full: bool = False,
    ) -> AsyncIterator[bytes]:
        """先检查声明长度，再按解压后的实收字节限流；超限块不交给调用者。"""
        if chunk_size <= 0:
            raise ValueError("分块长度必须为正数")
        length = cls._expected_length(resp, require_full)
        if limit < 0 or (length is not None and length > limit):
            raise ResponseError("响应超过下载上限", code="size")
        received = 0
        async for chunk in resp.content.iter_chunked(chunk_size):
            received += len(chunk)
            if received > limit:
                raise ResponseError("响应超过下载上限", code="size")
            yield chunk
        if length is not None and received != length:
            raise ResponseError("响应长度与 Content-Length 不一致", code="incomplete")

    async def read_bytes(self, resp: aiohttp.ClientResponse, *, limit: int) -> bytes:
        body = bytearray()
        async for chunk in self.iter_bytes(resp, limit=limit, require_full=True):
            body.extend(chunk)
        return bytes(body)

    async def read_json(self, resp: aiohttp.ClientResponse):
        # 部分兼容 API 使用 text/plain，按 JSON 正文而非 MIME 识别。
        body = await self.read_bytes(resp, limit=_JSON_MAX_BYTES)
        try:
            return json.loads(body)
        except (ValueError, RecursionError):
            raise ResponseError("响应不是有效 JSON", code="json") from None

    async def json(self, method: str, url: str, **kwargs):
        async with self.request(method, url, **kwargs) as resp:
            return await self.read_json(resp)
