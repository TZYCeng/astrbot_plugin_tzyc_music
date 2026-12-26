"""管理插件自有 API：Release 下载、校验、隔离运行、删除和重装。

所有可写文件均位于 StarTools.get_data_dir() 下。仅操作自己创建的子进程，
不会删除系统临时目录或停止外部 API。上游项目及 MIT 许可见 README。
"""

import asyncio
import hashlib
import os
import platform
import re
import shutil
import socket
from collections import deque
from collections.abc import Callable, Coroutine
from contextlib import suppress
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import urlsplit

import aiohttp
from astrbot.api import logger

from .errors import RequestError, error_code
from .http import HttpClient, public_endpoint

RELEASE_TAG = "v4.40.1"
RELEASE_BASE = (
    "https://github.com/NeteaseCloudMusicApiEnhanced/api-enhanced"
    f"/releases/download/{RELEASE_TAG}"
)
# 固定版本的 GitHub Release 资产摘要，防止加速站错误页面/半成品被执行。
ASSET_DIGESTS = {
    "ncm-api-linux-x64": (
        74628988,
        "295c2cc170332b29fe7d895724131007385543d5ad982c6375a3eab68f69056c",
    ),
    "ncm-api-macos-x64": (
        80257200,
        "7b783ef1be51d8b8a330ebcd8d6262b9994e2c89f5e835d8a55eb73c65ae576c",
    ),
    "ncm-api-win-x64.exe": (
        66018387,
        "756ccbedda4593d65b6e8aa8139af8a93224fe8339f3a70308bd04be0c2e8424",
    ),
}
_ASSETS = {
    ("linux", "x86_64"): "ncm-api-linux-x64",
    ("linux", "amd64"): "ncm-api-linux-x64",
    ("darwin", "x86_64"): "ncm-api-macos-x64",
    ("darwin", "arm64"): "ncm-api-macos-x64",  # 需要系统安装 Rosetta。
    ("windows", "amd64"): "ncm-api-win-x64.exe",
    ("windows", "x86_64"): "ncm-api-win-x64.exe",
}
DEFAULT_ACCELERATORS = ["https://ghfast.top/", "https://gh-proxy.com/"]
_DOWNLOAD_TIMEOUT = aiohttp.ClientTimeout(total=3600, connect=15, sock_read=60)
_STOP_TIMEOUT = 5
_MAX_LOG_LINE = 1024
_LOG_OMITTED = "[未识别 API 日志已省略]"
_LOG_EVENTS = {
    "service started": "[API 启动]",
    "EADDRINUSE": "[API 端口占用]",
    "EACCES": "[API 权限不足]",
    "ENOENT": "[API 文件不存在]",
    "ETIMEDOUT": "[API 请求超时]",
    "ECONNREFUSED": "[API 连接被拒绝]",
    "ECONNRESET": "[API 连接重置]",
}
_T = TypeVar("_T")


def sanitize_api_log(text: str) -> str:
    """只输出固定事件，不转发原文：凭据、请求体及其任意片段均不可信。"""
    return _LOG_EVENTS.get(text.removesuffix("\r"), _LOG_OMITTED) if text else ""


async def _finish(coro: Coroutine[Any, Any, _T]) -> _T:
    """持锁等不可中断的资源操作结束；即使反复取消，也不遗留后台写入或进程。"""
    task = asyncio.create_task(coro)
    cancelled = False
    try:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
        return task.result()
    finally:
        if cancelled:
            raise asyncio.CancelledError


