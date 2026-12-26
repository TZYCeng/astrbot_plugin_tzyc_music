"""独立的图片渲染线程池：提交前限流，文件保护覆盖整个发送过程。"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from functools import partial
from typing import TYPE_CHECKING, AsyncIterator, Callable

if TYPE_CHECKING:
    from .cache import FileCache


class RenderPool:
    def __init__(self, workers: int, cache: FileCache):
        self._cache = cache
        self._executor = ThreadPoolExecutor(
            max_workers=workers, thread_name_prefix="ncm-render"
        )
        self._slots = asyncio.Semaphore(workers)
        self._jobs: set[asyncio.Future] = set()
        self._closing: asyncio.Task | None = None

    def _finished(self, job: asyncio.Future) -> None:
        # 只按实际工作结束归还槽位，发送较慢不占渲染线程。
        self._jobs.discard(job)
        self._slots.release()

    def _discard_unused(self, job: asyncio.Future) -> None:
        # 即使调用方已离开，也要取走工作线程稍后抛出的异常。
        if not job.cancelled() and job.exception() is None:
            self._cache.discard(job.result())

    @asynccontextmanager
    async def render(
        self, func: Callable[..., str], *args, **kwargs
    ) -> AsyncIterator[str]:
        if self._closing is not None:
            raise RuntimeError("图片渲染池已关闭")
        await self._slots.acquire()
        try:
            if self._closing is not None:  # 等待槽位期间可能已关闭
                raise RuntimeError("图片渲染池已关闭")
            job = asyncio.get_running_loop().run_in_executor(
                self._executor, partial(func, *args, **kwargs)
            )
        except BaseException:
            self._slots.release()
            raise
        self._jobs.add(job)
        job.add_done_callback(self._finished)
        try:
            path = await asyncio.shield(job)
        except asyncio.CancelledError:
            # 线程无法中止。调用方立即退出，未交付的图在写完之后再删除。
            if job.done():
                self._discard_unused(job)
            else:
                job.add_done_callback(self._discard_unused)
            raise
        try:
            yield path
        finally:
            # 已开始发送时，即使取消或报错，适配器也可能仍在读取文件。
            self._cache.release(path, grace=10)

    async def _shutdown(self) -> None:
        if self._jobs:
            await asyncio.gather(*self._jobs, return_exceptions=True)
        await asyncio.to_thread(self._executor.shutdown, wait=True)

    async def close(self) -> None:
        if self._closing is None:
            self._closing = asyncio.create_task(self._shutdown())
        await asyncio.shield(self._closing)
