"""Личные данные: /forget по телефону и номеру чата, срок хранения заявок с сайтов клиентов (app/privacy.py)."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.types import Update

from app.bot import FORGET_CHAT, FORGET_PHONE, ORDER_NUMBER, Notifier, build_dispatcher, forgotten_text
from app.config import Config, ConfigError
from app.db import utc_now
from app.news import NewsStore
from app.privacy import Forgotten, PrivacyStore, _strip_contacts, phone_key, valid_phone
from app.storage import Storage
from app.studio.store import StudioStore
from pgdb import database_for, needs_database
from test_server import FakeTelegram, make_config

BRIEF = {"business": "Bodom Coffee", "niche": "кофейня", "description": "Кофе", "style": "editorial", "colors": "",
         "lang": "ru", "contacts": {"phone": "+998 90 123 45 67", "telegram": "bodom_coffee", "email": ""}}
OLD = "2020-01-01T00:00:00+00:00"


class PhoneAndArgsCase(unittest.TestCase):
    def test_phone_key(self) -> None:
        for raw in ("+998 90 123-45-67", "998901234567", "90 123 45 67", "(90) 123 45 67"):
            self.assertEqual(phone_key(raw), "901234567", raw)
        self.assertEqual(phone_key("+7 912 345 67 89"), "79123456789")    # чужая страна — все цифры
        self.assertEqual(phone_key("²³"), "")                             # не цифры ASCII
        self.assertTrue(valid_phone("+998 90 123 45 67"))
        for bad in ("12", "123456", "1" * 16, "", "абв"):
            self.assertFalse(valid_phone(bad), bad)

    def test_forget_arguments(self) -> None:
        self.assertTrue(FORGET_PHONE.fullmatch("тел +998 (90) 123-45-67"))
        self.assertTrue(FORGET_PHONE.fullmatch("phone 901234567"))
        self.assertTrue(FORGET_CHAT.fullmatch("чат 123456789"))
        self.assertTrue(FORGET_CHAT.fullmatch("Chat -1001234567890"))
        for bad in ("тел ²³⁴⁵⁶⁷⁸", "тел ١٢٣٤٥٦٧", "чат ²", "чат 0", "чат 99999999999999999999", "чат 12; DROP"):
            self.assertFalse(FORGET_PHONE.fullmatch(bad) or FORGET_CHAT.fullmatch(bad), bad)
        for bad in ("²", "١", "99999999999999999999", "тел 901234567"):    # и номер заявки — только цифры ASCII
            self.assertFalse(ORDER_NUMBER.fullmatch(bad), bad)

    def test_strip_contacts(self) -> None:
        raw, changed = _strip_contacts(json.dumps(BRIEF, ensure_ascii=False))
        self.assertTrue(changed)
        data = json.loads(raw)
        self.assertEqual(data["contacts"], {"phone": "", "telegram": "", "email": ""})
        self.assertEqual(data["business"], "Bodom Coffee")                # остальное в брифе на месте
        for same in ("{}", '{"contacts": {"phone": ""}}', '{"contacts": []}', "[1]", "не json"):
            self.assertEqual(_strip_contacts(same), (same, False), same)

    def test_forgotten_text(self) -> None:
        self.assertIn("ничего не нашлось", forgotten_text("телефону", Forgotten()))
        text = forgotten_text("телефону", Forgotten(orders=1, leads=2, projects=1, slugs=["bodom"]))
        self.assertIn("заявок: 1", text)
        self.assertIn("заявок с сайтов клиентов: 2", text)
        self.assertIn("/sites/bodom/", text)                              # опубликованный сайт — убрать руками
        self.assertIn("90 дней", text)                                    # и про резервные копии
        only_building = forgotten_text("номеру чата", Forgotten(building=["cafe"]))
        self.assertIn("повторите команду", only_building)
        self.assertNotIn("— .", only_building)                            # без пустого списка удалённого
        self.assertIn("копятся", forgotten_text("номеру чата", Forgotten(projects=1, chats_cleared=1)))   # форма сайта
        self.assertNotIn("копятся", forgotten_text("номеру чата", Forgotten(projects=1, building=["cafe"])))   # чат остался
        self.assertNotIn("номер чата", forgotten_text("телефону", Forgotten(projects=1, building=["cafe"])))


class LeadRetentionConfigCase(unittest.TestCase):
    def load(self, **env: str) -> Config:
        with mock.patch.dict(os.environ, env, clear=True), mock.patch("app.config.load_env_file"):
            return Config.from_env()

    def test_off_by_default(self) -> None:
        self.assertEqual(self.load().lead_retention_days, 0)              # срок не решён — не удаляем
        self.assertEqual(self.load(LEAD_RETENTION_DAYS="").lead_retention_days, 0)
        self.assertEqual(self.load(LEAD_RETENTION_DAYS="180").lead_retention_days, 180)
        for bad in ("-1", "abc", "4000"):
            with self.assertRaises(ConfigError):
                self.load(LEAD_RETENTION_DAYS=bad)

    def test_env_example_documents_it(self) -> None:
        text = (Path(__file__).resolve().parent.parent / ".env.example").read_text(encoding="utf-8")
        self.assertIn("\nLEAD_RETENTION_DAYS=\n", text.replace("\r\n", "\n"))


@needs_database
class PrivacyCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = await database_for(self)
        self.storage = Storage(self.db)
        await self.storage.init()
        self.studio = StudioStore(self.db)
        self.news = NewsStore(self.db)
        self.privacy = PrivacyStore(self.db)

    async def order(self, client_id: str, phone: str) -> int:
        number, _ = await self.storage.add_order(client_id=client_id, name="Азиз", phone=phone, telegram="", project="Лендинг",
                                                 estimate="", text="ТЗ", brief_json="{}")
        return number

    async def count(self, sql: str, *args) -> int:
        row = await self.db.run(lambda conn: conn.execute(sql, args).fetchone())
        return int(row["n"])

    async def done(self, project_id: int) -> None:
        await self.db.run(lambda conn: conn.execute("UPDATE projects SET status = 'done' WHERE id = %s", (project_id,)))

    async def project_row(self, project_id: int) -> dict:
        return await self.db.run(lambda conn: conn.execute("SELECT * FROM projects WHERE id = %s", (project_id,)).fetchone())

    async def test_forget_by_phone(self) -> None:
        mine = await self.order("order-0001", "+998 90 123-45-67")
        other = await self.order("order-0002", "+998 91 000 00 00")
        project = await self.studio.create_project(BRIEF, "bodom", chat_id=7)
        await self.db.run(lambda conn: conn.execute("UPDATE projects SET version = 1, spec_json = %s WHERE id = %s",
                                                    (json.dumps({"contacts": BRIEF["contacts"]}), project.id)))
        stranger = await self.studio.create_project({**BRIEF, "contacts": {"phone": "+998 93 555 55 55"}}, "other", chat_id=8)
        await self.studio.add_lead(project.id, "Мадина", "901234567", "Хочу столик")
        await self.studio.add_lead(project.id, "Сардор", "+998 93 555 55 55", "Позвоните")

        result = await self.privacy.forget_phone("998901234567")
        self.assertEqual((result.orders, result.leads, result.projects), (1, 1, 1))
        self.assertEqual(result.slugs, ["bodom"])                         # сайт опубликован — контакты в нём ещё видны
        self.assertIsNone(await self.storage.get(mine))
        self.assertIsNotNone(await self.storage.get(other))               # чужой телефон не тронут
        self.assertEqual(await self.count("SELECT COUNT(*) AS n FROM leads WHERE name = 'Сардор'"), 1)
        row = await self.project_row(project.id)
        self.assertEqual(json.loads(row["brief_json"])["contacts"]["phone"], "")
        self.assertEqual(json.loads(row["spec_json"])["contacts"]["telegram"], "")
        self.assertEqual(json.loads(row["brief_json"])["business"], "Bodom Coffee")
        self.assertEqual(row["chat_id"], 7)                               # по телефону чат клиента не трогаем
        self.assertEqual(json.loads((await self.project_row(stranger.id))["brief_json"])["contacts"]["phone"], "+998 93 555 55 55")

        now = utc_now()                                                   # разговор с ботом, где назван телефон
        await self.db.run(lambda conn: conn.execute(
            "INSERT INTO bot_states (key, chat_id, state, data, updated_at) VALUES "
            "('b:1:1', 1, 'Brief:phone', '{\"phone\": \"+998 (90) 123-45-67\"}', %s), "
            "('b:2:2', 2, 'Brief:phone', '{\"phone\": \"+998 91 000 00 00\"}', %s), "
            "('b:3:3', 3, 'Brief:type', '{}', %s), "
            "('u:4:4', 4, 'Order:confirm', '{\"contacts\": {\"phone\": \"901234567\"}}', %s)", (now, now, now, now)))
        running = await self.studio.create_project(BRIEF, "running", chat_id=9)    # в очереди у сборщика
        result = await self.privacy.forget_phone("90 123 45 67")
        self.assertEqual((result.bot_rows, result.projects, result.building), (2, 1, ["running"]))
        self.assertEqual(await self.count("SELECT COUNT(*) AS n FROM bot_states"), 2)
        self.assertEqual(json.loads((await self.project_row(running.id))["brief_json"])["contacts"]["phone"], "")

        again = await self.privacy.forget_phone("+998 90 123 45 67")      # повтор — уже нечего удалять
        self.assertFalse(again.anything)
        with self.assertRaises(ValueError):
            await self.privacy.forget_phone("12")

    async def test_forget_by_chat(self) -> None:
        await self.news.subscribe(555, "Азиз Каримов")
        await self.news.subscribe(556, "Другой")
        now = utc_now()
        await self.db.run(lambda conn: (
            conn.execute("INSERT INTO news (created_at, title, body) VALUES (%s, 'Новость', 'Текст')", (now,)),
            conn.execute("INSERT INTO news_deliveries (news_id, chat_id, ok) VALUES (1, 555, 1), (1, 556, 1)"),
            conn.execute("INSERT INTO bot_states (key, chat_id, state, data, updated_at) "
                         "VALUES ('b:555:555', 555, 'Brief:phone', '{\"phone\": \"+998901234567\"}', %s)", (now,)),
            conn.execute("INSERT INTO chat_prefs (chat_id, lang, updated_at) VALUES (555, 'uz', %s)", (now,))))
        project = await self.studio.create_project(BRIEF, "bodom", chat_id=555)
        building = await self.studio.create_project(BRIEF, "building", chat_id=555)    # в очереди
        other = await self.studio.create_project(BRIEF, "other", chat_id=556)
        await self.done(project.id)

        result = await self.privacy.forget_chat(555)
        self.assertEqual((result.subscribers, result.bot_rows, result.projects), (1, 2, 2))
        self.assertEqual(result.slugs, [])                                # сайты ещё не опубликованы
        self.assertEqual(result.building, ["building"])
        self.assertFalse(await self.news.is_subscribed(555))
        self.assertTrue(await self.news.is_subscribed(556))
        self.assertEqual(await self.count("SELECT COUNT(*) AS n FROM subscribers WHERE chat_id = 555"), 0)
        self.assertEqual(await self.count("SELECT COUNT(*) AS n FROM news_deliveries WHERE chat_id = 555"), 0)
        self.assertEqual(await self.count("SELECT COUNT(*) AS n FROM news_deliveries WHERE chat_id = 556"), 1)
        self.assertEqual(await self.count("SELECT COUNT(*) AS n FROM bot_states WHERE chat_id = 555"), 0)
        self.assertEqual(await self.count("SELECT COUNT(*) AS n FROM chat_prefs WHERE chat_id = 555"), 0)
        row = await self.project_row(project.id)
        self.assertEqual(row["chat_id"], 0)                               # заявки с сайта этому чату больше не уходят
        self.assertEqual(json.loads(row["brief_json"])["contacts"]["phone"], "")
        self.assertEqual((await self.project_row(other.id))["chat_id"], 556)
        row = await self.project_row(building.id)                         # собирается: контакты стёрты, чат — пока нет,
        self.assertEqual(row["chat_id"], 555)                             # иначе уроки клиента одобрились бы сами
        self.assertEqual(json.loads(row["brief_json"])["contacts"]["phone"], "")
        self.assertIn("building", forgotten_text("номеру чата", result))
        await self.done(building.id)
        again = await self.privacy.forget_chat(555)                       # собрался — повтор стирает и чат
        self.assertEqual((again.projects, again.building), (1, []))
        self.assertEqual((await self.project_row(building.id))["chat_id"], 0)
        self.assertFalse((await self.privacy.forget_chat(555)).anything)

    async def test_project_waiting_for_revision_keeps_chat(self) -> None:
        project = await self.studio.create_project(BRIEF, "bodom", chat_id=555)   # готов, но клиент прислал правки
        await self.db.run(lambda conn: conn.execute(
            "UPDATE projects SET status = 'done', pending = 'Поменяйте цвет' WHERE id = %s", (project.id,)))
        result = await self.privacy.forget_chat(555)
        self.assertEqual(result.building, ["bodom"])                      # сборщик возьмёт правки — chat_id = 0 нельзя
        self.assertEqual((await self.project_row(project.id))["chat_id"], 555)

    async def test_lead_retention(self) -> None:
        project = await self.studio.create_project(BRIEF, "bodom")
        await self.studio.add_lead(project.id, "Старый", "901111111", "")
        await self.studio.add_lead(project.id, "Новый", "902222222", "")
        await self.db.run(lambda conn: conn.execute("UPDATE leads SET created_at = %s WHERE name = 'Старый'", (OLD,)))
        off = make_config(self.root, order_retention_days=0)              # по умолчанию срок выключен
        self.assertEqual(off.lead_retention_days, 0)
        self.assertEqual(await Notifier(off, self.storage, None).purge_expired(), 0)
        self.assertEqual(await self.count("SELECT COUNT(*) AS n FROM leads"), 2)
        on = make_config(self.root, order_retention_days=0, lead_retention_days=180)
        self.assertEqual(await Notifier(on, self.storage, None).purge_expired(), 1)
        self.assertEqual(await self.count("SELECT COUNT(*) AS n FROM leads WHERE name = 'Новый'"), 1)
        self.assertEqual(await self.count("SELECT COUNT(*) AS n FROM leads"), 1)

    async def test_forget_command(self) -> None:
        telegram = FakeTelegram()
        base = await telegram.start()
        self.addAsyncCleanup(telegram.close)
        bot = Bot("123456:TEST", session=AiohttpSession(api=TelegramAPIServer.from_base(base)),
                  default=DefaultBotProperties(parse_mode=None))
        self.addAsyncCleanup(bot.session.close)
        dispatcher = build_dispatcher(make_config(self.root), self.storage)
        project = await self.studio.create_project(BRIEF, "bodom", chat_id=555)
        await self.done(project.id)
        await self.studio.add_lead(project.id, "Мадина", "+998 90 123 45 67", "")
        await self.news.subscribe(555, "Азиз")

        def update(update_id: int, chat_id: int, text: str) -> Update:
            return Update.model_validate({"update_id": update_id, "message": {
                "message_id": update_id, "date": 1700000000, "chat": {"id": chat_id, "type": "private"},
                "from": {"id": chat_id, "is_bot": False, "first_name": "Тест"}, "text": text,
                "entities": [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]}})

        before = len(telegram.calls)
        await dispatcher.feed_update(bot, update(1, 555, "/forget чат 555"))     # посторонний — ни ответа, ни удаления
        await dispatcher.feed_update(bot, update(2, 555, "/forget тел 901234567"))
        self.assertEqual(len(telegram.calls), before)
        self.assertTrue(await self.news.is_subscribed(555))

        await dispatcher.feed_update(bot, update(3, 111, "/forget тел +998 90 123-45-67"))
        reply = telegram.calls[-1][1]["text"]
        self.assertIn("заявок с сайтов клиентов: 1", reply)
        self.assertIn("проектов студии обезличено: 1", reply)
        await dispatcher.feed_update(bot, update(4, 111, "/forget чат 555"))
        self.assertIn("подписок на новости: 1", telegram.calls[-1][1]["text"])
        self.assertFalse(await self.news.is_subscribed(555))
        await dispatcher.feed_update(bot, update(5, 111, "/forget чат 555"))
        self.assertIn("ничего не нашлось", telegram.calls[-1][1]["text"])
        for wrong in ("/forget тел 12", "/forget тел ²³⁴⁵⁶⁷⁸⁹", "/forget чат ²", "/forget кто-то"):
            await dispatcher.feed_update(bot, update(6, 111, wrong))
            self.assertIn("/forget тел", telegram.calls[-1][1]["text"], wrong)   # подсказка, а не падение
