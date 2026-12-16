"""One bounded FIFO for the service's event loop. No worker exists while queued."""

import asyncio
import math
import os
from collections import deque


class ParseAdmission:
    def __init__(self):
        self.limit = int(os.environ.get("PDFFAST_MAX_CONCURRENT_PARSES", "2"))
        self.capacity = int(os.environ.get("PDFFAST_MAX_QUEUED_PARSES", "8"))
        self.timeout = float(os.environ.get("PDFFAST_QUEUE_TIMEOUT_SECONDS", "30"))
        if self.limit < 1:
            raise ValueError("PDFFAST_MAX_CONCURRENT_PARSES must be positive")
        if self.capacity < 0:
            raise ValueError("PDFFAST_MAX_QUEUED_PARSES must be non-negative")
        if not math.isfinite(self.timeout) or self.timeout <= 0:
            raise ValueError("PDFFAST_QUEUE_TIMEOUT_SECONDS must be finite and positive")
        self.running = 0
        self.waiters: deque[asyncio.Future[bool]] = deque()
        self.closed = False

    async def acquire(self) -> bool:
        if self.closed:
            return False
        if self.running < self.limit:
            self.running += 1
            return True
        if len(self.waiters) >= self.capacity:
            return False

        waiter = asyncio.get_running_loop().create_future()
        self.waiters.append(waiter)
        accepted = False
        try:
            async with asyncio.timeout(self.timeout):
                granted = await waiter
            accepted = granted and not self.closed
            return accepted
        except TimeoutError:
            return False
        finally:
            if waiter.cancelled():
                if waiter in self.waiters:
                    self.waiters.remove(waiter)
            elif not accepted and waiter.done() and waiter.result():
                # A cancellation/shutdown can race with an already transferred slot.
                self.release()

    def release(self) -> None:
        while self.waiters:
            waiter = self.waiters.popleft()
            if not waiter.done():
                waiter.set_result(True)
                return
        self.running -= 1

    def close(self) -> None:
        self.closed = True
        while self.waiters:
            waiter = self.waiters.popleft()
            if not waiter.done():
                waiter.set_result(False)
