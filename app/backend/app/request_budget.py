from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
import time
from typing import Callable, Iterator

import httpx


class BudgetExceeded(Exception):
    def __init__(self, attempted: bool = False):
        self.attempted = attempted
        super().__init__("Request budget exhausted")


class ResponseTooLarge(Exception):
    pass


class RequestBudget:
    def __init__(self, seconds: float, *, clock: Callable[[], float] | None = None):
        if seconds <= 0:
            raise ValueError("A positive request budget is required")
        self.clock = clock or time.monotonic
        self.deadline = self.clock() + seconds

    def remaining(self) -> float:
        seconds = self.deadline - self.clock()
        if seconds <= 0:
            raise BudgetExceeded()
        return seconds

    def request(self, method: str, url: str, *, verify=True, trust_env=False,
                max_bytes=8 * 1024 * 1024, limit_seconds: float | None = None, **kwargs) -> httpx.Response:
        self.remaining()
        attempted = False

        async def exchange():
            nonlocal attempted
            seconds = self.remaining()
            if limit_seconds is not None:
                seconds = min(seconds, limit_seconds)
            # Per-I/O httpx timeouts alone do not bound a sequence or a trickling response.
            async with asyncio.timeout(seconds):
                async with httpx.AsyncClient(verify=verify, trust_env=trust_env, follow_redirects=False,
                                             timeout=httpx.Timeout(seconds, connect=min(5.0, seconds))) as client:
                    remaining = min(seconds, self.remaining())
                    attempted = True
                    async with client.stream(method, url,
                                             timeout=httpx.Timeout(remaining, connect=min(5.0, remaining)),
                                             **kwargs) as response:
                        data = bytearray()
                        async for chunk in response.aiter_bytes():
                            self.remaining()
                            if len(data) + len(chunk) > max_bytes:
                                raise ResponseTooLarge()
                            data.extend(chunk)
                        self.remaining()
                        headers = [(key, value) for key, value in response.headers.multi_items()
                                   if key.lower() not in {"content-encoding", "content-length", "transfer-encoding"}]
                        return httpx.Response(response.status_code, headers=headers, content=bytes(data),
                                              request=response.request)
        try:
            return asyncio.run(exchange())
        except (TimeoutError, BudgetExceeded):
            raise BudgetExceeded(attempted) from None


_current: ContextVar[RequestBudget | None] = ContextVar("mountain_request_budget", default=None)


def current_budget() -> RequestBudget | None:
    return _current.get()


@contextmanager
def budget_scope(seconds: float, *, clock: Callable[[], float] | None = None) -> Iterator[RequestBudget]:
    existing = current_budget()
    if existing is not None:
        yield existing
        return
    budget = RequestBudget(seconds, clock=clock)
    token = _current.set(budget)
    try:
        yield budget
    finally:
        _current.reset(token)
