"""Lightweight asyncio scheduler helpers for Fluxer cogs."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, time, timedelta, timezone
from typing import Awaitable, Callable

logger = logging.getLogger(__name__)


class IntervalLoop:
    """Runs an async callback repeatedly on a fixed interval."""

    def __init__(
        self,
        coro_factory: Callable[[], Awaitable[None]],
        *,
        seconds: float,
        name: str,
        wait_for_ready: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self._coro_factory = coro_factory
        self._seconds = seconds
        self._name = name
        self._wait_for_ready = wait_for_ready
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._task = asyncio.create_task(self._runner(), name=f"fluxer-loop-{self._name}")

    def cancel(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
        self._task = None

    async def _runner(self) -> None:
        if self._wait_for_ready is not None:
            await self._wait_for_ready()
        while True:
            try:
                await self._coro_factory()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error("Fluxer loop '%s' error: %s", self._name, e, exc_info=True)
            await asyncio.sleep(self._seconds)


class DailyTimeLoop:
    """Runs an async callback daily at one or more UTC times."""

    def __init__(
        self,
        coro_factory: Callable[[], Awaitable[None]],
        *,
        times: list[time],
        name: str,
        wait_for_ready: Callable[[], Awaitable[None]] | None = None,
        run_if_missed_after: time | None = None,
    ) -> None:
        self._coro_factory = coro_factory
        self._times = sorted(times, key=lambda t: (t.hour, t.minute, t.second))
        self._name = name
        self._wait_for_ready = wait_for_ready
        self._run_if_missed_after = run_if_missed_after
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._task = asyncio.create_task(self._runner(), name=f"fluxer-daily-{self._name}")

    def cancel(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
        self._task = None

    def _seconds_until_next(self, now: datetime) -> float:
        candidates: list[datetime] = []
        for t in self._times:
            dt = now.replace(
                hour=t.hour, minute=t.minute, second=t.second, microsecond=0, tzinfo=timezone.utc
            )
            if dt <= now:
                dt += timedelta(days=1)
            candidates.append(dt)
        next_run = min(candidates)
        return max(1.0, (next_run - now).total_seconds())

    async def _runner(self) -> None:
        if self._wait_for_ready is not None:
            await self._wait_for_ready()

        if self._run_if_missed_after is not None:
            now = datetime.now(timezone.utc)
            if (now.hour, now.minute) >= (
                self._run_if_missed_after.hour,
                self._run_if_missed_after.minute,
            ):
                try:
                    await self._coro_factory()
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.error(
                        "Fluxer daily loop '%s' catch-up error: %s", self._name, e, exc_info=True
                    )

        while True:
            delay = self._seconds_until_next(datetime.now(timezone.utc))
            await asyncio.sleep(delay)
            try:
                await self._coro_factory()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error("Fluxer daily loop '%s' error: %s", self._name, e, exc_info=True)
