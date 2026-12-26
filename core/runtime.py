"""点歌入口共用的运行预算。仅管理插件创建的子任务，不取消宿主消息任务。"""

import asyncio
import math
import time
from collections import Counter, OrderedDict, deque
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TypeVar

from astrbot.api import logger

from .errors import error_code

T = TypeVar("T")


def setting(cfg: dict, key: str, default: int, minimum: int, maximum: int) -> int:
    """兼容旧配置的数字字符串；非法值不写回配置，也不将其原文记入日志。"""
    raw = cfg.get(key, default)
    try:
        if isinstance(raw, bool) or not isinstance(raw, (int, str)):
            raise ValueError
        value = int(raw)
        if minimum <= value <= maximum:
            return value
    except ValueError:
        pass
    logger.warning(f"[ncm_player] config={key} error=out_of_range default={default}")
    return default


class Limits:
    def __init__(self, cfg: dict):
        self.task_timeout = setting(cfg, "task_timeout", 55, 1, 1800)
        self.maintenance_timeout = setting(cfg, "maintenance_timeout", 600, 1, 7200)
        self.max_tasks = setting(cfg, "max_tasks", 16, 1, 128)
        self.download_concurrency = setting(cfg, "download_concurrency", 3, 1, 16)
        self.render_workers = setting(cfg, "render_workers", 2, 1, 8)
        self.image_max_mb = setting(cfg, "image_max_mb", 4, 1, 16)
        self.cache_max_mb = setting(cfg, "cache_max_mb", 512, 1, 65536)
        self.cache_ttl = setting(cfg, "cache_ttl", 3600, 1, 604800)
        self.pending_limit = setting(cfg, "pending_limit", 256, 1, 4096)
        self.rate_window = setting(cfg, "rate_window", 60, 1, 3600)
        self.user_rate_limit = setting(cfg, "user_rate_limit", 10, 0, 1000)
        self.group_rate_limit = setting(cfg, "group_rate_limit", 40, 0, 1000)


class Rejected(RuntimeError):
    """只携带固定错误码和允许发给用户的说明。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class RateLimiter:
    """按最后一次准入时间排序；两级滑窗原子扣费，拒绝不创建键、不延长窗口。"""

    MAX_KEYS = 8192

    def __init__(self, limits: Limits):
        self.limits = limits
        self._buckets: OrderedDict[tuple[str, str, str], deque[float]] = OrderedDict()

    def prune(self, now: float) -> None:
        cutoff = now - self.limits.rate_window
        while self._buckets and next(iter(self._buckets.values()))[-1] <= cutoff:
            self._buckets.popitem(last=False)

    def admit(self, platform: str, user: str, group: str, now: float) -> None:
        self.prune(now)
        window = self.limits.rate_window
        keys = []
        for scope, identity, limit, label in (
            ("user", user, self.limits.user_rate_limit, "你"),
            ("group", group, self.limits.group_rate_limit, "本群"),
        ):
            if not identity or not limit:
                continue
            key = (scope, platform, identity)
            hits = self._buckets.get(key)
            if hits:
                while hits and hits[0] <= now - window:
                    hits.popleft()
                if len(hits) >= limit:
                    wait = max(1, math.ceil(hits[0] + window - now))
                    raise Rejected(
                        f"{scope}_limit", f"{label}点歌太频繁，请 {wait} 秒后再试"
                    )
            keys.append(key)
        if (
            len(self._buckets) + sum(k not in self._buckets for k in keys)
            > self.MAX_KEYS
        ):
            raise Rejected("busy", "点歌服务繁忙，请稍后重试")
        for key in keys:
            self._buckets.setdefault(key, deque()).append(now)
            self._buckets.move_to_end(key)


@dataclass
class JobTrace:
    """只记录内部阶段名、错误类别及计数，不保留事件、关键词、账号或媒体地址。"""

    kind: str
    stage: str = "admit"
    status: str = "ok"
    source: str = "-"
    code: str = "-"
    attempts: int = 0
    delivery: str = "-"
    started: float = field(default_factory=time.monotonic)
    costs: Counter = field(default_factory=Counter)
    elapsed_ms: int = 0

    def step(self, stage: str) -> None:
        elapsed = int((time.monotonic() - self.started) * 1000)
        self.costs[self.stage] += elapsed - self.elapsed_ms
        self.elapsed_ms = elapsed
        self.stage = stage

    def summary(self) -> str:
        costs = ",".join(
            f"{key}:{ms}" for key, ms in self.costs.items() if key != "admit"
        )
        return (
            f"job={self.kind} status={self.status} stage={self.stage} code={self.code} "
            f"source={self.source} attempts={self.attempts} delivery={self.delivery} "
            f"elapsed_ms={self.elapsed_ms} stages_ms={costs or '-'}"
        )


# 同一任务的嵌套发送、回退、可选内容共享一条记录；并发点歌不能覆盖彼此。
_trace: ContextVar[JobTrace | None] = ContextVar("ncm_trace", default=None)


def current_trace() -> JobTrace:
    return _trace.get() or JobTrace("internal")


class MusicRuntime:
    def __init__(self, limits: Limits):
        self.limits = limits
        self.limiter = RateLimiter(limits)
        self.downloads = asyncio.Semaphore(limits.download_concurrency)
        self.jobs: set[asyncio.Task] = set()
        self.history: deque[JobTrace] = deque(maxlen=32)
        self.counts: Counter = Counter()
        self.closed = False

    async def run(
        self,
        kind: str,
        platform: str,
        user: str,
        group: str,
        work: Callable[[], Awaitable[T]],
    ) -> T:
        trace = JobTrace(kind)
        token = _trace.set(trace)
        task = None
        try:
            if self.closed:
                raise Rejected("closed", "插件已关闭")
            if len(self.jobs) >= self.limits.max_tasks:
                raise Rejected("busy", "点歌服务繁忙，请稍后重试")
            # 选单只允许消费一次，已在搜索准入时扣费。等待用户回复不占任务槽。
            if kind != "select":
                self.limiter.admit(platform, user, group, time.monotonic())
            task = asyncio.create_task(work())
            self.jobs.add(task)
            done, _ = await asyncio.wait({task}, timeout=self.limits.task_timeout)
            if not done:
                if trace.delivery != "-":
                    message = "主消息已提交，附加内容处理超时"
                elif trace.stage == "send":
                    message = "点歌任务超时，投递结果未确认，请勿重复提交"
                else:
                    message = "点歌任务超时，请稍后重试"
                raise Rejected("deadline", message)
            return task.result()
        except Rejected as exc:
            trace.status = "timeout" if exc.code == "deadline" else "rejected"
            trace.code = exc.code
            raise
        except asyncio.CancelledError:
            trace.status = "cancelled"
            raise
        except Exception as exc:
            trace.status, trace.code = "failed", error_code(exc)
            raise
        finally:
            _trace.reset(token)
            if task is not None:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                self.jobs.discard(task)
            trace.step(trace.stage)
            self.history.append(trace)
            self.counts[trace.status] += 1
            logger.info(f"[ncm_player] {trace.summary()}")

    async def close(self):
        self.closed = True
        tasks = tuple(self.jobs)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.jobs.clear()
