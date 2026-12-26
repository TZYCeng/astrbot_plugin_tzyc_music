"""三级降级发送：语音 → 文件 → 音乐卡片 → 纯文本链接。

要点：aiocqhttp 适配器会把 Record 组件统一转成 base64 塞进 WebSocket，
大文件极易撑爆 ws 帧上限（Max payload size exceeded）。
因此在 aiocqhttp 平台上直接调用 event.bot 的原生 API，
按配置以 本地路径 / URL / base64 三种方式引用音频，绕开强制转码。
"""

import asyncio
import base64
import ntpath
import os
import posixpath
import urllib.parse
from dataclasses import dataclass
from pathlib import Path

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent
from astrbot.api.message_components import Record

from .errors import error_code
from .ncm_api import PlayInfo, Song
from .runtime import current_trace, setting


def _encode_audio(path: Path) -> str:
    return "base64://" + base64.b64encode(path.read_bytes()).decode("ascii")


def _windows_path(path: str) -> bool:
    return bool(ntpath.splitdrive(path)[0]) or path.startswith("\\\\")


def _absolute_path(path: str) -> bool:
    if _windows_path(path):
        drive, tail = ntpath.splitdrive(path)
        return bool(drive) and (
            drive.startswith(("\\\\", "//")) or tail.startswith(("/", "\\"))
        )
    return posixpath.isabs(path)


def to_guest_path(path: str, guest_platform: str = "") -> str:
    """用 PATH_CONVERT 的最长目录前缀映射到协议端路径；不猜测远端系统。

    格式：源绝对目录=>目标绝对目录，多条以分号分隔。
    auto 无映射时保留路径；windows/linux 仅校验结果路径类型。
    映射不会共享文件，目标目录必须由协议端实际挂载并可读。
    """
    style = (guest_platform or "auto").strip().lower()
    if style not in ("auto", "windows", "linux", "posix"):
        raise ValueError("guest_path_style 必须为 auto/windows/linux")
    if not _absolute_path(path):
        raise ValueError("本地发送需要绝对路径")
    source_module = ntpath if _windows_path(path) else posixpath
    normalized = source_module.normpath(path)
    comparable = source_module.normcase(normalized)
    matches = []
    for item in os.environ.get("PATH_CONVERT", "").split(";"):
        if not item.strip():
            continue
        src, separator, dst = item.partition("=>")
        src, dst = src.strip(), dst.strip()
        if not separator or not _absolute_path(src) or not _absolute_path(dst):
            raise ValueError("PATH_CONVERT 格式应为 源绝对目录=>目标绝对目录;...")
        if _windows_path(src) != _windows_path(path):
            continue
        prefix = source_module.normcase(source_module.normpath(src))
        boundary = (
            prefix if prefix.endswith(source_module.sep) else prefix + source_module.sep
        )
        if comparable == prefix or comparable.startswith(boundary):
            tail = normalized[len(prefix) :].lstrip(source_module.sep)
            target_module = ntpath if _windows_path(dst) else posixpath
            # POSIX 文件名中的反斜杠是字面字符，不应在 Linux 映射中改写。
            parts = tail.split(source_module.sep) if tail else []
            result = target_module.normpath(target_module.join(dst, *parts))
            matches.append((len(prefix), result))
    result = max(matches, key=lambda match: match[0])[1] if matches else path
    if (style == "windows" and not _windows_path(result)) or (
        style in ("linux", "posix") and _windows_path(result)
    ):
        raise ValueError(
            "协议端路径类型不匹配，请设置 PATH_CONVERT 为协议端可读的实际目录"
        )
    return result


def file_uri(path: str) -> str:
    """按目标路径生成 URI，包括 Windows 盘符及 UNC 网络共享。"""
    if not _absolute_path(path):
        raise ValueError("file URI 需要绝对路径")
    if _windows_path(path):
        norm = ntpath.normpath(path).replace("\\", "/")
        if norm.startswith("//"):
            return "file:" + urllib.parse.quote(norm, safe="/:")
        return "file:///" + urllib.parse.quote(norm, safe="/:")
    return "file://" + urllib.parse.quote(posixpath.normpath(path), safe="/:")


@dataclass(frozen=True)
class SendPlan:
    """同一次点歌的取流和发送共用同一份配置快照。"""

    automatic: bool
    load_mode: str
    channels: tuple[str, ...]

    @property
    def needs_audio(self) -> bool:
        return "voice" in self.channels or "file" in self.channels


