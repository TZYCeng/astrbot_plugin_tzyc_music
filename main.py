import asyncio
import base64
import contextlib
import re
import time
import uuid
from pathlib import Path
from weakref import WeakValueDictionary

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Image, Node, Nodes, Plain
from astrbot.api.star import Context, Star, StarTools, register
from astrbot.core.utils.session_waiter import SessionController, session_waiter

from .core.auth import Cookie, LoginValue, has_music_u
from .core.cache import AUDIO_TTL, FileCache
from .core.credentials import LoginStore, web_login
from .core.errors import error_code
from .core.http import public_endpoint
from .core.ncm_api import (
    NetEaseAPI,
    PlaybackTrace,
    PlayInfo,
    Song,
    normalize_quality,
)
from .core.ncm_server import RELEASE_TAG, EmbeddedNcmServer
from .core.render_pool import RenderPool
from .core.renderer import CardRenderer
from .core.runtime import Limits, MusicRuntime, Rejected, current_trace, setting
from .core.sender import SongSender

PENDING_EXPIRE = 300  # 关键词与 LLM 选单有效期（秒）
COMMAND_EXPIRE = 120  # /点歌 选单有效期（秒）
_SELECTION_CANCEL = ("取消", "算了", "不用了")
_SELECTION_REPLY = r"^\s*(?:\d{1,2}|取消|算了|不用了)\s*$"
_SelectionKey = tuple[str, str]
LYRICS_PER_NODE = 30  # 合并转发每条消息的歌词行数
INVALID_NOTICE_INTERVAL = 600  # 登录失效提示最小间隔（秒），避免刷屏
CAPTCHA_COOLDOWN = 60  # 每个管理员发送短信的最小间隔（秒）

# 关键词监听触发词
LISTEN_TRIGGERS = [
    "我要听",
    "我想听",
    "想听",
    "听歌",
    "点歌",
    "来一首",
    "来首",
    "放一首",
    "放首",
    "播放",
]
LISTEN_PATTERN = "(" + "|".join(LISTEN_TRIGGERS) + ")"


_SENSITIVE_FIELD = re.compile(
    r"[\x00-\x1f]|://|[?&=]|cookie|music_[ua]|token|authorization|csrf|captcha|password|"
    r"unikey|qrimg|验证码|手机号|1[3-9][0-9]{9}",
    re.I,
)


def _display(value: str, limit: int = 80) -> str:
    """私聊诊断也不转发来自上游的链接、长令牌、控制符或疑似凭据。"""
    if not value:
        return "无"
    if _SENSITIVE_FIELD.search(value) or re.search(r"[A-Za-z0-9_-]{32,}", value):
        return "[已隐藏]"
    return value[:limit]


