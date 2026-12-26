"""供日志、播放回退及诊断使用的有限错误分类；不读取异常正文。"""

import asyncio
import json

import aiohttp

ERROR_CODES = frozenset(
    {
        "timeout",
        "network",
        "http",
        "redirect",
        "json",
        "size",
        "mime",
        "incomplete",
        "invalid",
        "io",
        "search",
        "request",
        "cancelled",
        "unknown",
    }
)


class RequestError(RuntimeError):
    """请求失败。message 只传本地文案；上游异常和响应内容不得拼入。"""

    code = "request"

    def __init__(self, message: str = "请求失败", *, code: str | None = None):
        super().__init__(message)
        if code in ERROR_CODES:
            self.code = code


class ResponseError(RequestError, ValueError):
    """响应无法使用，同时保留既有调用方的 ValueError 捕获方式。"""

    code = "invalid"


class SearchError(RequestError):
    """搜索服务不可用或返回了不可用的业务响应。"""

    code = "search"


def error_code(exc: BaseException) -> str:
    """只返回稳定的短分类，绝不输出动态异常类名、URL、响应或密钥。"""
    if isinstance(exc, RequestError):
        return exc.code if exc.code in ERROR_CODES else "request"
    if isinstance(exc, asyncio.CancelledError):
        return "cancelled"
    if isinstance(exc, asyncio.TimeoutError):
        return "timeout"
    if isinstance(exc, aiohttp.TooManyRedirects):
        return "redirect"
    if isinstance(exc, (json.JSONDecodeError, aiohttp.ContentTypeError)):
        return "json"
    if isinstance(exc, aiohttp.ClientResponseError):
        return "http"
    if isinstance(exc, aiohttp.ClientPayloadError):
        return "incomplete"
    if isinstance(exc, (aiohttp.ClientError, ConnectionError)):
        return "network"
    if isinstance(exc, OSError):
        return "io"
    if isinstance(exc, (ValueError, TypeError, LookupError, AttributeError)):
        return "invalid"
    return "unknown"
