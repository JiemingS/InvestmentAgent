"""In-process admission control for a shared local Ollama instance."""
import asyncio
from collections import deque
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from time import monotonic

_background = ContextVar("background_inference", default=False)


@contextmanager
def background_inference():
    token = _background.set(True)
    try:
        yield
    finally:
        _background.reset(token)


class InferenceQueue:
    def __init__(self, capacity: int, queue_timeout: float):
        if not 1 <= capacity <= 4 or not 0 < queue_timeout <= 120:
            raise ValueError("Invalid local inference limits.")
        self.capacity = capacity
        self.queue_timeout = queue_timeout
        self.running = 0
        self.foreground = deque()
        self.background = deque()
        self.samples = deque(maxlen=128)

    def _admit(self):
        while self.running < self.capacity and (self.foreground or self.background):
            queue = self.foreground or self.background
            waiter = queue.popleft()
            if not waiter.cancelled():
                self.running += 1
                waiter.set_result(None)

    @asynccontextmanager
    async def slot(self):
        queue = self.background if _background.get() else self.foreground
        if len(self.foreground) + len(self.background) >= 32:
            raise TimeoutError("The local inference queue is full.")
        waiter = asyncio.get_running_loop().create_future()
        queue.append(waiter)
        added = monotonic()
        self._admit()
        admitted = None
        try:
            async with asyncio.timeout(self.queue_timeout):
                await waiter
            admitted = monotonic()
            yield
        finally:
            if waiter.done() and not waiter.cancelled():
                self.running -= 1
                if admitted is not None:
                    self.samples.append((round((admitted - added) * 1000),
                                         round((monotonic() - admitted) * 1000)))
            else:
                waiter.cancel()
                if waiter in queue:
                    queue.remove(waiter)
            self._admit()