@register(
    "astrbot_plugin_ncm_player",
    "TZYCENG",
    "Astrbot Seio娘的音乐库：网易云搜歌、选歌与分享，支持语音、文件、原生音乐卡、热评和歌词，可选内置或自部署 API。",
    "1.6.0",
)
class NcmPlayerPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.cfg = config
        self.limits = Limits(config)
        self.runtime = MusicRuntime(self.limits)
        self.data_dir = StarTools.get_data_dir("astrbot_plugin_ncm_player")
        external_base = self._external_base()
        meting_api = public_endpoint(self.cfg.get("meting_api", ""), query=True)
        self.embedded = EmbeddedNcmServer(
            self.data_dir,
            port=setting(self.cfg, "ncm_api_embedded_port", 13000, 1, 65535),
            on_exit=self._embedded_exited,
            proxy=self.cfg.get("http_proxy", ""),
            mirror=self.cfg.get("ncm_api_embedded_mirror", ""),
            acceleration_enabled=self.cfg.get("ncm_api_github_acceleration", True),
            accelerators=self.cfg.get("ncm_api_github_accelerators"),
            log_output=self.cfg.get("ncm_api_log_output", False),
        )
        self.cache_dir = self.data_dir / "cache"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.cache = FileCache(
            self.cache_dir,
            self.limits.cache_max_mb * 1024 * 1024,
            self.limits.cache_ttl,
        )
        self._cache_dirty = asyncio.Event()
        self._cache_task: asyncio.Task | None = None
        self._diagnosis_task: asyncio.Task | None = None
        self._maintenance_task: asyncio.Task | None = None
        self._shutdown_task: asyncio.Task | None = None
        self.cookie_file = self.data_dir / "ncm_cookie.txt"
        self.login_store = LoginStore(
            self.cookie_file, self.cfg.get("ncm_cookie_key_file", "")
        )
        self.api = NetEaseAPI(
            proxy=self.cfg.get("http_proxy", ""),
            ncm_api_base=external_base,
            meting_api=meting_api,
            cookie=self.login_store.load(),
            web_cookie=web_login(self.cfg),
            web_cookie_enabled=self.cfg.get("ncm_web_cookie_enabled", False),
            web_enabled=self.cfg.get("ncm_web_enabled", True),
            meting_enabled=self.cfg.get("meting_enabled", True),
            outer_enabled=self.cfg.get("ncm_outer_enabled", True),
            image_max_mb=self.limits.image_max_mb,
        )
        self.renderer = CardRenderer(self.cache_dir, cache=self.cache)
        self.pool = RenderPool(self.limits.render_workers, self.cache)
        self.sender = SongSender(self.cfg)
        # 同一用户的新搜索撤销旧请求和选单；选单不占用宿主的群级 waiter。
        self.pending: dict[_SelectionKey, tuple[float, list[Song]]] = {}
        self._selection_requests: dict[_SelectionKey, object] = {}
        self._selection_tasks: dict[_SelectionKey, asyncio.Task] = {}
        self._menu_locks: WeakValueDictionary[_SelectionKey, asyncio.Lock] = (
            WeakValueDictionary()
        )
        self._selections_closed = False
        self._invalid_notice_ts = 0.0
        self._login_lock = asyncio.Lock()
        self._login_generation = 0
        self._login_closed = False
        self._login_deadline = float("inf")
        self._login_base = ""
        self._login_task: asyncio.Task[str] | None = None
        self._captcha_sent_at: dict[str, float] = {}
        self._service_lock = asyncio.Lock()
        self._maintenance_lock = asyncio.Lock()
        self._last_playback = "尚未点歌"
        self._audio_bytes: dict[Path, int] = {}
        self._audio_timers: dict[Path, asyncio.TimerHandle] = {}

    def _external_base(self) -> str:
        return (
            public_endpoint(self.cfg.get("ncm_api_base", ""))
            if self.cfg.get("ncm_api_external_enabled", True)
            else ""
        )

    def _update_sources(self, embedded_url: str = ""):
        self.api.set_api_sources(
            [
                ("内置 API", embedded_url),
                ("外部 API", self._external_base()),
            ]
        )

    def _embedded_exited(self, code: int):
        # watcher 在事件循环中同步撤销失效地址；不误用后来占据同一端口的进程。
        self._update_sources()
        if self._login_task and self._login_base == self.embedded.base_url:
            self._login_deadline = 0
            self._login_task.cancel()

    async def _cache_loop(self):
        # 启动时清理上次残留；合并同批写入的唤醒，空闲时也按 TTL 回收。
        while not self.runtime.closed:
            self._cache_dirty.clear()
            try:
                stats = await asyncio.to_thread(self.cache.sweep)
                if stats.failed:
                    logger.warning(f"[ncm_player] cache_sweep_failed={stats.failed}")
            except Exception as exc:
                logger.warning(f"[ncm_player] cache_sweep error={error_code(exc)}")
            self.runtime.limiter.prune(time.monotonic())
            if self.runtime.closed:
                return
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(
                    self._cache_dirty.wait(), min(60, self.limits.cache_ttl)
                )

    async def initialize(self):
        """插件加载后钩子。

        内置服务启动与登录状态校验全部放入后台任务，绝不阻塞 AstrBot 启动流程
        （同步等待二进制下载/健康检查曾导致插件重载卡住、AstrBot 无法重启）。
        """
        if not self.runtime.closed and self._cache_task is None:
            self._cache_task = asyncio.create_task(self._cache_loop())
            self._bg_task = asyncio.create_task(self._init_background())

    async def _init_background(self):
        """后台初始化：按需启动内置服务并校验登录状态"""
        try:
            await asyncio.wait_for(
                self._start_and_probe(), self.limits.maintenance_timeout
            )
        except Exception as exc:
            logger.error(f"[ncm_player] 后台初始化未完成 code={error_code(exc)}")

    async def _start_and_probe(self):
        async with self._service_lock:
            if self.cfg.get("ncm_api_embedded", False):
                try:
                    base = await self.embedded.start()
                    if self.embedded.state != "异常退出":
                        self._update_sources(base)
                except Exception as exc:
                    logger.error(
                        f"[ncm_player] 内置 API 启动失败 code={error_code(exc)}"
                    )
        await self._probe_accounts()

    async def _probe_accounts(self):
        checks = [self.api.probe_login(force=True)]
        if self.api.web_enabled and self.api.web_cookie_enabled:
            checks.append(self.api.probe_login(force=True, credential="web"))
        await asyncio.gather(*checks)

    async def _cancel_background(self):
        task = getattr(self, "_bg_task", None)
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def terminate(self):
        if self._shutdown_task is None:
            self._login_closed = self.runtime.closed = True
            timers = tuple(self._selection_tasks.values())
            self._close_selections()
            self._cache_dirty.set()
            self._shutdown_task = asyncio.create_task(self._shutdown(timers))
        await asyncio.shield(self._shutdown_task)

    async def _shutdown(self, timers):
        # 先撤销入口和在途任务，再关 HTTP、渲染池及进程，避免卡在下载持有的服务锁。
        for task in (self._maintenance_task, self._diagnosis_task):
            if task:
                task.cancel()
        try:
            await asyncio.gather(
                self.runtime.close(),
                self._cancel_login(),
                self._cancel_background(),
                *timers,
                *(
                    t
                    for t in (
                        self._maintenance_task,
                        self._diagnosis_task,
                        self._cache_task,
                    )
                    if t
                ),
                return_exceptions=True,
            )
            async with self._service_lock:
                await self.embedded.stop()
        finally:
            for path, timer in self._audio_timers.items():
                timer.cancel()
                self.cache.release(path)
            self._audio_timers.clear()
            self._audio_bytes.clear()
            await asyncio.gather(self.pool.close(), self.api.close())

    # ---------- 内部流程 ----------

    @staticmethod
    def _pend_key(event: AstrMessageEvent) -> _SelectionKey | None:
        """拿不到发起人时不创建全群共享的匿名选单。"""
        try:
            sender = event.get_sender_id()
        except Exception:
            return None
        if sender is None or not str(sender).strip():
            return None
        return event.unified_msg_origin, str(sender)

    def _get_pending(self, event: AstrMessageEvent) -> list[Song] | None:
        key = self._pend_key(event)
        item = self.pending.get(key) if key else None
        if item and asyncio.get_running_loop().time() < item[0]:
            return item[1]
        return None

    def _clear_pending(self, key: _SelectionKey):
        self.pending.pop(key, None)
        task = self._selection_tasks.pop(key, None)
        if task:
            task.cancel()

    def _reset_selections(self):
        self._selection_requests.clear()
        self.pending.clear()
        for task in self._selection_tasks.values():
            task.cancel()
        self._selection_tasks.clear()

    def _close_selections(self) -> None:
        self._selections_closed = True
        self._reset_selections()

    async def _expire_selection(
        self, key: _SelectionKey, deadline: float, notify: AstrMessageEvent | None
    ):
        task = asyncio.current_task()
        try:
            await asyncio.sleep(max(0, deadline - asyncio.get_running_loop().time()))
            if self._selection_tasks.get(key) is not task:
                return
            self.pending.pop(key, None)
            if notify is not None:
                await asyncio.wait_for(
                    notify.send(notify.plain_result("点歌等待超时，已取消")),
                    timeout=self.sender.send_timeout,
                )
        except Exception as exc:
            logger.warning(f"[ncm_player] 选歌超时提示失败: {error_code(exc)}")
        finally:
            if self._selection_tasks.get(key) is task:
                self._selection_tasks.pop(key)

    async def _notice(self, event: AstrMessageEvent, message: str):
        # 截止时间已到或被限流时，只额外尝试一次短提示，不再走播放/重试链路。
        try:
            await asyncio.wait_for(
                event.send(event.plain_result(message)),
                min(3, self.sender.send_timeout),
            )
        except Exception as exc:
            logger.warning(f"[ncm_player] notice error={error_code(exc)}")

    async def _request(
        self,
        event: AstrMessageEvent,
        keyword: str = "",
        *,
        direct: bool = False,
        selected: Song | None = None,
        command: bool = False,
        hint: bool = False,
    ) -> tuple[list[Song], str]:
        """所有点歌入口只准入一次；有歌曲时第二项为播放结果，否则为安全提示。"""
        key = self._pend_key(event)
        if self._selections_closed:
            return [], ""
        if not key:
            return [], "无法识别点歌用户，请稍后重试"
        platform, _, session = key[0].partition(":")
        try:
            group = str(event.get_group_id() or "")
        except Exception:
            group = ""
        if not group and session.startswith("GroupMessage:"):
            group = session.partition(":")[2]
        kind = "select" if selected else "direct" if direct else "search"

        async def work():
            if selected:
                return [selected], await self._play(event, selected)
            songs, error = await self._search_for_event(
                event, keyword, direct=direct, command=command
            )
            if not songs:
                return [], error
            if direct:
                return songs, await self._play(event, songs[0])
            if hint:
                await self._notice(
                    event, f"回复序号（1-{len(songs)}）播放，5 分钟内有效喵"
                )
            return songs, ""

        def admitted():
            # 通过准入检查后、第一次让出事件循环前消费选单，忙时仍可重试。
            if selected:
                self._clear_pending(key)
            return work()

        try:
            return await self.runtime.run(kind, platform, key[1], group, admitted)
        except Rejected as exc:
            return [], str(exc)
        except Exception as exc:
            logger.error(f"[ncm_player] task error={error_code(exc)}")
            return [], "点歌处理失败，请稍后重试"

    async def _fetch_image(self, url: str) -> bytes | None:
        if not url:
            return None
        async with self.runtime.downloads:
            return await self.api.fetch_bytes(url)

    async def _search_for_event(
        self,
        event: AstrMessageEvent,
        keyword: str,
        *,
        direct: bool = False,
        command: bool = False,
    ) -> tuple[list[Song], str]:
        """返回歌曲和可展示的错误；被新请求取代或清理时静默退出。"""
        key = self._pend_key(event)
        if self._selections_closed:
            return [], ""
        if not key:
            return [], "无法识别点歌用户，请稍后重试"
        self._clear_pending(key)
        ticket = object()
        self._selection_requests[key] = ticket

        def current() -> bool:
            return self._selection_requests.get(key) is ticket

        try:
            job = current_trace()
            job.step("search")
            limit = 1 if direct else setting(self.cfg, "search_limit", 5, 1, 10)
            try:
                songs = (await self.api.search(keyword, limit=limit))[:limit]
            except Exception as exc:
                if not current():
                    return [], ""
                job.status, job.code = "failed", error_code(exc)
                logger.error(f"[ncm_player] 搜索失败 code={job.code}")
                return [], "搜索服务异常，请稍后重试"
            if not current():
                return [], ""
            if not songs:
                job.status = "empty"
                return [], f"没有找到「{keyword}」相关的歌曲"
            if direct:
                return songs, ""

            job.step("images")
            urls = list(dict.fromkeys(s.pic_url for s in songs if s.pic_url))
            images = await asyncio.gather(*(self._fetch_image(url) for url in urls))
            if not current():
                return [], ""
            by_url = dict(zip(urls, images))
            covers = [by_url.get(s.pic_url) for s in songs]
            # 网络查询可并发；只按用户串行投递，避免旧选单在新选单之后抵达。
            lock = self._menu_locks.setdefault(key, asyncio.Lock())
            async with lock:
                if not current():
                    return [], ""
                try:
                    job.step("render")
                    async with self.pool.render(
                        self.renderer.render_selection, songs, covers, keyword
                    ) as img_path:
                        if not current():
                            return [], ""
                        job.step("menu")
                        image = event.chain_result([Image.fromFileSystem(img_path)])
                        await asyncio.wait_for(
                            event.send(image), self.sender.send_timeout
                        )
                except Exception as exc:
                    if not current():
                        return [], ""
                    job.code = error_code(exc)
                    job.step("text_menu")
                    logger.warning(f"[ncm_player] 选歌图失败，改用文本 code={job.code}")
                    text = "\n".join(
                        f"{i + 1}. {s.name} - {s.artists}" for i, s in enumerate(songs)
                    )
                    message = event.plain_result(f"🎵 搜索结果：\n{text}\n回复序号点歌")
                    try:
                        await asyncio.wait_for(
                            event.send(message), self.sender.send_timeout
                        )
                    except Exception as exc:
                        if not current():
                            return [], ""
                        job.status, job.code = "failed", error_code(exc)
                        logger.warning(f"[ncm_player] 选单投递失败 code={job.code}")
                        return [], "选歌列表发送失败，请稍后重试"
            if not current():
                return [], ""
            ttl = COMMAND_EXPIRE if command else PENDING_EXPIRE
            deadline = asyncio.get_running_loop().time() + ttl
            while len(self.pending) >= self.limits.pending_limit:
                self._clear_pending(next(iter(self.pending)))
            self.pending[key] = (deadline, songs)
            self._cache_dirty.set()
            job.status = "menu"
            self._selection_tasks[key] = asyncio.create_task(
                self._expire_selection(key, deadline, event if command else None)
            )
            return songs, ""
        finally:
            if current():
                self._selection_requests.pop(key)
            else:
                current_trace().status = "superseded"

    async def _search_and_render(
        self,
        event: AstrMessageEvent,
        keyword: str,
        *,
        command: bool = False,
        hint: bool = False,
    ) -> list[Song] | None:
        songs, error = await self._request(event, keyword, command=command, hint=hint)
        if error:
            await self._notice(event, error)
        return songs or None

    @property
    def _active_downloads(self):
        return self._audio_bytes.keys()

    async def _download(self, song: Song, play: PlayInfo) -> str | None:
        """按配置下载音频，超限/超时/失败返回 None"""
        max_mb = setting(self.cfg, "download_max_mb", 40, 1, 1024)
        job = current_trace()
        if play.size and play.size > max_mb * 1024 * 1024:
            job.code = "size"
            return None
        async with self.runtime.downloads:
            # 按最坏情况先预留空间，完成后换为实收字节。不能靠删在途文件腾位置。
            free = self.cache.max_bytes - sum(self._audio_bytes.values())
            if free <= 0 or play.size > free:
                job.code = "cache_full"
                return None
            budget = min(max_mb * 1024 * 1024, free)
            dest = self.cache_dir / f"{song.id}_{uuid.uuid4().hex}.{play.ext}"
            try:
                self.cache.pin(dest)
            except (OSError, ValueError) as exc:
                job.code = error_code(exc)
                logger.warning(f"[ncm_player] 缓存不可用 code={job.code}")
                return None
            self._audio_bytes[dest] = budget
            completed = False
            try:
                await self.api.download(
                    play.url,
                    str(dest),
                    max_mb=budget / (1024 * 1024),
                    timeout=setting(self.cfg, "download_timeout", 20, 1, 1800),
                )
                self._audio_bytes[dest] = dest.stat().st_size
                completed = True
                return str(dest)
            except Exception as exc:
                job.code = error_code(exc)
                logger.warning(f"[ncm_player] 下载失败 code={job.code}")
                return None
            finally:
                if not completed:
                    self._expire_audio(dest)

    def _expire_audio(self, path: Path):
        timer = self._audio_timers.pop(path, None)
        if timer:
            timer.cancel()
        self._audio_bytes.pop(path, None)
        if not self.cache.discard(path):
            logger.warning("[ncm_player] 音频缓存删除失败，可稍后使用清理缓存命令")

    async def _send_comment_card(self, event: AstrMessageEvent, song: Song):
        """嗅探一条热评，渲染成卡片发送"""
        try:
            comment = await self.api.fetch_comment(song.id)
            if not comment:
                return
            avatar = await self._fetch_image(comment.avatar_url)
            async with self.pool.render(
                self.renderer.render_comment, comment, song, avatar
            ) as path:
                await event.send(event.chain_result([Image.fromFileSystem(path)]))
        except Exception as e:
            logger.warning(f"[ncm_player] 热评卡片发送失败 code={error_code(e)}")

    async def _send_lyrics_forward(self, event: AstrMessageEvent, song: Song):
        """嗅探整首歌词，以合并转发（聊天记录）形式发送"""
        try:
            lines = await self.api.fetch_lyric(song.id)
            if not lines:
                return
            try:
                uin = str(event.get_self_id())
            except Exception:
                uin = "0"
            title = f"《{song.name}》- {song.artists} 歌词"
            nodes = [
                Node(
                    uin=uin,
                    name="Astrbot Seio娘的音乐库",
                    content=[Plain(f"🎵 {title}\n共 {len(lines)} 行")],
                )
            ]
            for i in range(0, len(lines), LYRICS_PER_NODE):
                chunk = lines[i : i + LYRICS_PER_NODE]
                nodes.append(
                    Node(
                        uin=uin,
                        name="Astrbot Seio娘的音乐库",
                        content=[Plain("\n".join(chunk))],
                    )
                )
            await event.send(event.chain_result([Nodes(nodes)]))
        except Exception as e:
            logger.warning(f"[ncm_player] 歌词合并转发发送失败 code={error_code(e)}")

    async def _notify_login_invalid(self, event: AstrMessageEvent):
        """登录失效/未登录时给点歌用户一个明确提示（10 分钟内最多一次，避免刷屏）"""
        if not self.api.ncm_api_base:
            return
        if (
            self.api.account.login_valid is not False
            or self.api.web_account.login_valid is True
        ):
            return
        now = time.monotonic()
        if (
            self._invalid_notice_ts
            and now - self._invalid_notice_ts < INVALID_NOTICE_INTERVAL
        ):
            return
        self._invalid_notice_ts = now
        try:
            await event.send(
                event.plain_result(
                    "⚠️ 网易云 API 账号未登录或登录已失效，将按配置尝试备用音源。"
                    "管理员可在私聊使用 /网易云登录 或 /网易云诊断，也可在配置页设置网页 Cookie。"
                )
            )
        except Exception as e:
            logger.warning(f"[ncm_player] 登录失效提示发送失败 code={error_code(e)}")

    async def _play(self, event: AstrMessageEvent, song: Song) -> str:
        """只为需要音频的发送计划取流；未获得音频仍可按歌曲 ID 分享。"""
        job = current_trace()
        job.step("source")
        plan = self.sender.plan()
        trace = PlaybackTrace()
        play = None
        audio_path = None
        if plan.needs_audio:
            quality = normalize_quality(self.cfg.get("quality", "exhigh"))
            try:
                async for candidate in self.api.iter_play_info(song.id, quality, trace):
                    job.attempts += 1
                    job.source = (
                        candidate.source
                        if candidate.source in ("ncm", "web", "meting", "outer")
                        else "other"
                    )
                    if plan.load_mode == "url":
                        job.step("probe")
                        async with self.runtime.downloads:
                            available = await self.api.check_audio_url(candidate.url)
                    else:
                        job.step("download")
                        audio_path = await self._download(song, candidate)
                        available = audio_path is not None
                    if available:
                        play = candidate
                        break
                    if job.code == "-":
                        job.code = "media"
                    trace.record(candidate.source_label, "下载或音频探测失败")
                    job.step("source")
            except Exception as exc:
                job.code = error_code(exc)
                trace.record("音源", f"获取失败({job.code})")
            if job.code == "-" and trace.last_code:
                job.code = trace.last_code
            if play is None:
                if job.code == "-":
                    job.code = "no_source"
                if not trace.summary:
                    trace.record("音源", "没有可用音源")

        async def optional(label: str, action):
            try:
                await asyncio.wait_for(action, timeout=self.sender.send_timeout)
            except Exception as exc:
                logger.warning(f"[ncm_player] {label}失败: {error_code(exc)}")

        title = f"《{song.name}》- {song.artists}"
        method = None
        try:
            if play is not None:
                play.fallback_reason = trace.summary
                job.step("notice")
                await optional("登录提示", self._notify_login_invalid(event))

            job.step("send")
            method = await self.sender.send(event, song, play, audio_path, plan=plan)
            # 只有成功投递音频后才展示音质，不能把分享卡或链接当成播放成功。
            audio_sent = play is not None and method not in ("卡片", "链接")
            job.status = (
                "audio" if audio_sent else "card" if method == "卡片" else "link"
            )
            job.delivery = job.status
            if audio_sent and self.cfg.get("send_play_card", True):
                job.step("cover")
                try:
                    vip_mark = ""
                    if play.is_vip_song or trace.trial:
                        vip_mark = (
                            "ok"
                            if play.source in ("ncm", "web") and play.authenticated
                            else "mirror"
                        )
                    cover = await self._fetch_image(song.pic_url)
                    async with self.pool.render(
                        self.renderer.render_playing,
                        song,
                        cover,
                        play.quality_str,
                        vip_mark,
                    ) as card:
                        image = event.chain_result([Image.fromFileSystem(card)])
                        await optional("播放卡片发送", event.send(image))
                except Exception as exc:
                    logger.warning(f"[ncm_player] 播放卡片生成失败: {error_code(exc)}")
        except asyncio.TimeoutError:
            job.status, job.code = "unconfirmed", "timeout"
            result = f"{title}，投递超时，最终结果未确认"
        except Exception as exc:
            job.status, job.code = "failed", error_code(exc)
            result = f"{title}，投递失败（{job.code}）"
        else:
            if audio_sent:
                result = (
                    f"{title}，音质 {play.quality_str}，以「{method}」方式发送"
                    f"，来源 {play.source_label}"
                )
            else:
                result = title
                if plan.needs_audio:
                    result += (
                        "，未能获取完整音频" if play is None else "，音频投递未确认"
                    )
                result += (
                    "，已发送音乐分享卡片" if method == "卡片" else "，已降级为歌曲链接"
                )
        finally:
            # 发送失败或取消仍安排清理，给协议端保留读取本地文件的时间。
            if audio_path and Path(audio_path) in self._active_downloads:
                path = Path(audio_path)
                self._audio_timers[path] = asyncio.get_running_loop().call_later(
                    AUDIO_TTL, self._expire_audio, path
                )

        if trace.summary:
            result += f"（回退：{trace.summary}）"
        self._last_playback = _display(f"歌曲 {song.id}：{result}", 400)
        if method is None:
            logger.error(f"[ncm_player] delivery status={job.status} code={job.code}")
        elif method != "链接":
            if self.cfg.get("send_comment_card", True):
                job.step("comment")
                await optional("热评卡片", self._send_comment_card(event, song))
            if self.cfg.get("send_lyrics_forward", True):
                job.step("lyrics")
                await optional("歌词合并转发", self._send_lyrics_forward(event, song))
        self._cache_dirty.set()
        return result

    # ---------- LLM 工具 ----------

    @filter.llm_tool(name="search_songs")
    async def search_songs(self, event: AstrMessageEvent, keyword: str):
        """【Astrbot Seio娘的音乐库·搜索选歌】点歌场景第一步：搜索歌曲并以图片形式把候选列表（含封面、歌名、歌手）发给用户挑选。
        触发场景：用户说"我想听xx"、"我要听xx"、"点歌"、"来一首xx"、"播放xx"等，但没有明确指定唯一一首歌（只说歌手/风格/模糊描述，或明确说"让我选"）时，必须调用本工具。
        若用户已给出明确具体的歌名，应直接调用 play_song，不必先搜索。

        Args:
            keyword(string): 搜索关键词，建议带上歌手提高准确度，如"晴天 周杰伦"
        """
        songs, error = await self._request(event, keyword)
        if error:
            await self._notice(event, error)
            return error
        if not songs:
            return "本次搜索已取消，请以最新选歌列表为准"
        names = "、".join(f"{i + 1}.{s.name}" for i, s in enumerate(songs))
        return (
            f"已向用户发送选歌列表：{names}。"
            "请引导用户回复序号（1-%d），用户回复后调用 play_song(index=序号) 播放。"
            % len(songs)
        )

    @filter.llm_tool(name="play_song")
    async def play_song(
        self, event: AstrMessageEvent, song_name: str = "", index: int = 0
    ):
        """【Astrbot Seio娘的音乐库·播放】播放歌曲，自动完成搜索、下载，并以语音/文件/音乐卡片发送，附带封面卡片、热评和歌词。
        触发场景一：用户明确说想听某首歌（如"我要听晴天"、"放一首起风了"），将歌名传入 song_name 直接播放，必须调用本工具而不是仅文字回复。
        触发场景二：此前调用过 search_songs 且用户回复了序号（如"1"、"第2个"），传入 index（从 1 开始）播放对应歌曲。

        Args:
            song_name(string): 歌曲名称，可带歌手提高准确度，如"晴天 周杰伦"。index 大于 0 时可为空
            index(number): 选歌列表中的序号，从 1 开始；用户未回复序号时填 0
        """
        try:
            index = int(index or 0)
        except (TypeError, ValueError, OverflowError):
            return "选歌序号无效，请重新输入"
        if index != 0:
            songs = self._get_pending(event)
            key = self._pend_key(event)
            if key and songs and 1 <= index <= len(songs):
                _, result = await self._request(event, selected=songs[index - 1])
                return result or "本次点歌已取消"
            return "选歌列表已过期或序号无效，请重新搜索"
        if not song_name:
            return "请提供歌名或有效的选歌序号"
        _, result = await self._request(event, song_name, direct=True)
        return result or "本次点歌已取消"

    # ---------- 关键词监听（不依赖 LLM） ----------

    @filter.regex(LISTEN_PATTERN)
    async def listen_keyword(self, event: AstrMessageEvent):
        """监听「我想听/点歌/来一首」等口语化点歌请求，直接搜歌发选歌图"""
        if not self.cfg.get("enable_keyword_listen", True):
            return
        raw = (event.message_str or "").strip()
        text = re.sub(r"\[At[^\]]*\]", "", raw).strip()
        if not text or text.startswith("/"):
            return
        # 宿主可能已去掉唤醒前缀。命令与正则同时命中时不能由正则抢先停止事件。
        if re.match(r"^直接点歌(?:\s|$)", text):
            return
        if getattr(event, "is_at_or_wake_command", False) and re.match(
            r"^点歌(?:\s|$)", text
        ):
            return
        m = re.search(LISTEN_PATTERN, text)
        if not m or m.start() > 6:
            return
        rest = text[m.end() :]
        book = re.search(r"《(.+?)》", rest)
        keyword = (book.group(1) if book else rest).strip(" ，。~～！!？?、:：")
        if not keyword or len(keyword) > 30:
            return
        if not book and (
            rest[:1] == m.group(1)[-1:]
            or keyword.startswith(("什么", "啥", "哪", "怎", "你的意见", "你的看法"))
            or (m.group(1) == "播放" and keyword.startswith("列表"))
        ):
            return
        event.stop_event()
        await self._search_and_render(event, keyword, hint=True)

    @filter.regex(_SELECTION_REPLY)
    async def pick_by_number(self, event: AstrMessageEvent):
        """只消费本人选单的有效回复，无关消息继续交给其他处理器。"""
        key = self._pend_key(event)
        songs = self._get_pending(event)
        if not key or not songs:
            return
        text = (event.message_str or "").strip()
        if not re.fullmatch(_SELECTION_REPLY, text):
            return
        cancelled = text in _SELECTION_CANCEL
        index = 0 if cancelled else int(text)
        if not cancelled and not 1 <= index <= len(songs):
            return
        event.stop_event()
        if cancelled:
            self._clear_pending(key)
            await self._notice(event, "已取消点歌")
            return
        played, result = await self._request(event, selected=songs[index - 1])
        if not played and result:
            await self._notice(event, result)

    # ---------- 指令 ----------

    @staticmethod
    def _command_keyword(event: AstrMessageEvent, command: str, keyword: str) -> str:
        """兼容只向普通 str 参数传首词的宿主版本，不依赖新版 GreedyStr。"""
        raw = (event.message_str or "").strip().removeprefix("/").strip()
        parts = raw.split(maxsplit=1)
        if len(parts) == 2 and parts[0] == command:
            return parts[1].strip()
        return keyword.strip()

    @filter.command("点歌")
    async def cmd_diange(self, event: AstrMessageEvent, keyword: str = ""):
        """搜索歌曲并发送选歌图，回复序号播放。用法：/点歌 歌名"""
        keyword = self._command_keyword(event, "点歌", keyword)
        if not keyword:
            yield event.plain_result("用法：/点歌 歌名")
            return
        await self._search_and_render(event, keyword, command=True)

    @filter.command("直接点歌")
    async def cmd_play_first(self, event: AstrMessageEvent, keyword: str = ""):
        """不经过选歌，直接播放搜索到的第一首。用法：/直接点歌 歌名"""
        keyword = self._command_keyword(event, "直接点歌", keyword)
        if not keyword:
            yield event.plain_result("用法：/直接点歌 歌名")
            return
        songs, result = await self._request(event, keyword, direct=True)
        if not songs and result:
            yield event.plain_result(result)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("网易云清理缓存")
    async def cmd_clear_cache(self, event: AstrMessageEvent):
        """仅清理本插件 cache 目录的临时文件和选歌候选。"""
        self._reset_selections()
        stats = await asyncio.to_thread(self.cache.sweep, force=True)
        text = f"已清理 {stats.removed} 个缓存文件及内存选歌候选；在用文件、Cookie 和服务二进制未删除。"
        if stats.failed:
            text += f" 删除失败：{stats.failed} 项，请检查权限。"
        yield event.plain_result(text)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("网易云删除API")
    async def cmd_delete_api(self, event: AstrMessageEvent):
        """持久化关闭内置服务，回收进程后删除插件托管的程序和运行缓存。"""
        yield event.plain_result("正在关闭并删除内置 API…")
        yield event.plain_result(await self._manage_api(reinstall=False))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("网易云重装API")
    async def cmd_reinstall_api(self, event: AstrMessageEvent):
        """重新下载固定版本并重置隔离运行目录，同时持久化开启内置服务。"""
        yield event.plain_result("正在重新部署内置 API，首次下载可能需要几分钟…")
        yield event.plain_result(await self._manage_api(reinstall=True))

    def _persist_embedded(self, enabled: bool):
        # 必须持有原始 AstrBotConfig 对象；普通 dict 无法持久化插件配置。
        save = getattr(self.cfg, "save_config", None)
        if not callable(save):
            raise RuntimeError("当前配置对象不支持持久化，请从 AstrBot 插件配置页操作")
        existed = "ncm_api_embedded" in self.cfg
        previous = self.cfg.get("ncm_api_embedded")
        self.cfg["ncm_api_embedded"] = enabled
        try:
            save()
        except Exception:
            if existed:
                self.cfg["ncm_api_embedded"] = previous
            else:
                self.cfg.pop("ncm_api_embedded", None)
            raise

    async def _manage_api(self, reinstall: bool) -> str:
        if self._maintenance_lock.locked():
            return "已有内置 API 管理操作进行中，请等待结束"
        async with self._maintenance_lock:
            if self._login_closed:
                return "插件已关闭，操作已取消"
            task = self._maintenance_task = asyncio.create_task(
                self._maintain(reinstall)
            )
            try:
                return await asyncio.wait_for(task, self.limits.maintenance_timeout)
            except asyncio.TimeoutError:
                logger.warning("[ncm_player] maintenance code=deadline")
                return "内置 API 管理操作超时，请使用 /网易云诊断 确认服务及账号状态"
            except asyncio.CancelledError:
                if self._login_closed:
                    return "插件已关闭，操作已取消"
                raise
            finally:
                self._maintenance_task = None

    async def _maintain(self, reinstall: bool) -> str:
        if self._login_closed:
            return "插件已关闭，操作已取消"
        try:
            self._persist_embedded(reinstall)
        except Exception as exc:
            logger.error(f"[ncm_player] 内置服务开关保存失败: {error_code(exc)}")
            return "无法保存内置服务开关，操作已取消，请检查配置文件权限"
        await self._cancel_login()
        await self._cancel_background()
        async with self._service_lock:
            if self._login_closed:
                return "插件已关闭，操作已取消"
            self._update_sources()
            try:
                if reinstall:
                    base = await self.embedded.reinstall()
                    if self.embedded.state == "异常退出":
                        return "内置 API 启动后意外退出，请查看 /网易云诊断"
                    self._update_sources(base)
                else:
                    await self.embedded.remove()
            except Exception as exc:
                logger.error(f"[ncm_player] 内置 API 管理失败: {error_code(exc)}")
                return (
                    "内置 API 操作失败；其他已启用音源仍可使用。"
                    "使用 /网易云诊断 查看状态并检查数据目录权限、端口或下载源。"
                )
        if self._login_closed:
            return "插件已关闭"
        await self._probe_accounts()
        if reinstall:
            if self.embedded.state == "异常退出":
                return "内置 API 启动后意外退出，请查看 /网易云诊断"
            return f"内置 API {self.embedded.version} 已重新下载、校验并启动；开关已开启，账号已重新复核。"
        return "内置 API 程序及运行缓存已删除，开关已保存为关闭；下次在配置页开启并重载插件时会重新下载。"

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("网易云诊断")
    async def cmd_diagnose(self, event: AstrMessageEvent):
        """只在管理员私聊展示账号身份与来源，不回显 Cookie、二维码令牌或手机号。"""
        if not event.is_private_chat() or not event.is_admin():
            yield event.plain_result("仅支持管理员私聊诊断，请勿在群聊公开账号信息")
            return
        yield event.plain_result("正在复核账号和 API 状态…")
        if self._login_closed or self._diagnosis_task:
            yield event.plain_result("已有诊断在进行或插件已关闭")
            return
        task = self._diagnosis_task = asyncio.create_task(self._check_services())
        try:
            services = await asyncio.wait_for(task, self.limits.task_timeout)
        except asyncio.TimeoutError:
            services = ["本次复核超时，以下账号为上次快照"]
        except Exception as exc:
            services = [f"复核失败({error_code(exc)})，以下账号为上次快照"]
        finally:
            self._diagnosis_task = None
        lines = [
            "Astrbot Seio娘的音乐库 · 网易云诊断",
            f"内置 API：{'开启' if self.cfg.get('ncm_api_embedded') else '关闭'} / {self.embedded.state}",
            f"内置目标版本：{RELEASE_TAG}",
        ]
        if self.embedded.last_exit_code is not None:
            lines.append(f"内置 API 退出码：{self.embedded.last_exit_code}")
        if self.embedded.last_error:
            lines.append(f"最近服务错误：{self.embedded.last_error}")
        lines.extend(services)
        for label, account in (
            ("API 登录账号", self.api.account),
            ("网页 Cookie 账号", self.api.web_account),
        ):
            if label.startswith("网页") and not (
                self.api.web_enabled and self.api.web_cookie_enabled
            ):
                lines.append(f"{label}：已关闭")
                continue
            status = (
                "已登录"
                if account.login_valid
                else ("未通过" if account.login_valid is False else "未知")
            )
            if account.reason == "stale":
                status = f"本次复核不可用；上次状态：{status}"
            lines.append(f"{label}：{status} · {account.membership}")
        lines.append(
            f"音源开关：官方网页={'开' if self.api.web_enabled else '关'}，镜像={'开' if self.api.meting_enabled else '关'}，官方外链={'开' if self.api.outer_enabled else '关'}"
        )
        lines.extend(
            [
                f"运行预算：任务 {len(self.runtime.jobs)}/{self.limits.max_tasks}，总时限 {self.limits.task_timeout}s，下载并发 {self.limits.download_concurrency}，绘图线程 {self.limits.render_workers}",
                f"选单 {len(self.pending)}/{self.limits.pending_limit}，音频保护 {len(self._active_downloads)} 个 / 预留 {sum(self._audio_bytes.values()) / 1048576:.1f} MiB，缓存目标 {self.limits.cache_max_mb} MiB / {self.limits.cache_ttl}s",
                f"限流：{self.limits.rate_window}s 内每人 {self.limits.user_rate_limit}、每群 {self.limits.group_rate_limit}（0 不限）",
                "累计任务："
                + (
                    "，".join(f"{k}={v}" for k, v in self.runtime.counts.items())
                    or "无"
                ),
                f"最近点歌：{self._last_playback}",
            ]
        )
        if self.runtime.history:
            lines.append("最近任务（新到旧）：")
            lines.extend(
                trace.summary() for trace in list(self.runtime.history)[-5:][::-1]
            )
        if (
            self.embedded.state in ("启动失败", "异常退出")
            and self.embedded.recent_logs
        ):
            lines.append(
                "最近 API 输出（脱敏）：\n"
                + "\n".join(list(self.embedded.recent_logs)[-5:])
            )
        yield event.plain_result("\n".join(lines))

    async def _check_services(self) -> list[str]:
        await self._probe_accounts()
        lines = []
        for service, base in tuple(self.api.api_sources):
            try:
                version = await self.api.service_version(base)
                lines.append(f"{_display(service)}：可达 / {version}")
            except Exception as exc:
                lines.append(f"{_display(service)}：检查失败({error_code(exc)})")
        return lines or ["当前没有启用且可用的 API 服务"]

    _LOGIN_TIMEOUT = 180

    def _login_current(self, generation: int) -> bool:
        return (
            not self._login_closed
            and generation == self._login_generation
            and time.monotonic() < self._login_deadline
        )

    def _clear_local_login(self) -> str:
        """调用者持有登录锁；关闭的实例不得清除新实例写入的文件。"""
        if self._login_closed:
            return "插件已关闭，未更改本地登录态"
        try:
            self.cookie_file.unlink(missing_ok=True)
        except OSError:
            return "退出失败：本地 Cookie 文件无法删除，请检查权限"
        self.api.set_cookie("")
        self._invalid_notice_ts = 0.0
        return "已清除扫码/验证码登录的本地 Cookie 和内存登录态。手动网页 Cookie 可在配置页关闭或清空。"

    async def _cancel_login(self, *, clear_cookie: bool = False) -> str:
        """先撤销提交资格，再取消插件自己的任务；不取消宿主的消息处理任务。"""
        result = ""
        async with self._login_lock:
            self._login_generation += 1
            task = self._login_task
            if task and not task.done():
                task.cancel()
            if clear_cookie:
                result = self._clear_local_login()
        # 不持有登录锁等待任务退出，以免与复核提交互相等待。
        if task:
            try:
                await asyncio.gather(task, return_exceptions=True)
            finally:
                if self._login_task is task and task.done():
                    self._login_task = None
        return result

    async def _run_login(self, event: AstrMessageEvent, *, sms: bool) -> str:
        async with self._login_lock:
            if self._login_closed or self._maintenance_lock.locked():
                return "插件正在关闭或维护，请稍后重试"
            if self._login_task is not None:
                return "已有登录进行中，请等待其结束"
            self._login_generation += 1
            generation = self._login_generation
            self._login_deadline = time.monotonic() + self._LOGIN_TIMEOUT
            self._login_base = self.api.ncm_api_base
            flow = self._captcha_flow if sms else self._login_flow
            task = self._login_task = asyncio.create_task(flow(event, generation))
        try:
            # wait 不会先取消子任务；超时、宿主取消都由 finally 先失效代次再回收。
            done, _ = await asyncio.wait({task}, timeout=self._LOGIN_TIMEOUT)
            if generation != self._login_generation or task.cancelled():
                return "登录已取消"
            if not done:
                return "登录等待超时，请重新发起"
            return task.result()
        except Exception:
            return "登录未完成，请稍后重试。"
        finally:
            if generation == self._login_generation:
                await self._cancel_login()

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("网易云退出登录")
    async def cmd_logout(self, event: AstrMessageEvent):
        """仅退出本插件的本地登录，不撤销 App 设备授权。"""
        yield event.plain_result(await self._cancel_login(clear_cookie=True))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("网易云登录")
    async def cmd_login(self, event: AstrMessageEvent):
        """管理员私聊扫码；新 Cookie 独立复核通过后才持久化。"""
        if not event.is_private_chat() or not event.is_admin():
            yield event.plain_result("仅支持管理员私聊扫码登录，请勿在群聊分享二维码")
            return
        if not self.api.ncm_api_base:
            yield event.plain_result(
                "请先开启内置服务或配置 ncm_api_base，再使用本命令"
            )
            return
        yield event.plain_result(await self._run_login(event, sms=False))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("网易云验证码登录")
    async def cmd_captcha_login(self, event: AstrMessageEvent):
        """仅在管理员私聊会话中获取手机号和短信验证码。"""
        if not event.is_private_chat() or not event.is_admin():
            yield event.plain_result(
                "仅支持管理员私聊操作；不要在群聊发送手机号或验证码"
            )
            return
        command_text = (event.message_str or "").strip()
        if command_text not in ("网易云验证码登录", "/网易云验证码登录"):
            yield event.plain_result(
                "命令不能附带手机号或验证码；请仅发送 /网易云验证码登录"
            )
            return
        if not self.api.ncm_api_base:
            yield event.plain_result("请先开启内置服务或配置 ncm_api_base")
            return
        yield event.plain_result(await self._run_login(event, sms=True))

    async def _captcha_flow(self, event: AstrMessageEvent, generation: int) -> str:
        base = self._login_base  # 一次登录固定使用同一服务，后台启动不改变会话。
        sender = event.get_sender_id()
        origin = event.unified_msg_origin
        stage = "phone"
        phone = LoginValue()
        attempts = 0
        result = "验证码等待超时；原登录态未更改"
        await event.send(
            event.plain_result(
                "请在此管理员私聊发送绑定网易云账号的中国大陆手机号（默认国家码 86）。"
                "聊天平台可能留存私聊内容，请仅在可信环境使用；发送「取消」结束。"
            )
        )

        cookie = Cookie()
        reply: asyncio.Task | None = None
        finished = False
        abort = ""

        async def handle_reply(
            controller: SessionController, ev: AstrMessageEvent, text: LoginValue
        ):
            nonlocal stage, phone, attempts, result, cookie
            if stage == "phone":
                if not re.fullmatch(r"1[3-9][0-9]{9}", text.reveal()):
                    await ev.send(
                        ev.plain_result(
                            "手机号格式无效；请发送 11 位中国大陆手机号或「取消」"
                        )
                    )
                    return
                now = time.monotonic()
                async with self._login_lock:
                    if not self._login_current(generation):
                        result = "登录已取消或超时；原登录态未更改"
                        controller.stop()
                        return
                    if (
                        now - self._captcha_sent_at.get(sender, -CAPTCHA_COOLDOWN)
                        < CAPTCHA_COOLDOWN
                    ):
                        result = "短信发送过于频繁；请稍后再试，原登录态未更改"
                        controller.stop()
                        return
                    self._captcha_sent_at = {
                        user: ts
                        for user, ts in self._captcha_sent_at.items()
                        if now - ts < CAPTCHA_COOLDOWN
                    }
                    self._captcha_sent_at[sender] = now
                phone = text
                try:
                    await self.api.send_captcha(phone, base=base)
                except Exception:
                    result = (
                        "短信发送失败或受到风控；请稍后在官方客户端确认，原登录态未更改"
                    )
                    controller.stop()
                    return
                if not self._login_current(generation):
                    result = "登录已取消或超时；原登录态未更改"
                    controller.stop()
                    return
                stage = "captcha"
                await ev.send(
                    ev.plain_result(
                        "短信请求已提交；请在此私聊发送验证码（登录指令发起后 3 分钟内），或发送「取消」。请勿转发验证码。"
                    )
                )
                return
            if not re.fullmatch(r"[0-9]{4,8}", text.reveal()):
                await ev.send(
                    ev.plain_result("验证码格式无效；请发送 4-8 位数字或「取消」")
                )
                return
            attempts += 1
            try:
                cookie = await self.api.login_cellphone(phone, text, base=base)
            except Exception:
                if attempts >= 2:
                    result = (
                        "验证码登录未成功；已达到重试上限，请停止重试并检查是否受到风控"
                    )
                    controller.stop()
                else:
                    await ev.send(
                        ev.plain_result(
                            "验证码登录未成功；最多再试一次，若受到风控请停止重试"
                        )
                    )
                return
            # 等待器回调归宿主管理，不在此路径持久化；只有正常结束的会话可提交。
            controller.stop()

        @session_waiter(timeout=self._LOGIN_TIMEOUT)
        async def captcha_waiter(controller: SessionController, ev: AstrMessageEvent):
            nonlocal reply, abort
            if finished or abort:
                return
            if (
                ev.unified_msg_origin != origin
                or ev.get_sender_id() != sender
                or not ev.is_private_chat()
                or not ev.is_admin()
            ):
                return
            if not self._login_current(generation):
                controller.stop()
                return
            ev.stop_event()
            text = (ev.message_str or "").strip()
            command = text.removeprefix("/").strip()
            # 宿主会将本私聊的指令也交给等待器。先结束等待，由登录任务回收
            # 在途回复后再退出，避免在回调中取消并等待自身。
            if command in ("取消", "网易云退出登录"):
                abort = command
                controller.stop()
                return
            if command in ("网易云删除API", "网易云重装API"):
                await ev.send(
                    ev.plain_result("请先发送「取消」结束验证码登录，再执行维护指令。")
                )
                return
            if reply is not None:
                return
            reply = asyncio.create_task(handle_reply(controller, ev, LoginValue(text)))
            try:
                await reply
            except asyncio.CancelledError:
                if not finished:
                    raise
            finally:
                reply = None

        try:
            await captcha_waiter(event)
        except asyncio.TimeoutError:
            return "验证码等待超时；原登录态未更改"
        except Exception:
            return "验证码登录失败；原登录态未更改"
        finally:
            finished = True
            phone = ""
            if reply and not reply.done():
                reply.cancel()
                await asyncio.gather(reply, return_exceptions=True)
        if abort == "网易云退出登录":
            async with self._login_lock:
                if not self._login_current(generation):
                    return "登录已取消或超时；原登录态未更改"
                return self._clear_local_login()
        if abort == "取消":
            return "已取消验证码登录；原登录态未更改"
        if not cookie:
            return result
        return await self._verify_login(cookie, base, generation, "验证码")

    async def _verify_login(
        self, cookie: str | Cookie, base: str, generation: int, method: str
    ) -> str:
        if not self._login_current(generation):
            return "登录已取消或超时；新 Cookie 未保存"
        candidate = NetEaseAPI(
            proxy=self.cfg.get("http_proxy", ""), ncm_api_base=base, cookie=cookie
        )
        try:
            return await self._save_login(cookie, candidate, generation, method)
        finally:
            await candidate.close()

    async def _save_login(
        self, cookie: str | Cookie, candidate: NetEaseAPI, generation: int, method: str
    ) -> str:
        cookie = Cookie(cookie)
        if not has_music_u(cookie):
            return "新 Cookie 缺少 MUSIC_U 登录凭证（疑似游客态）；原登录态未更改，请重新扫码"
        try:
            valid = await candidate.probe_login(force=True)
        except Exception:
            valid = False
        account = candidate.account
        if not valid or not account.uid:
            reason = account.reason
            if reason == "guest":
                return (
                    "新 Cookie 复核为游客/匿名会话（非账号登录），原登录态未更改；"
                    "请确认网易云 App 上登录的是要绑定的账号后重新扫码"
                )
            if reason == "mismatch":
                return (
                    "新 Cookie 复核发现 account 与 profile 不是同一用户"
                    "（疑似接口缓存串号），原登录态未更改；请稍等片刻后重新扫码"
                )
            if reason == "bad_code":
                return "新 Cookie 未通过独立 UID 复核（接口返回异常）；原登录态未更改，请检查服务后重试"
            return "新 Cookie 未通过独立 UID 复核；原登录态未更改，请检查服务或重试"
        async with self._login_lock:
            if not self._login_current(generation):
                return "登录已取消或超时；新 Cookie 未保存"
            try:
                if not self.login_store.commit(
                    cookie, lambda: self._login_current(generation)
                ):
                    return "登录已取消或超时；新 Cookie 未保存"
            except (OSError, ValueError):
                logger.warning("[ncm_player] 登录凭据加密保存失败")
                return "新 Cookie 复核通过，但本地保存失败；原登录态未更改"
            self.api.adopt_login(candidate)
            self._invalid_notice_ts = 0.0
        # 登录回复只报告持久化状态。
        storage = (
            "已加密保存。"
            if self.login_store.persistent
            else "仅保留在内存，重载后需重新登录。"
        )
        return f"{method}登录成功 · {account.membership} · {storage}"

    async def _login_flow(self, event: AstrMessageEvent, generation: int) -> str:
        base = self._login_base
        try:
            key = LoginValue(await self.api.qr_key(base=base))
            qrimg = LoginValue(await self.api.qr_create(key, base=base))
            if not self._login_current(generation):
                return "登录已取消或超时，请重新发起扫码"
            image = Image.fromBytes(
                base64.b64decode(qrimg.reveal().split(",", 1)[1], validate=True)
            )
            del qrimg
            if image is None:
                raise ValueError("QR component unavailable")
            await event.send(
                event.chain_result(
                    [
                        image,
                        Plain("请用网易云音乐 App 扫码登录（3 分钟内有效）"),
                    ]
                )
            )
            del image
        except Exception as e:
            logger.warning(f"[ncm_player] 生成或发送二维码失败: {error_code(e)}")
            return "二维码生成或发送失败，请检查 API 服务后重试"

        confirmed = False
        while self._login_current(generation):
            await asyncio.sleep(1.5)
            if not self._login_current(generation):
                break
            try:
                code, cookie = await self.api.qr_check(key, base=base)
            except Exception as e:
                logger.warning(f"[ncm_player] 扫码状态查询失败: {error_code(e)}")
                continue
            if not self._login_current(generation):
                break
            if code == 800:
                return "二维码已过期，请重新发起登录"
            if code == 802 and not confirmed:
                confirmed = True
                await event.send(
                    event.plain_result("扫码成功，请在网易云音乐 App 上点击确认登录")
                )
            if code != 803:
                continue
            if not has_music_u(cookie):
                # 典型坑：服务只下发游客态 Cookie（仅 MUSIC_A），此时扫码看似
                # 成功，复核却得到同一个游客账号。必须拒绝，不能保存。
                logger.warning(
                    "[ncm_player] 扫码已确认，但新 Cookie 缺少 MUSIC_U 登录凭证"
                    "；疑似游客态，原登录态未更改"
                )
                return (
                    "扫码已确认，但服务仅返回游客态 Cookie（缺少 MUSIC_U 登录凭证），"
                    "原登录态未更改；请确认 App 上登录的是要绑定的账号后重新扫码"
                )
            return await self._verify_login(cookie, base, generation, "扫码")
        return "登录等待超时，请重新发起"
