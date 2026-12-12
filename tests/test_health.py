"""Фоновые задачи и бот в /api/health: упавшая задача видна как «down» и пишет ошибку в журнал, а не умирает молча."""
from __future__ import annotations

import asyncio
import unittest

from app.health import BOT_STALE_AFTER, Health, watch_bot


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class FakeBot:
    def __init__(self) -> None:
        self.up = True
        self.calls = 0

    async def get_me(self) -> object:
        self.calls += 1
        if not self.up:
            raise OSError("нет связи")
        return object()


class HealthCase(unittest.IsolatedAsyncioTestCase):
    async def test_crashed_task_is_down_and_logged(self) -> None:
        health = Health()
        stop = asyncio.Event()

        async def crashes() -> None:
            raise RuntimeError("сломалось")

        with self.assertLogs("site.health", "ERROR") as logs:
            alive = health.watch("orders", stop.wait())
            dead = health.watch("indexnow", crashes())
            await asyncio.sleep(0)
            await asyncio.sleep(0)
        self.assertIn("indexnow", logs.output[0])
        self.assertEqual(health.snapshot(), {"orders": "ok", "indexnow": "down"})
        self.assertTrue(dead.done())
        stop.set()
        await alive
        self.assertEqual(health.snapshot()["orders"], "down")      # закончилась — тоже не работает

    async def test_bot_goes_stale_without_telegram(self) -> None:
        clock, bot = Clock(), FakeBot()
        health = Health(clock=clock)
        stop = asyncio.Event()
        health.watch("bot", watch_bot(bot, health, stop, every=0.01))  # type: ignore[arg-type]
        await asyncio.sleep(0.05)
        self.assertEqual(health.snapshot(), {"bot": "ok"})
        bot.up = False
        with self.assertLogs("site.health", "WARNING"):
            await asyncio.sleep(0.05)
        clock.now += BOT_STALE_AFTER + 1                          # три минуты без ответа Telegram
        self.assertEqual(health.snapshot(), {"bot": "stale"})
        bot.up = True
        await asyncio.sleep(0.05)
        self.assertEqual(health.snapshot(), {"bot": "ok"})         # проверка пережила ошибки и вернулась
        stop.set()


if __name__ == "__main__":
    unittest.main()
