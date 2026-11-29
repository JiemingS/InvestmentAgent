"""Coalesce asynchronous service work without tying it to one caller's lifetime."""

import asyncio
from collections.abc import Awaitable, Callable, Hashable


class SingleFlight[Key: Hashable, Value]:
    def __init__(self, *, cancel_when_unobserved: bool = False):
        self._tasks: dict[Key, asyncio.Task[Value]] = {}
        self._closed = False
        self._cancel_when_unobserved = cancel_when_unobserved
        self._waiters: dict[asyncio.Task[Value], int] = {}
        self._retired: set[asyncio.Task[Value]] = set()

    def active(self, key: Key) -> bool:
        return key in self._tasks and not self._tasks[key].done()

    async def run(self, key: Key, operation: Callable[[], Awaitable[Value]]) -> Value:
        if self._closed:
            raise RuntimeError("Refresh service is shutting down.")
        task = self._tasks.get(key)
        if task is None:
            task = asyncio.create_task(self._execute(operation))
            self._tasks[key] = task
            task.add_done_callback(lambda completed: self._settled(key, completed))
        if not self._cancel_when_unobserved:
            return await asyncio.shield(task)
        self._waiters[task] = self._waiters.get(task, 0) + 1
        try:
            return await asyncio.shield(task)
        finally:
            remaining = self._waiters[task] - 1
            if remaining:
                self._waiters[task] = remaining
            else:
                del self._waiters[task]
                if not task.done():
                    if self._tasks.get(key) is task:
                        del self._tasks[key]
                    self._retired.add(task)
                    task.cancel()

    @staticmethod
    async def _execute(operation: Callable[[], Awaitable[Value]]) -> Value:
        return await operation()

    def _settled(self, key: Key, task: asyncio.Task[Value]) -> None:
        self._retired.discard(task)
        if self._tasks.get(key) is task:
            del self._tasks[key]
        if not task.cancelled():
            # The last waiting caller may have disconnected before the task settled.
            task.exception()

    async def close(self) -> None:
        self._closed = True
        tasks = set(self._tasks.values()) | self._retired
        for task in tasks:
            task.cancel()
        try:
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            self._closed = False
