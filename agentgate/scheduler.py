"""Admission control in front of a shared LLM server.

Many agents share one GPU. The gate allows at most `slots` requests at the server
at once; the rest wait in a priority queue (lower number first, FIFO inside a class),
so interactive agents are not stuck behind batch work. Waiting is cheap for an
agent: it mostly waits for tools anyway.
"""
import asyncio
import heapq
import itertools
import time
from contextlib import asynccontextmanager


class PriorityGate:
    def __init__(self, slots):
        self.slots = slots
        self.busy = 0
        self._queue = []  # (priority, seq, future)
        self._seq = itertools.count()

    @asynccontextmanager
    async def slot(self, priority=1):
        """Hold one server slot; yields the seconds spent waiting in the queue."""
        t0 = time.perf_counter()
        if self.busy < self.slots and not self._queue:
            self.busy += 1
        else:
            fut = asyncio.get_running_loop().create_future()
            heapq.heappush(self._queue, (priority, next(self._seq), fut))
            try:
                await fut  # the releaser hands its slot over, so busy stays unchanged
            except asyncio.CancelledError:
                if fut.done() and not fut.cancelled():
                    self._release()  # the slot was handed over just as we were cancelled
                raise
        try:
            yield time.perf_counter() - t0
        finally:
            self._release()

    def _release(self):
        while self._queue:
            _, _, fut = heapq.heappop(self._queue)
            if not fut.done():  # skip waiters that were cancelled
                fut.set_result(None)
                return
        self.busy -= 1