class EmbeddedNcmServer:
    def __init__(
        self,
        data_dir: Path,
        port: int = 13000,
        proxy: str = "",
        mirror: str = "",
        acceleration_enabled: bool = True,
        accelerators: list[str] | None = None,
        log_output: bool = False,
        on_exit: Callable[[int], None] | None = None,
    ):
        self.dir = Path(data_dir).resolve() / "ncm_api_server"
        self.runtime_dir = self.dir / "runtime"
        self.port = int(port)
        self.proxy = public_endpoint(proxy) or None
        self.acceleration_enabled = acceleration_enabled
        configured = DEFAULT_ACCELERATORS if accelerators is None else accelerators
        if not isinstance(configured, list):
            raise ValueError("GitHub 加速地址必须是列表")
        self.accelerators = [
            public_endpoint(item) for item in ([mirror] if mirror else []) + configured
        ]
        self.log_output = log_output
        self._on_exit = on_exit
        self.process: asyncio.subprocess.Process | None = None
        self.last_exit_code: int | None = None
        self._watch_task: asyncio.Task | None = None
        self._log_tasks: list[asyncio.Task] = []
        self._lock = asyncio.Lock()
        self.recent_logs: deque[str] = deque(maxlen=20)
        self.last_error = ""
        self.version = ""
        self.state = "未启动"

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def _asset_name(self) -> str:
        key = (platform.system().lower(), platform.machine().lower())
        if key not in _ASSETS:
            raise RuntimeError(f"内置服务不支持 {key[0]}/{key[1]}，请使用外部 API")
        return _ASSETS[key]

    @property
    def bin_path(self) -> Path:
        return self.dir / self._asset_name()

    def download_urls(self) -> list[str]:
        official = f"{RELEASE_BASE}/{self._asset_name()}"
        urls = []
        if self.acceleration_enabled:
            for prefix in self.accelerators:
                prefix = str(prefix).strip()
                parts = urlsplit(prefix)
                if (
                    parts.scheme in ("http", "https")
                    and parts.netloc
                    and not parts.query
                    and not parts.fragment
                ):
                    urls.append(f"{prefix.rstrip('/')}/{official}")
        return list(dict.fromkeys([*urls, official]))

    def _verify_binary(self, path: Path) -> bool:
        size, expected = ASSET_DIGESTS[self._asset_name()]
        if not path.is_file() or path.is_symlink() or path.stat().st_size != size:
            return False
        digest = hashlib.sha256()
        with path.open("rb") as file:
            for chunk in iter(lambda: file.read(1 << 20), b""):
                digest.update(chunk)
        return digest.hexdigest() == expected

    async def ensure_binary(self):
        self._check_owned_dir()
        path = self.bin_path
        if await _finish(asyncio.to_thread(self._verify_binary, path)):
            path.chmod(0o755)
            return
        self.state = "下载中"
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".part")
        size, _ = ASSET_DIGESTS[self._asset_name()]
        try:
            for index, url in enumerate(self.download_urls(), 1):
                # 只在同一次、同一个源的重试中续传，不能拼接不同镜像的响应。
                tmp.unlink(missing_ok=True)
                for attempt in range(2):
                    try:
                        await self._download(url, tmp, size)
                        if not await _finish(
                            asyncio.to_thread(self._verify_binary, tmp)
                        ):
                            raise ValueError("Release 文件大小或 SHA-256 不匹配")
                        os.replace(tmp, path)
                        path.chmod(0o755)
                        logger.info(f"[ncm_player] API {RELEASE_TAG} 下载校验完成")
                        return
                    except (
                        ValueError,
                        RequestError,
                        asyncio.TimeoutError,
                        OSError,
                    ) as exc:
                        logger.warning(
                            f"[ncm_player] API 下载源 #{index} "
                            f"第 {attempt + 1} 次失败: {error_code(exc)}"
                        )
                        if isinstance(exc, ValueError):
                            tmp.unlink(missing_ok=True)
            raise RuntimeError("API 所有下载源失败，请检查 GitHub 加速地址、网络或代理")
        finally:
            tmp.unlink(missing_ok=True)

    async def _download(self, url: str, tmp: Path, expected_size: int):
        offset = tmp.stat().st_size if tmp.exists() else 0
        if offset >= expected_size:
            tmp.unlink()
            offset = 0
        headers = {"Range": f"bytes={offset}-"} if offset else {}
        async with HttpClient(proxy=self.proxy) as client:
            async with client.request(
                "GET", url, headers=headers, timeout=_DOWNLOAD_TIMEOUT
            ) as resp:
                if resp.status == 206:
                    match = re.fullmatch(
                        r"bytes (\d+)-(\d+)/(\d+)",
                        resp.headers.get("Content-Range", ""),
                    )
                    if (
                        not match
                        or int(match[1]) != offset
                        or int(match[3]) != expected_size
                    ):
                        raise ValueError("无效的续传 Content-Range")
                elif resp.status != 200:
                    raise ValueError(f"意外下载状态 {resp.status}")
                append = offset > 0 and resp.status == 206
                written = offset if append else 0
                with tmp.open("ab" if append else "wb") as file:
                    async for chunk in client.iter_bytes(
                        resp, limit=expected_size - written, chunk_size=1 << 20
                    ):
                        written += len(chunk)
                        file.write(chunk)
                if written != expected_size:
                    raise RequestError("Release 下载不完整", code="incomplete")

    def _check_owned_dir(self):
        if self.dir.is_symlink() or self.dir.resolve() != self.dir:
            raise RuntimeError("API 托管目录不是独立普通目录，拒绝操作")

    def _check_port(self):
        if not 1 <= self.port <= 65535:
            raise ValueError("API 端口必须在 1-65535 之间")
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", self.port))
            except OSError as exc:
                raise RuntimeError(
                    f"端口 {self.port} 已被占用或无法绑定，请修改内置服务端口"
                ) from exc

    async def _read_logs(self, stream: asyncio.StreamReader):
        # 持续排空管道。超长记录丢弃至换行，不能把尾部当作另一条记录。
        pending = b""
        discard = False
        while chunk := await stream.read(4096):
            while chunk:
                part, sep, chunk = chunk.partition(b"\n")
                if len(pending) + len(part) > _MAX_LOG_LINE:
                    discard = True
                if not discard:
                    pending += part
                    if sep:
                        self._log_line(pending)
                if sep:
                    pending = b""
                    discard = False
        if pending and not discard:
            self._log_line(pending)

    def _log_line(self, raw: bytes):
        line = sanitize_api_log(raw.decode("utf-8", errors="replace"))
        if line:
            self.recent_logs.append(line)
            if self.log_output:
                logger.info(f"[ncm_api] {line}")

    async def _spawn(self, env: dict[str, str]):
        # 即使调用方在创建进程时取消，也要先接管句柄，交给 _stop 回收。
        self.process = await asyncio.create_subprocess_exec(
            str(self.bin_path),
            cwd=str(self.dir),
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._log_tasks = [
            asyncio.create_task(self._read_logs(stream))
            for stream in (self.process.stdout, self.process.stderr)
            if stream is not None
        ]

    async def _start(self) -> str:
        if self.process:
            if self.process.returncode is None and self.state == "运行中":
                return self.base_url
            # 退出信号可能已到达，但监控任务尚未拿到锁；重启前先结算上一代。
            if self._watch_task and self.process.returncode is not None:
                self._record_exit(self.process.returncode)
            await self._stop()
        self.last_error = ""
        self.last_exit_code = None
        self.recent_logs.clear()
        stage = "端口检查"
        try:
            self._check_port()
            stage = "程序下载或校验"
            await self.ensure_binary()
            stage = "运行目录检查"
            if (
                self.runtime_dir.is_symlink()
                or self.runtime_dir.resolve() != self.runtime_dir
            ):
                raise RuntimeError("API 临时目录必须位于插件托管目录内")
            self.runtime_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            # 独立可执行文件无需继承宿主的令牌、代理、调试开关或运行时注入项。
            env = {
                name: os.environ[name]
                for name in ("SYSTEMROOT", "WINDIR", "LANG", "LC_ALL", "TZ")
                if name in os.environ
            }
            # 上游临时文件与宿主隔离。
            env.update(
                {
                    "PORT": str(self.port),
                    "HOST": "127.0.0.1",
                    "TMP": str(self.runtime_dir),
                    "TEMP": str(self.runtime_dir),
                    "TMPDIR": str(self.runtime_dir),
                }
            )
            self.state = "启动中"
            stage = "进程创建"
            await _finish(self._spawn(env))
            stage = "版本健康检查"
            await self._wait_ready()
            if self.process.returncode is not None:
                raise RuntimeError("API 子进程在启动期间退出")
            self.state = "运行中"
            self._watch_task = asyncio.create_task(self._watch_exit(self.process))
            logger.info(f"[ncm_player] 内置 API {RELEASE_TAG} 已就绪")
            return self.base_url
        except asyncio.CancelledError:
            await self._stop()
            raise
        except Exception as exc:
            if self.process is not None:
                self.last_exit_code = self.process.returncode
            await self._stop()
            self.last_error = f"API {stage}失败（{error_code(exc)}）"
            self.state = "启动失败"
            raise RuntimeError(self.last_error) from None

    async def _wait_ready(self, timeout: float = 60):
        deadline = asyncio.get_running_loop().time() + timeout
        async with HttpClient() as client:
            while asyncio.get_running_loop().time() < deadline:
                if not self.process or self.process.returncode is not None:
                    code = self.process.returncode if self.process else "无进程"
                    raise RuntimeError(f"API 子进程退出(code={code})")
                try:
                    async with client.request(
                        "GET",
                        f"{self.base_url}/inner/version",
                        timeout=2,
                        allow_redirects=False,
                    ) as resp:
                        data = await client.read_json(resp)
                        version = (data.get("data") or {}).get("version")
                        if (
                            resp.status == 200
                            and data.get("code") == 200
                            and version in (RELEASE_TAG, RELEASE_TAG[1:])
                        ):
                            self.version = version
                            return
                except (RequestError, AttributeError):
                    pass
                await asyncio.sleep(0.25)
        raise RuntimeError("API 启动超时或版本健康检查失败")

    def _record_exit(self, code: int):
        # 就绪后任何非主动退出（含 0）都意味着本地地址失效。先撤销再让出事件循环。
        self.process = None
        self.version = ""
        self.state = "异常退出"
        self.last_exit_code = code
        self.last_error = f"内置 API 异常退出（退出码 {code}）"
        logger.warning(f"[ncm_player] {self.last_error}")
        if self._on_exit is not None:
            try:
                self._on_exit(code)
            except Exception as exc:
                logger.warning(f"[ncm_player] API 退出回调失败: {error_code(exc)}")

    async def _watch_exit(self, proc: asyncio.subprocess.Process):
        try:
            code = await proc.wait()
        except Exception as exc:
            logger.warning(f"[ncm_player] API 退出监控改用轮询: {error_code(exc)}")
            while proc.returncode is None:
                await asyncio.sleep(0.25)
            code = proc.returncode
        async with self._lock:
            if (
                self.process is not proc
                or self._watch_task is not asyncio.current_task()
            ):
                return
            self._watch_task = None
            self._record_exit(code)
            await self._close_logs()

    async def _close_logs(self):
        tasks, self._log_tasks = self._log_tasks, []
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _stop(self):
        # 调用方持有 _lock。即使维护超时或卸载重复取消，仍等回收完毕再释放锁。
        await _finish(self._shutdown())

    async def _shutdown(self):
        watcher, self._watch_task = self._watch_task, None
        if watcher is not None:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
        proc = self.process
        self.version = ""
        self.state = "停止中"
        try:
            if proc is not None and proc.returncode is None:
                with suppress(ProcessLookupError):
                    proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=_STOP_TIMEOUT)
                except asyncio.TimeoutError:
                    if proc.returncode is None:
                        with suppress(ProcessLookupError):
                            proc.kill()
                        await asyncio.wait_for(proc.wait(), timeout=_STOP_TIMEOUT)
        except Exception as exc:
            # 不能确认退出时保留句柄，后续可重试停止，禁止继续删除或启动第二个实例。
            self.state = "停止失败"
            self.last_error = f"API 停止失败（{error_code(exc)}）"
            raise RuntimeError(self.last_error) from None
        finally:
            await self._close_logs()
        self.process = None
        self.state = "已停止"

    async def start(self) -> str:
        async with self._lock:
            return await self._start()

    async def stop(self):
        async with self._lock:
            await self._stop()

    async def _remove_files(self):
        self._check_owned_dir()
        if self.dir.exists():
            await _finish(asyncio.to_thread(shutil.rmtree, self.dir))

    async def remove(self):
        async with self._lock:
            await self._stop()
            await self._remove_files()
            self.state = "已删除"

    async def reinstall(self) -> str:
        async with self._lock:
            await self._stop()
            await self._remove_files()
            return await self._start()
