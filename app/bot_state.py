"""Память бота в базе: на каком шаге разговора человек и что выбрал — переживает релиз и перезапуск.

PgStateStorage — хранилище состояний aiogram (FSM) в таблице bot_states: шаг конструктора ТЗ или заказа сайта
и уже данные ответы. В ответах бывают имя, телефон и Telegram клиента, поэтому разговор, к которому не
возвращались BOT_STATE_DAYS дней, считается брошенным: бот его не видит, а запись удаляется при ближайшей
записи состояния (не чаще раза в SWEEP_EVERY секунд).

ChatPrefsMiddleware — перед каждым обновлением подгружает язык и валюту чата (app.brief_bot.ChatPrefs), после —
сохраняет, если человек их сменил. Сам ChatPrefs остаётся синхронным: обработчики читают его как раньше.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Mapping

from aiogram import BaseMiddleware
from aiogram.fsm.state import State
from aiogram.fsm.storage.base import BaseStorage, StateType, StorageKey
from aiogram.types import Chat, TelegramObject
from psycopg.types.json import Jsonb

from app.db import Conn, Database, utc_now

if TYPE_CHECKING:
    from app.brief_bot import ChatPrefs

log = logging.getLogger("site.bot")

BOT_STATE_DAYS = 7                   # незаконченный разговор старше — брошен: не виден и удаляется
SWEEP_EVERY = 3600.0                 # секунд между чистками брошенных разговоров


def _cutoff(days: int) -> str:
    """Граница «брошенного» — в том же виде, что utc_now(): строки сравниваются как время."""
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")


def state_key(key: StorageKey) -> str:
    """Ключ записи: всё, чем aiogram различает разговоры, — бот, чат, пользователь, тема, бизнес, назначение."""
    return ":".join(str(part) for part in (key.bot_id, key.chat_id, key.user_id, key.thread_id or "",
                                            key.business_connection_id or "", key.destiny))


class PgStateStorage(BaseStorage):
    """Состояния aiogram в PostgreSQL (таблица bot_states, шаг схемы 0005)."""

    def __init__(self, db: Database, *, days: int = BOT_STATE_DAYS, sweep_every: float = SWEEP_EVERY) -> None:
        self._db = db
        self._days = days
        self._sweep_every = sweep_every
        self._swept = float("-inf")

    def _sweep(self, conn: Conn) -> None:
        now = time.monotonic()
        if now - self._swept >= self._sweep_every:
            self._swept = now
            conn.execute("DELETE FROM bot_states WHERE updated_at < %s", (_cutoff(self._days),))

    async def set_state(self, key: StorageKey, state: StateType = None) -> None:
        value = state.state if isinstance(state, State) else state
        name = state_key(key)

        def work(conn: Conn) -> None:
            conn.execute(
                "INSERT INTO bot_states (key, chat_id, state, updated_at) VALUES (%s, %s, %s, %s) "
                "ON CONFLICT (key) DO UPDATE SET state = EXCLUDED.state, updated_at = EXCLUDED.updated_at",
                (name, key.chat_id, value, utc_now()))
            if value is None:        # разговор закончен и данных нет — записи незачем жить
                conn.execute("DELETE FROM bot_states WHERE key = %s AND state IS NULL AND data = '{}'::jsonb", (name,))
            self._sweep(conn)

        await self._db.run(work)

    async def get_state(self, key: StorageKey) -> str | None:
        name, cutoff = state_key(key), _cutoff(self._days)

        def work(conn: Conn) -> str | None:
            row = conn.execute("SELECT state FROM bot_states WHERE key = %s AND updated_at >= %s",
                               (name, cutoff)).fetchone()
            return row["state"] if row else None

        return await self._db.run(work)

    async def set_data(self, key: StorageKey, data: Mapping[str, Any]) -> None:
        values = dict(data)
        name = state_key(key)

        def work(conn: Conn) -> None:
            conn.execute(
                "INSERT INTO bot_states (key, chat_id, data, updated_at) VALUES (%s, %s, %s, %s) "
                "ON CONFLICT (key) DO UPDATE SET data = EXCLUDED.data, updated_at = EXCLUDED.updated_at",
                (name, key.chat_id, Jsonb(values), utc_now()))
            if not values:
                conn.execute("DELETE FROM bot_states WHERE key = %s AND state IS NULL AND data = '{}'::jsonb", (name,))
            self._sweep(conn)

        await self._db.run(work)

    async def get_data(self, key: StorageKey) -> dict[str, Any]:
        name, cutoff = state_key(key), _cutoff(self._days)

        def work(conn: Conn) -> dict[str, Any]:
            row = conn.execute("SELECT data FROM bot_states WHERE key = %s AND updated_at >= %s",
                               (name, cutoff)).fetchone()
            return dict(row["data"]) if row else {}

        return await self._db.run(work)

    async def close(self) -> None:
        """Пул соединений общий и закрывается вместе с сервером, не здесь."""


class ChatPrefsMiddleware(BaseMiddleware):
    """Язык и валюта чата — из базы перед обработчиком, в базу после него.

    База недоступна — бот не падает: выбор берётся из памяти или из настроек Telegram, как раньше.
    """

    def __init__(self, prefs: "ChatPrefs") -> None:
        self._prefs = prefs

    async def __call__(self, handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
                       event: TelegramObject, data: dict[str, Any]) -> Any:
        chat = data.get("event_chat")
        if isinstance(chat, Chat):
            try:
                await self._prefs.load(chat.id)
            except Exception:
                log.warning("не удалось прочитать язык и валюту чата из базы", exc_info=True)
        try:
            return await handler(event, data)
        finally:
            try:
                await self._prefs.save()
            except Exception:
                log.warning("не удалось сохранить язык и валюту чата в базу", exc_info=True)
