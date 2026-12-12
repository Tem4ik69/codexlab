"""Живы ли фоновые задачи и бот — для /api/health и мониторинга.

Каждая задача (доставка заявок, рассылка, IndexNow, приём событий других машин, опрос Telegram) запускается
через watch(): если она упала, ошибка уходит в журнал, а /api/health показывает её как «down» — раньше задача
умирала молча, и это было видно только по пропавшим заявкам. Бот вдобавок раз в минуту спрашивает у Telegram
getMe: связи нет дольше трёх минут — «stale».
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Awaitable, Callable

from aiogram import Bot

log = logging.getLogger("site.health")

BOT_CHECK_EVERY = 60          # секунд между проверками связи бота с Telegram
BOT_STALE_AFTER = 180         # без ответа Telegram дольше — бот «stale»


class Health:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._tasks: dict[str, asyncio.Task[object]] = {}
        self._beats: dict[str, float] = {}

    def watch(self, name: str, coro: Awaitable[object]) -> asyncio.Task[object]:
        """Запускает задачу; упала — ошибка в журнал, в /api/health — «down»."""
        task: asyncio.Task[object] = asyncio.ensure_future(coro)
        self._tasks[name] = task

        def done(finished: asyncio.Task[object]) -> None:
            if finished.cancelled():
                return
            exc = finished.exception()
            if exc is not None:
                log.error("фоновая задача «%s» остановилась с ошибкой", name, exc_info=exc)
        task.add_done_callback(done)
        return task

    def beat(self, name: str) -> None:
        """Отметка «жив» для задач, которые проверяют связь сами (бот)."""
        self._beats[name] = self._clock()

    def snapshot(self) -> dict[str, str]:
        """Имя задачи → ok, stale (бот давно не отвечал) или down (задача остановилась)."""
        out: dict[str, str] = {}
        for name, task in self._tasks.items():
            if task.done():
                out[name] = "down"
            elif name in self._beats or name == "bot":
                last = self._beats.get(name)
                out[name] = "ok" if last is not None and self._clock() - last < BOT_STALE_AFTER else "stale"
            else:
                out[name] = "ok"
        return out


async def watch_bot(bot: Bot, health: Health, stop: asyncio.Event, every: float = BOT_CHECK_EVERY) -> None:
    """Раз в минуту getMe: ответил Telegram — отметка «bot» в /api/health. Ошибки не роняют проверку."""
    while not stop.is_set():
        try:
            await bot.get_me()
            health.beat("bot")
        except Exception as exc:              # нет связи — отметка устареет, мониторинг увидит «stale»
            log.warning("бот: Telegram не отвечает (%s)", type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=every)
        except asyncio.TimeoutError:
            pass
