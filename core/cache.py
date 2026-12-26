"""只管理插件生成的临时文件；不读取内容、不提供命中或复用接口。"""

import math
import os
import re
import stat
import threading
import time
from dataclasses import dataclass
from pathlib import Path

AUDIO_TTL = 120

# 兼容旧版 uuid.hex[:8]，不按扩展名清理用户放在同一目录的文件。
_ID = r"(?:[0-9a-f]{8}|[0-9a-f]{32})"
_OWNED = re.compile(
    rf"[0-9]+_{_ID}\.(?:mp3|flac|m4a|aac|ogg|wav)"
    rf"|(?:selection|playing|comment)_{_ID}\.png"
    r"|login_qr_[0-9a-f]{32}\.png"
)


@dataclass(frozen=True, slots=True)
class CacheStats:
    removed: int = 0
    failed: int = 0
    files: int = 0
    bytes: int = 0


def _regular(path: Path) -> os.stat_result | None:
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        return None
    return info


class FileCache:
    """每次写入使用唯一文件名，先 pin，再由所有者 release 或 discard。

    目录由插件创建。上限包含受保护文件，无法安全腾出空间时允许暂时超限。
    扫描和排序不占用登记锁，实际删除与 pin 互斥；调用方在线程池运行 sweep。
    """

    def __init__(self, directory: Path, max_bytes: int, ttl: float):
        self.directory = Path(directory).absolute()
        # 固定宿主数据目录的真实路径（macOS /var 等别名合法），不解析 cache 自身。
        self._root = self.directory.parent.resolve() / self.directory.name
        self.max_bytes = max_bytes
        self.ttl = ttl
        self._lock = threading.Lock()
        self._sweep_lock = threading.Lock()
        # monotonic 截止时间；inf 表示仍由下载、渲染或发送方持有。
        self._protected: dict[Path, float] = {}

    def _path(self, path: str | Path) -> Path | None:
        path = Path(path)
        if (
            ".." in path.parts
            or path.absolute().parent != self.directory
            or not _OWNED.fullmatch(path.name)
        ):
            return None
        return self.directory / path.name

    def _check_directory(self) -> None:
        root = self.directory
        if (
            not stat.S_ISDIR(root.lstat().st_mode)
            or root.resolve(strict=True) != self._root
        ):
            raise OSError("拒绝使用非独立的缓存目录")

    def _prune(self) -> None:
        # 即使没有周期清扫，持续生成卡片也不会累积历史宽限记录。
        now = time.monotonic()
        for path in [p for p, end in self._protected.items() if end <= now]:
            del self._protected[path]

    def pin(self, path: str | Path) -> None:
        target = self._path(path)
        if target is None:
            raise ValueError("不是插件缓存路径")
        with self._lock:
            self._prune()
            self._check_directory()
            if target in self._protected:
                raise ValueError("缓存文件仍在使用")
            try:
                if _regular(target) is None:
                    raise ValueError("不是独立普通文件")
            except FileNotFoundError:
                pass  # 正常情况：保存前登记。
            self._protected[target] = math.inf

    def release(self, path: str | Path, grace: float = 0) -> None:
        target = self._path(path)
        with self._lock:
            self._prune()
            if target is None or self._protected.get(target) != math.inf:
                return
            if grace > 0 and math.isfinite(grace):
                self._protected[target] = time.monotonic() + grace
            else:
                del self._protected[target]

    def _unlink(self, path: Path, seen: os.stat_result | None = None) -> None:
        # 扫描和删除之间目录或文件可能已被替换，不能只检查扫描时的类型。
        self._check_directory()
        current = _regular(path)
        if current is None or (
            seen is not None
            and (
                not os.path.samestat(current, seen)
                or current.st_mtime_ns != seen.st_mtime_ns
                or current.st_size != seen.st_size
            )
        ):
            raise OSError("缓存文件已被替换")
        path.unlink()

    def discard(self, path: str | Path) -> bool:
        """仅供文件所有者取消、失败或定时回收时调用；不存在视为成功。"""
        target = self._path(path)
        if target is None:
            return False
        with self._lock:
            self._prune()
            self._protected.pop(target, None)
            try:
                self._unlink(target)
            except FileNotFoundError:
                pass
            except (OSError, RuntimeError):
                return False
            return True

    def sweep(self, *, force: bool = False) -> CacheStats:
        """先清孤儿二维码及过期文件，再按 mtime 从旧到新腾出空间。"""
        with self._sweep_lock:
            with self._lock:
                self._prune()
            now = time.time()
            removed = failed = files = size = 0
            candidates = []
            try:
                self._check_directory()
                for path in self.directory.iterdir():
                    if not _OWNED.fullmatch(path.name):
                        continue
                    try:
                        info = _regular(path)
                    except FileNotFoundError:
                        continue
                    except OSError:
                        failed += 1
                        continue
                    if info is None:
                        continue
                    files += 1
                    size += info.st_size
                    ttl = (
                        self.ttl if path.suffix == ".png" else min(self.ttl, AUDIO_TTL)
                    )
                    expired = (
                        force
                        or path.name.startswith("login_qr_")
                        or now - info.st_mtime >= ttl
                    )
                    candidates.append((not expired, info.st_mtime_ns, path, info))
            except (OSError, RuntimeError):
                return CacheStats(failed=failed + 1, files=files, bytes=size)

            for fresh, _, path, info in sorted(candidates):
                if fresh and size <= self.max_bytes:
                    break
                with self._lock:
                    if path in self._protected:
                        continue
                    try:
                        self._unlink(path, info)
                    except FileNotFoundError:
                        pass  # 扫描后所有者主动 discard 了文件。
                    except (OSError, RuntimeError):
                        failed += 1
                        continue
                    else:
                        removed += 1
                files -= 1
                size -= info.st_size
            return CacheStats(removed, failed, files, size)