class SongSender:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.send_timeout = setting(cfg, "send_timeout", 20, 1, 1800)

    def plan(self) -> SendPlan:
        mode = str(self.cfg.get("send_mode", "auto"))
        load_mode = str(self.cfg.get("load_mode", "file"))
        selected = mode.split("_")
        channels = tuple(
            channel
            for channel in ("voice", "file", "card")
            if (mode == "auto" or channel in selected)
            and not (channel == "file" and load_mode == "url")
        )
        return SendPlan(mode == "auto", load_mode, channels)

    # ---------- 平台工具 ----------

    @staticmethod
    def _raw_bot(event: AstrMessageEvent):
        """获取 aiocqhttp 的原生 bot 对象；非该平台返回 None"""
        bot = getattr(event, "bot", None)
        if bot is not None and hasattr(bot, "send_private_msg"):
            return bot
        return None

    @staticmethod
    def _is_group(event: AstrMessageEvent) -> bool:
        return bool(event.get_group_id())

    async def _bot_send(self, bot, event: AstrMessageEvent, segments: list[dict]):
        if self._is_group(event):
            await bot.send_group_msg(
                group_id=int(event.get_group_id()), message=segments
            )
        else:
            await bot.send_private_msg(
                user_id=int(event.get_sender_id()), message=segments
            )

    # ---------- 语音 ----------

    async def _try_record(
        self,
        event: AstrMessageEvent,
        play: PlayInfo,
        audio_path: str | None,
        *,
        load_mode: str | None = None,
    ) -> None:
        """成功返回 None，失败抛异常"""
        mode = load_mode or str(self.cfg.get("load_mode", "file"))
        bot = self._raw_bot(event)

        if bot is not None:
            if mode == "url":
                file_field = play.url
            elif mode == "base64":
                if not audio_path:
                    raise RuntimeError("base64 模式需要本地文件，但音频未下载")
                file_field = await asyncio.to_thread(_encode_audio, Path(audio_path))
            else:  # file
                if not audio_path:
                    raise RuntimeError("本地路径模式需要本地文件，但音频未下载")
                # 路径按 OneBot 协议端所在系统换算，不能用本机 Path.as_uri()
                guest = to_guest_path(
                    str(Path(audio_path).resolve()),
                    str(self.cfg.get("guest_path_style", "")),
                )
                file_field = file_uri(guest)
            seg = {"type": "record", "data": {"file": file_field}}
            await asyncio.wait_for(
                self._bot_send(bot, event, [seg]), timeout=self.send_timeout
            )
            return

        # 非 aiocqhttp 平台：走 AstrBot 标准链路（组件会被转 base64）
        record = (
            Record.fromFileSystem(audio_path)
            if audio_path
            else Record.fromURL(play.url)
        )
        await asyncio.wait_for(
            event.send(event.chain_result([record])), timeout=self.send_timeout
        )

    # ---------- 文件 ----------

    async def _try_file(
        self, event: AstrMessageEvent, song: Song, audio_path: str, ext: str
    ) -> None:
        bot = self._raw_bot(event)
        filename = f"{song.name} - {song.artists}.{ext}"
        if bot is not None and hasattr(bot, "upload_private_file"):
            guest = to_guest_path(
                str(Path(audio_path).resolve()),
                str(self.cfg.get("guest_path_style", "")),
            )
            if self._is_group(event):
                coro = bot.upload_group_file(
                    group_id=int(event.get_group_id()),
                    file=guest,
                    name=filename,
                )
            else:
                coro = bot.upload_private_file(
                    user_id=int(event.get_sender_id()),
                    file=guest,
                    name=filename,
                )
            await asyncio.wait_for(coro, timeout=self.send_timeout)
            return
        raise RuntimeError("当前平台不支持直接发送文件")

    # ---------- 音乐卡片 ----------

    async def _try_card(self, event: AstrMessageEvent, song: Song) -> None:
        bot = self._raw_bot(event)
        if bot is None:
            raise RuntimeError("当前平台不支持音乐卡片")
        seg = {
            "type": "music",
            "data": {"type": "163", "id": str(song.id)},
        }
        await asyncio.wait_for(
            self._bot_send(bot, event, [seg]), timeout=self.send_timeout
        )

    # ---------- 入口：按发送计划分发 ----------

    async def send(
        self,
        event: AstrMessageEvent,
        song: Song,
        play: PlayInfo | None,
        audio_path: str | None,
        *,
        plan: SendPlan | None = None,
    ) -> str:
        """自动模式首个成功即停，组合模式尝试全部；链接也失败时向调用方抛出。"""
        plan = plan or self.plan()
        succeeded: list[str] = []
        labels = {"voice": "语音", "file": "文件", "card": "卡片"}
        for channel in plan.channels:
            label = labels[channel]
            try:
                if channel == "voice":
                    if play is None:
                        continue
                    await self._try_record(
                        event, play, audio_path, load_mode=plan.load_mode
                    )
                elif channel == "file":
                    if play is None or not audio_path:
                        continue
                    await self._try_file(event, song, audio_path, play.ext)
                else:
                    # OneBot 原生音乐分享只需要歌曲 ID，不依赖本地文件或音频 URL。
                    await self._try_card(event, song)
            except Exception as exc:
                code = error_code(exc)
                current_trace().code = code
                logger.warning(f"[ncm_player] {label}发送失败 code={code}")
                continue
            succeeded.append(label)
            if plan.automatic:
                break

        if succeeded:
            return "+".join(succeeded)

        text = f"🎵 {song.name} - {song.artists}\n{song.page_url}"
        if plan.needs_audio and play is None:
            text = "未能获取完整音频，改发歌曲链接。\n" + text
        await asyncio.wait_for(
            event.send(event.plain_result(text)), timeout=self.send_timeout
        )
        return "链接"
