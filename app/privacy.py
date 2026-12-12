"""Личные данные вне заявок: удаление по просьбе человека (/forget) и срок хранения заявок с сайтов клиентов.

Заявки студии (orders) удаляет app/storage.py — по номеру и по сроку ORDER_RETENTION_DAYS. Здесь — всё остальное,
где лежат имена, телефоны и номера чатов:

- leads — заявки посетителей сайтов, которые собрала студия (имя, телефон, сообщение): удаляются целиком;
- projects — бриф и спецификация сайта клиента студии: из них стираются контакты («contacts»), у проекта
  стирается номер чата клиента (chat_id = 0, как у проекта из веб-панели), сам проект и сайт остаются.
  Пока проект в работе у сборщика (в очереди, собирается или ждёт правки), номер чата не трогаем: у chat_id = 0
  уроки агентов одобряются сами (app/studio/pipeline.py, trusted_chats), а уроки клиентского проекта ждут
  администратора. Такие проекты попадают в building: сборщик держит бриф в памяти и вернёт контакты — повторить позже;
- subscribers, news_deliveries — подписчик новостей и отметки, кому ушли выпуски: удаляются;
- bot_states, chat_prefs — незаконченный разговор с ботом (там бывают имя и телефон) и выбор языка: удаляются.

Человека находим по телефону (заявки, заявки с сайтов клиентов, контакты в брифах) или по номеру чата
в Telegram (подписчики, проекты, разговор с ботом; по телефону — и разговор, где его назвали). Всё — одной транзакцией: либо удалено всё, либо ничего.

Пока не трогаем: текст правок клиента в projects.pending, messages и tasks (совет агентов цитирует его),
опубликованные версии сайта (studio_sites) и поиск по нику в Telegram.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from app.db import Conn, PgStore

MIN_PHONE_DIGITS = 7          # короче — не телефон: «/forget тел 12» удалил бы чужие заявки
MAX_PHONE_DIGITS = 15         # длиннее номеров не бывает (E.164)
UZ_CODE = "998"

# Телефон в базе — как его набрал человек: «+998 (90) 123-45-67», «90 123 45 67». Сравниваем только цифры,
# а узбекский номер с кодом страны — без кода: так «+998901234567» найдёт и «90 123 45 67».
_SQL_PHONE_KEY = r"regexp_replace(regexp_replace({col}, '[^0-9]', '', 'g'), '^998([0-9]{{9}})$', '\1')"


def phone_key(raw: str) -> str:
    """Ключ для сравнения телефонов: только цифры ASCII, у узбекского номера — без кода 998. Пусто — не телефон."""
    digits = re.sub(r"[^0-9]", "", raw or "")
    if len(digits) == 12 and digits.startswith(UZ_CODE):
        digits = digits[3:]
    return digits


def valid_phone(raw: str) -> bool:
    return MIN_PHONE_DIGITS <= len(re.sub(r"[^0-9]", "", raw or "")) <= MAX_PHONE_DIGITS


@dataclass
class Forgotten:
    """Что удалено или обезличено. slugs — сайты, где контакты ещё видны в уже опубликованной версии."""
    orders: int = 0
    leads: int = 0
    projects: int = 0
    subscribers: int = 0
    bot_rows: int = 0
    slugs: list[str] = field(default_factory=list)
    chats_cleared: int = 0                                # у скольких проектов стёрт номер чата клиента
    building: list[str] = field(default_factory=list)    # проект ещё собирается: номер чата остался, повторить позже

    @property
    def anything(self) -> bool:
        return bool(self.orders or self.leads or self.projects or self.subscribers or self.bot_rows or self.building)


def _strip_contacts(raw: str) -> tuple[str, bool]:
    """Бриф или спецификация без контактов. (json, были ли контакты)."""
    try:
        data: Any = json.loads(raw)
    except ValueError:
        return raw, False
    contacts = data.get("contacts") if isinstance(data, dict) else None
    if not isinstance(contacts, dict) or not any(contacts.values()):
        return raw, False
    data["contacts"] = {key: "" for key in contacts}
    return json.dumps(data, ensure_ascii=False), True


BUILDING = ("queued", "running")
_PROJECT_COLUMNS = "id, slug, chat_id, status, pending, version, brief_json, spec_json"


def _building(row: dict[str, Any]) -> bool:
    """Проект в работе у сборщика: в очереди, собирается или готов, но ждут правки (их берёт next_job).
    Сборщик держит бриф в памяти и после сборки снова запишет контакты в спецификацию и сайт."""
    return row["status"] in BUILDING or (row["status"] == "done" and bool(row["pending"]))


def _anonymize_projects(conn: Conn, rows: list[dict[str, Any]], result: Forgotten, *, drop_chat: bool) -> None:
    for row in rows:
        brief, brief_changed = _strip_contacts(row["brief_json"])
        spec, spec_changed = _strip_contacts(row["spec_json"])
        building = _building(row)
        clear_chat = drop_chat and bool(row["chat_id"]) and not building
        if building and (brief_changed or spec_changed or (drop_chat and row["chat_id"])):
            result.building.append(row["slug"])
        if not (brief_changed or spec_changed or clear_chat):
            continue
        conn.execute("UPDATE projects SET brief_json = %s, spec_json = %s, chat_id = CASE WHEN %s THEN 0 ELSE chat_id END "
                     "WHERE id = %s", (brief, spec, clear_chat, row["id"]))
        result.projects += 1
        result.chats_cleared += int(clear_chat)
        if row["version"] and (brief_changed or spec_changed):
            result.slugs.append(row["slug"])


class PrivacyStore(PgStore):
    async def forget_phone(self, raw: str) -> Forgotten:
        """Всё, что найдено по телефону: заявки студии, заявки с сайтов клиентов, контакты в брифах проектов."""
        key = phone_key(raw)
        if not valid_phone(raw):
            raise ValueError("не похоже на телефон")

        def work(conn: Conn) -> Forgotten:
            result = Forgotten()
            result.orders = conn.execute(
                f"DELETE FROM orders WHERE {_SQL_PHONE_KEY.format(col='phone')} = %s", (key,)).rowcount
            result.leads = conn.execute(
                f"DELETE FROM leads WHERE {_SQL_PHONE_KEY.format(col='phone')} = %s", (key,)).rowcount
            # Незаконченный разговор с ботом (конструктор ТЗ), где человек уже назвал этот телефон
            # (конструктор ТЗ — data.phone, заказ сайта в студии — data.contacts.phone)
            brief_state = _SQL_PHONE_KEY.format(col="coalesce(data->>'phone', '')")
            order_state = _SQL_PHONE_KEY.format(col="coalesce(data #>> '{contacts,phone}', '')")
            result.bot_rows = conn.execute(f"DELETE FROM bot_states WHERE {brief_state} = %s OR {order_state} = %s",
                                           (key, key)).rowcount
            # Ключ «phone» есть почти в каждом брифе (часто пустой): отбираем по нему в SQL, блокируем только найденные.
            # FOR NO KEY UPDATE — ключ не меняется, поэтому вставка leads с машины сайта не ждёт.
            # IS JSON OBJECT (PostgreSQL 16+): одна испорченная строка не роняет весь /forget
            brief_phone = _SQL_PHONE_KEY.format(
                col="coalesce(CASE WHEN brief_json IS JSON OBJECT THEN brief_json::jsonb #>> '{contacts,phone}' END, '')")
            spec_phone = _SQL_PHONE_KEY.format(
                col="coalesce(CASE WHEN spec_json IS JSON OBJECT THEN spec_json::jsonb #>> '{contacts,phone}' END, '')")
            rows = conn.execute(f"SELECT {_PROJECT_COLUMNS} FROM projects WHERE {brief_phone} = %s OR {spec_phone} = %s "
                                "ORDER BY id FOR NO KEY UPDATE", (key, key)).fetchall()
            _anonymize_projects(conn, rows, result, drop_chat=False)
            return result
        return await self._run(work)

    async def forget_chat(self, chat_id: int) -> Forgotten:
        """Всё, что найдено по номеру чата: подписка на новости, проекты студии, разговор с ботом и выбор языка."""
        def work(conn: Conn) -> Forgotten:
            result = Forgotten()
            result.subscribers = conn.execute("DELETE FROM subscribers WHERE chat_id = %s", (chat_id,)).rowcount
            conn.execute("DELETE FROM news_deliveries WHERE chat_id = %s", (chat_id,))
            result.bot_rows = (conn.execute("DELETE FROM bot_states WHERE chat_id = %s", (chat_id,)).rowcount
                               + conn.execute("DELETE FROM chat_prefs WHERE chat_id = %s", (chat_id,)).rowcount)
            rows = conn.execute(f"SELECT {_PROJECT_COLUMNS} FROM projects WHERE chat_id = %s ORDER BY id FOR NO KEY UPDATE",
                                (chat_id,)).fetchall()
            _anonymize_projects(conn, rows, result, drop_chat=True)
            return result
        return await self._run(work)

    async def purge_leads_older(self, cutoff: str) -> int:
        """Удаляет заявки с сайтов клиентов, полученные раньше cutoff (UTC, ISO — как created_at). Возвращает число."""
        return await self._run(lambda conn: conn.execute("DELETE FROM leads WHERE created_at < %s", (cutoff,)).rowcount)
