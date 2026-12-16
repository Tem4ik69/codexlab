"""Проверки сервера. Запуск: python -m unittest discover -s tests -v
Telegram здесь подменён локальной заглушкой: настоящие сообщения никому не уходят."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import quote

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.types import Update
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from app.bot import Notifier, build_dispatcher, order_header, stats_text
from app.config import Config, ConfigError
from app.health import Health
from app.storage import Storage
from app import web as web_module
from app.web import RateLimiter, _auth_key, client_ip, create_app, today
from app.site_content import SiteStore
from pgdb import database_for, needs_database

PASSWORD = "очень-длинный-пароль-123"
PAGE = '<!doctype html><html><body><script type="application/json" id="site-data">{}</script><script id="site-js"></script></body></html>'


def make_config(root: Path, **over) -> Config:
    base = dict(bot_token="", admin_chat_ids=(111,), admin_password=PASSWORD, host="127.0.0.1", port=0,
                site_dir=root / "site", data_dir=root / "data", trust_proxy=False)
    base.update(over)
    return Config(**base)


def order_body(client_id="order-0001", **brief):
    data = {"type": "landing", "name": "Азиз", "phone": "+998 90 123 45 67", "tg": ""}
    data.update(brief)
    return {"id": client_id, "brief": data, "text": "ТЕХНИЧЕСКОЕ ЗАДАНИЕ\n1. Цель",
            "estimate": {"lo": 3, "hi": 9, "wl": 1, "wh": 2}}


def no_delay(case: unittest.TestCase) -> None:
    """Неверный пароль отвечает с задержкой; в проверках она не нужна. Снимается по окончании проверки."""
    patcher = mock.patch("app.web.AUTH_DELAY_STEP", 0.0)
    patcher.start()
    case.addCleanup(patcher.stop)


class FakeTelegram:
    """Локальная заглушка Telegram Bot API: запоминает вызовы, может «падать»."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.fail = False
        self.code = 500          # чем «падает»: 500 — сбой Telegram, 400 — отказ из-за чата
        self.server: TestServer | None = None

    async def start(self) -> str:
        async def handle(request: web.Request) -> web.Response:
            method = request.match_info["method"]
            if request.content_type.startswith("multipart/"):
                form = await request.post()
                fields = {k: (v if isinstance(v, str) else f"<file {v.filename}>") for k, v in form.items()}
            else:
                fields = dict(await request.post())
            self.calls.append((method, fields))
            if self.fail:
                return web.json_response({"ok": False, "error_code": self.code, "description": "Fake error"}, status=self.code)
            if method == "answerCallbackQuery":
                return web.json_response({"ok": True, "result": True})
            chat = {"id": int(fields.get("chat_id", 0)), "type": "private"}
            return web.json_response({"ok": True, "result": {"message_id": len(self.calls), "date": 1700000000, "chat": chat}})
        app = web.Application()
        app.router.add_post("/bot{token}/{method}", handle)
        self.server = TestServer(app)
        await self.server.start_server()
        return str(self.server.make_url("")).rstrip("/")

    async def close(self) -> None:
        if self.server:
            await self.server.close()


@needs_database
class ServerCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "site").mkdir()
        (self.root / "site" / "index.html").write_text(PAGE, encoding="utf-8")
        self.cfg = make_config(self.root)
        no_delay(self)
        self.storage = Storage(await database_for(self))
        await self.storage.init()
        self.woken = 0
        self.client = await self._client(self.cfg)

    async def _client(self, cfg: Config) -> TestClient:
        def wake() -> None:
            self.woken += 1
        client = TestClient(TestServer(create_app(cfg, self.storage, wake)))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        return client

    async def asyncTearDown(self) -> None:
        self.tmp.cleanup()

    # ---------- сайт и состояние ----------
    async def test_index_and_health(self) -> None:
        response = await self.client.get("/")
        self.assertEqual(response.status, 200)
        self.assertIn("site-js", await response.text())
        self.assertIn("frame-ancestors 'none'", response.headers["Content-Security-Policy"])
        self.assertIn("frame-src https://www.google.com https://maps.google.com;", response.headers["Content-Security-Policy"])   # карта на «О нас»
        health = await (await self.client.get("/api/health")).json()                # изнутри (127.0.0.1) — подробно
        self.assertEqual(health, {"app": "codexlab-site", "ok": True, "role": "all", "publish": True, "bot": False, "site": "git"})
        for proxied in ({"X-Forwarded-For": "203.0.113.5"}, {"X-Forwarded-For": "127.0.0.1"}, {"Forwarded": "for=10.0.0.1"}):
            with self.subTest(headers=proxied):                                      # через Caddy — только «жив»
                outside = await (await self.client.get("/api/health", headers=proxied)).json()
                self.assertEqual(outside, {"app": "codexlab-site", "ok": True})

    async def test_site_csp_allows_only_own_scripts(self) -> None:
        boot, code = "document.documentElement.dataset.x='1'", "(() => { window.ok = 1 })()"
        page = ('<!doctype html><html><head><script>' + boot + '</script></head><body>'
                '<script type="application/ld+json">{"a":1}</script>'
                '<script type="application/json" id="site-data">{}</script>'
                '<script id="site-js">' + code + '</script></body></html>')
        self.cfg.index_file.write_text(page, encoding="utf-8")
        response = await self.client.get("/")
        csp = response.headers["Content-Security-Policy"]
        script_src = csp.split("script-src")[1].split(";")[0]
        self.assertNotIn("unsafe-inline", script_src)                     # подставленный в страницу код не выполнится
        sha = lambda text: "'sha256-" + base64.b64encode(hashlib.sha256(text.encode()).digest()).decode() + "'"
        self.assertIn(sha(boot), script_src)                              # а свои скрипты страницы — разрешены по хешу
        self.assertIn(sha(code), script_src)
        self.assertNotIn(sha('{"a":1}'), script_src)                      # JSON-блоки не исполняются, хеш им не нужен
        for path in ("/examples", "/about?lang=uz", "/brief?lang=en"):
            other = await self.client.get(path)
            self.assertNotIn("unsafe-inline", other.headers["Content-Security-Policy"].split("style-src")[0])
        missing = await self.client.get("/api/nope")                      # остальные ответы — без встроенных скриптов вовсе
        self.assertNotIn("unsafe-inline", missing.headers["Content-Security-Policy"].split("style-src")[0])

    async def test_brand_files(self) -> None:
        brand = self.root / "site" / "brand"
        brand.mkdir()
        (brand / "og.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        (brand / "favicon.ico").write_bytes(b"\x00\x00\x01\x00")
        (brand / "notes.txt").write_text("личное", encoding="utf-8")
        response = await self.client.get("/brand/og.png")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers["Content-Type"], "image/png")
        self.assertIn("max-age", response.headers["Cache-Control"])
        self.assertIn("nosniff", response.headers["X-Content-Type-Options"])
        self.assertEqual((await self.client.get("/favicon.ico")).status, 200)
        for path in ["/brand/notes.txt", "/brand/missing.png", "/brand/..%2Findex.html", "/brand/%2E%2E%2Fsite%2Findex.html", "/brand/"]:
            self.assertEqual((await self.client.get(path)).status, 404, path)

    async def test_unknown_path_is_404_and_no_file_leak(self) -> None:
        for path in ["/data/orders.sqlite3", "/../.env", "/.env", "/site/backups/"]:
            self.assertEqual((await self.client.get(path)).status, 404, path)

    # ---------- заявки ----------
    async def test_order_saved_and_duplicate_ignored(self) -> None:
        first = await self.client.post("/api/order", json=order_body())
        self.assertEqual(first.status, 200)
        self.assertEqual(await first.json(), {"ok": True, "number": 1})
        again = await self.client.post("/api/order", json=order_body())           # тот же номер заявки с сайта
        self.assertEqual((await again.json())["number"], 1)
        other = await self.client.post("/api/order", json=order_body("order-0002", name="Дильноза", phone="", tg="@dilnoza_uz"))
        self.assertEqual((await other.json())["number"], 2)
        orders = await self.storage.last()
        self.assertEqual([o.number for o in orders], [2, 1])
        self.assertEqual(orders[0].telegram, "dilnoza_uz")
        self.assertEqual(orders[1].estimate, "3–9 млн сум, 1–2 нед.")
        self.assertEqual(self.woken, 2)                                            # дубль бота не будил

    async def test_order_validation(self) -> None:
        cases = {
            "нет контакта": order_body(phone="", tg=""),
            "короткий телефон": order_body(phone="12345", tg=""),
            "нет имени": order_body(name="  "),
            "плохой номер заявки": order_body("x"),
        }
        for label, body in cases.items():
            self.assertEqual((await self.client.post("/api/order", json=body)).status, 400, label)
        empty_text = order_body(); empty_text["text"] = "   "
        self.assertEqual((await self.client.post("/api/order", json=empty_text)).status, 400)
        self.assertEqual((await self.client.post("/api/order", data="не json", headers={"Content-Type": "application/json"})).status, 400)
        self.assertEqual((await self.client.post("/api/order", json=["список"])).status, 400)
        huge = order_body(); huge["text"] = "я" * 40_000
        self.assertEqual((await self.client.post("/api/order", json=huge)).status, 413)
        self.assertEqual(await self.storage.last(), [])

    async def test_order_rate_limit(self) -> None:
        for i in range(5):
            self.assertEqual((await self.client.post("/api/order", json=order_body(f"order-10{i:02d}"))).status, 200)
        self.assertEqual((await self.client.post("/api/order", json=order_body("order-1099"))).status, 429)

    # ---------- публикация ----------
    async def test_publish_requires_password(self) -> None:
        new_page = PAGE.replace("{}", '{"v":2}')
        bearer = lambda p: {"Authorization": "Bearer " + __import__("urllib.parse").parse.quote(p)}
        self.assertEqual((await self.client.post("/api/publish", data=new_page)).status, 401)
        self.assertEqual((await self.client.post("/api/publish", data=new_page, headers=bearer("не тот пароль"))).status, 401)
        self.assertEqual((await self.client.post("/api/publish", data="<p>не сайт</p>", headers=bearer(PASSWORD))).status, 400)
        ok = await self.client.post("/api/publish", data=new_page.encode("utf-8"), headers=bearer(PASSWORD))
        self.assertEqual(ok.status, 200)
        self.assertEqual(await (await self.client.get("/")).text(), new_page)       # посетитель видит опубликованное
        self.assertEqual(self.cfg.index_file.read_text(encoding="utf-8"), PAGE)     # файл из git не тронут: его меняют релизы
        self.assertEqual(len(await SiteStore(self.storage.db).history()), 1)        # публикация — в базе

    async def test_publish_bruteforce_is_blocked(self) -> None:
        for _ in range(5):
            self.assertEqual((await self.client.post("/api/publish", data=PAGE, headers={"Authorization": "Bearer x"})).status, 401)
        blocked = await self.client.post("/api/publish", data=PAGE, headers={"Authorization": "Bearer " + PASSWORD})
        self.assertEqual(blocked.status, 429)
        self.assertEqual(await SiteStore(self.storage.db).history(), [])            # ничего не опубликовано

    async def test_publish_disabled_without_password(self) -> None:
        client = await self._client(make_config(self.root, admin_password=""))
        self.assertEqual((await client.post("/api/publish", data=PAGE, headers={"Authorization": "Bearer "})).status, 403)

    def test_client_ip_trusts_only_local_proxy(self) -> None:
        request = lambda remote, forwarded="": SimpleNamespace(remote=remote, headers={"X-Forwarded-For": forwarded} if forwarded else {})
        self.assertEqual(client_ip(request("127.0.0.1", "1.1.1.1, 5.6.7.8"), True), "5.6.7.8")   # последний адрес дописал наш прокси
        self.assertEqual(client_ip(request("203.0.113.9", "5.6.7.8"), True), "203.0.113.9")      # напрямую извне — заголовку не верим
        self.assertEqual(client_ip(request("127.0.0.1", "5.6.7.8"), False), "127.0.0.1")
        # IPv6 — одна сеть /64 на клиента: перебор адресов внутри неё лимиты не обходит
        self.assertEqual(client_ip(request("2001:db8:1:2::1"), True), client_ip(request("2001:db8:1:2:ffff::9"), True))
        self.assertNotEqual(client_ip(request("2001:db8:1:2::1"), True), client_ip(request("2001:db8:1:3::1"), True))
        self.assertEqual(client_ip(request("::ffff:5.6.7.8"), True), "5.6.7.8")

    def test_trust_proxy_setting(self) -> None:
        def load(**env: str) -> Config:
            with mock.patch.dict(os.environ, env, clear=True), mock.patch("app.config.load_env_file"):
                return Config.from_env()
        self.assertTrue(load().trust_proxy)                              # по умолчанию — за Caddy
        self.assertTrue(load(TRUST_PROXY="1").trust_proxy)
        self.assertFalse(load(TRUST_PROXY="0").trust_proxy)
        self.assertFalse(hasattr(load(), "cloud_proxy"))                 # режима облачной платформы (Render) больше нет

    def test_rate_limiter_window(self) -> None:
        now = [0.0]
        limiter = RateLimiter(limit=2, window=10, clock=lambda: now[0])
        limiter.hit("a"); limiter.hit("a")
        self.assertTrue(limiter.blocked("a"))
        self.assertFalse(limiter.blocked("b"))
        now[0] = 10.1
        self.assertFalse(limiter.blocked("a"))                                      # окно прошло

    # ---------- Telegram ----------
    async def _bot(self, telegram: FakeTelegram) -> Bot:
        base = await telegram.start()
        self.addAsyncCleanup(telegram.close)
        bot = Bot("123456:TEST", session=AiohttpSession(api=TelegramAPIServer.from_base(base)),
                  default=DefaultBotProperties(parse_mode=None))
        self.addAsyncCleanup(bot.session.close)
        return bot

    async def test_old_orders_are_purged(self) -> None:
        await self.client.post("/api/order", json=order_body("order-old1"))
        await self.client.post("/api/order", json=order_body("order-new1"))
        db = await database_for(self)                                                # первая заявка — давняя
        await db.run(lambda conn: conn.execute("UPDATE orders SET created_at = '2020-01-01T00:00:00+00:00' WHERE number = 1"))
        self.assertEqual(await Notifier(make_config(self.root, order_retention_days=0), self.storage, None).purge_expired(), 0)
        self.assertIsNotNone(await self.storage.get(1))                              # срок 0 — ничего не удаляем
        self.assertEqual(await Notifier(self.cfg, self.storage, None).purge_expired(), 1)
        self.assertIsNone(await self.storage.get(1))                                 # старая удалена
        self.assertIsNotNone(await self.storage.get(2))                              # свежая на месте

    async def test_notifier_delivers_and_retries(self) -> None:
        telegram = FakeTelegram()
        bot = await self._bot(telegram)
        cfg = make_config(self.root, admin_chat_ids=(111, 222))
        notifier = Notifier(cfg, self.storage, bot)
        await self.client.post("/api/order", json=order_body())

        telegram.fail = True                                                         # Telegram недоступен (500)
        self.assertEqual(await notifier.deliver_pending(), 0)
        self.assertFalse((await self.storage.get(1)).delivered)                      # заявка не потеряна
        self.assertEqual((await self.storage.get(1)).attempts, 0)                    # сбой Telegram — не попытка

        telegram.fail = False
        telegram.calls.clear()
        self.assertEqual(await notifier.deliver_pending(), 1)
        self.assertTrue((await self.storage.get(1)).delivered)
        self.assertEqual([(m, f["chat_id"]) for m, f in telegram.calls], [("sendMessage", "111"), ("sendMessage", "222")])
        text = telegram.calls[0][1]["text"]
        self.assertIn("Новая заявка № 1", text)
        self.assertIn("Телефон: +998 90 123 45 67", text)
        self.assertIn("ТЕХНИЧЕСКОЕ ЗАДАНИЕ", text)
        self.assertNotIn("parse_mode", telegram.calls[0][1])                         # текст клиента не разбирается как разметка

        telegram.calls.clear()
        self.assertEqual(await notifier.deliver_pending(), 0)                        # повторно не шлём
        self.assertEqual(telegram.calls, [])

    async def test_health_shows_background_tasks(self) -> None:
        tasks = Health()
        stop = asyncio.Event()
        tasks.watch("orders", stop.wait())
        client = TestClient(TestServer(create_app(self.cfg, self.storage, lambda: None, tasks=tasks)))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        self.assertEqual((await (await client.get("/api/health")).json())["tasks"], {"orders": "ok"})
        stop.set()
        await asyncio.sleep(0)
        self.assertEqual((await (await client.get("/api/health")).json())["tasks"], {"orders": "down"})

    async def test_telegram_outage_never_exhausts_attempts(self) -> None:
        telegram = FakeTelegram()
        notifier = Notifier(make_config(self.root, admin_chat_ids=(111, 222)), self.storage, await self._bot(telegram))
        await self.client.post("/api/order", json=order_body("order-0001"))
        await self.client.post("/api/order", json=order_body("order-0002"))
        telegram.fail = True
        for _ in range(40):                                                          # больше MAX_ATTEMPTS проходов
            self.assertEqual(await notifier.deliver_pending(), 0)
        self.assertEqual([(await self.storage.get(n)).attempts for n in (1, 2)], [0, 0])
        self.assertEqual(len(telegram.calls), 40 * 2)                                # сбой прерывает проход: вторую не трогали
        telegram.fail = False
        self.assertEqual(await notifier.deliver_pending(), 2)                        # связь вернулась — дошли обе

    async def test_chat_refusal_counts_and_waits_longer(self) -> None:
        telegram = FakeTelegram()
        notifier = Notifier(self.cfg, self.storage, await self._bot(telegram))
        now = [1000.0]
        notifier.clock = lambda: now[0]
        await self.client.post("/api/order", json=order_body())
        telegram.fail, telegram.code = True, 400                                     # чат отказал — это попытка
        await notifier.deliver_pending()
        self.assertEqual((await self.storage.get(1)).attempts, 1)
        telegram.calls.clear()
        now[0] += 30                                                                 # пауза после первой неудачи — минута
        await notifier.deliver_pending()
        self.assertEqual(telegram.calls, [])
        now[0] += 31
        await notifier.deliver_pending()
        self.assertEqual((await self.storage.get(1)).attempts, 2)
        now[0] += 61                                                                 # после второй — уже две минуты
        telegram.calls.clear()
        await notifier.deliver_pending()
        self.assertEqual(telegram.calls, [])
        self.assertEqual([notifier._backoff(n) for n in (1, 2, 3, 7, 30)], [60, 120, 240, 3600, 3600])

    async def test_resend_returns_order_to_delivery(self) -> None:
        telegram = FakeTelegram()
        bot = await self._bot(telegram)
        notifier = Notifier(self.cfg, self.storage, bot)
        dispatcher = build_dispatcher(self.cfg, self.storage, notifier=notifier)
        await self.client.post("/api/order", json=order_body())
        db = await database_for(self)
        await db.run(lambda conn: conn.execute("UPDATE orders SET attempts = 30"))  # попытки кончились
        self.assertEqual(await notifier.deliver_pending(), 0)

        def message(update_id: int, chat_id: int, text: str) -> Update:
            return Update.model_validate({"update_id": update_id, "message": {
                "message_id": update_id, "date": 1700000000, "chat": {"id": chat_id, "type": "private"},
                "from": {"id": chat_id, "is_bot": False, "first_name": "Тест"}, "text": text,
                "entities": [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]}})

        def press(update_id: int, chat_id: int, data: str) -> Update:
            return Update.model_validate({"update_id": update_id, "callback_query": {
                "id": str(update_id), "chat_instance": "1", "data": data,
                "from": {"id": chat_id, "is_bot": False, "first_name": "Тест"},
                "message": {"message_id": 1, "date": 1700000000, "chat": {"id": chat_id, "type": "private"}, "text": "…"}}})

        await dispatcher.feed_update(bot, message(1, 111, "/last"))
        self.assertIn("resend:1", telegram.calls[-1][1]["reply_markup"])            # кнопка «Переотправить № 1»
        await dispatcher.feed_update(bot, press(2, 555, "resend:1"))                # посторонний — ничего не меняет
        self.assertEqual((await self.storage.get(1)).attempts, 30)
        await dispatcher.feed_update(bot, press(3, 111, "resend:1"))
        self.assertIn("снова в очереди", telegram.calls[-1][1]["text"])
        self.assertEqual((await self.storage.get(1)).attempts, 0)
        self.assertEqual(await notifier.deliver_pending(), 1)
        await dispatcher.feed_update(bot, message(4, 111, "/resend 1"))             # доставленную — не повторяем
        self.assertIn("уже доставлена", telegram.calls[-1][1]["text"])
        await dispatcher.feed_update(bot, message(5, 111, "/resend ²"))
        self.assertIn("/resend 12", telegram.calls[-1][1]["text"])

    async def test_bot_error_gets_a_reply(self) -> None:
        telegram = FakeTelegram()
        bot = await self._bot(telegram)
        dispatcher = build_dispatcher(self.cfg, self.storage)
        update = Update.model_validate({"update_id": 1, "message": {
            "message_id": 1, "date": 1700000000, "chat": {"id": 111, "type": "private"},
            "from": {"id": 111, "is_bot": False, "first_name": "Тест", "language_code": "uz"}, "text": "/last",
            "entities": [{"type": "bot_command", "offset": 0, "length": 5}]}})
        with mock.patch.object(Storage, "last", side_effect=RuntimeError("база недоступна")), \
                self.assertLogs("site.bot", "ERROR"):
            await dispatcher.feed_update(bot, update)
        self.assertEqual(telegram.calls[-1][1]["text"], "Nimadir xato ketdi. Keyinroq urinib ko‘ring.")

    async def test_long_brief_goes_as_file(self) -> None:
        telegram = FakeTelegram()
        bot = await self._bot(telegram)
        notifier = Notifier(self.cfg, self.storage, bot)
        body = order_body(); body["text"] = "Строка технического задания.\n" * 300    # ~8700 знаков
        await self.client.post("/api/order", json=body)
        self.assertEqual(await notifier.deliver_pending(), 1)
        self.assertEqual([m for m, _ in telegram.calls], ["sendMessage", "sendDocument"])
        self.assertIn("<file TZ-1.txt>", telegram.calls[1][1].values())             # ТЗ приложено файлом

    async def test_bot_commands(self) -> None:
        telegram = FakeTelegram()
        bot = await self._bot(telegram)
        dispatcher = build_dispatcher(self.cfg, self.storage)
        await self.client.post("/api/order", json=order_body())

        def update(update_id: int, chat_id: int, text: str) -> Update:
            return Update.model_validate({"update_id": update_id, "message": {
                "message_id": update_id, "date": 1700000000, "chat": {"id": chat_id, "type": "private"},
                "from": {"id": chat_id, "is_bot": False, "first_name": "Тест"}, "text": text,
                "entities": [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]}})

        await dispatcher.feed_update(bot, update(1, 555, "/start"))                  # посторонний узнаёт номер чата
        self.assertIn("Номер этого чата: 555", telegram.calls[-1][1]["text"])
        before = len(telegram.calls)
        await dispatcher.feed_update(bot, update(2, 555, "/last"))                   # но заявок не видит
        await dispatcher.feed_update(bot, update(3, 555, "/forget 1"))
        self.assertEqual(len(telegram.calls), before)
        self.assertIsNotNone(await self.storage.get(1))

        await dispatcher.feed_update(bot, update(4, 111, "/last"))                   # администратор видит
        self.assertIn("№ 1 (не доставлена)", telegram.calls[-1][1]["text"])
        self.assertIn("Азиз", telegram.calls[-1][1]["text"])
        await dispatcher.feed_update(bot, update(5, 111, "/forget"))
        self.assertIn("/forget 12", telegram.calls[-1][1]["text"])
        for wrong in ("/forget ²", "/forget 99999999999999999999", "/forget ١"):     # не цифры ASCII и не число базы
            await dispatcher.feed_update(bot, update(7, 111, wrong))
            self.assertIn("/forget 12", telegram.calls[-1][1]["text"], wrong)
        await dispatcher.feed_update(bot, update(6, 111, "/forget 1"))
        self.assertIn("удалена", telegram.calls[-1][1]["text"])
        self.assertIsNone(await self.storage.get(1))

    async def test_funnel_events_are_counted_without_personal_data(self) -> None:
        for name in ("visit", "visit", "visit", "brief_start", "brief_done"):
            self.assertEqual((await self.client.post("/api/event", json={"name": name})).status, 200)
        # заявку считает сервер: прислать «order» с сайта нельзя, как и выдуманное событие
        for bad in ({"name": "order"}, {"name": "hack"}, {"name": 5}, ["visit"], {}):
            self.assertEqual((await self.client.post("/api/event", json=bad)).status, 400, bad)
        self.assertEqual((await self.client.post("/api/event", data="не json")).status, 400)
        await self.client.post("/api/order", json=order_body())
        await self.client.post("/api/order", json=order_body())                      # дубль заявки счётчик не увеличивает
        totals = await self.storage.totals(today())
        self.assertEqual(totals, {"visit": 3, "brief_start": 1, "brief_done": 1, "order": 1})
        db = await database_for(self)
        columns = await db.run(lambda conn: [row["column_name"] for row in conn.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'events' ORDER BY ordinal_position")])
        self.assertEqual(columns, ["day", "name", "count"])                           # в таблице только день, шаг и число

    async def test_funnel_event_rate_limit(self) -> None:
        for _ in range(30):
            self.assertEqual((await self.client.post("/api/event", json={"name": "visit"})).status, 200)
        self.assertEqual((await self.client.post("/api/event", json={"name": "visit"})).status, 429)
        self.assertEqual((await self.storage.totals(today()))["visit"], 30)

    async def test_stats_command(self) -> None:
        telegram = FakeTelegram()
        bot = await self._bot(telegram)
        dispatcher = build_dispatcher(self.cfg, self.storage)
        for _ in range(40):
            await self.storage.bump("visit", today())
        for _ in range(4):
            await self.storage.bump("brief_done", today())
        await self.storage.bump("order", today())
        await self.storage.bump("visit", "2020-01-01")                                # старые дни в сводку не попадают

        def update(update_id: int, chat_id: int, text: str) -> Update:
            return Update.model_validate({"update_id": update_id, "message": {
                "message_id": update_id, "date": 1700000000, "chat": {"id": chat_id, "type": "private"},
                "from": {"id": chat_id, "is_bot": False, "first_name": "Тест"}, "text": text,
                "entities": [{"type": "bot_command", "offset": 0, "length": len(text)}]}})

        before = len(telegram.calls)
        await dispatcher.feed_update(bot, update(1, 555, "/stats"))                   # посторонний сводку не получает
        self.assertEqual(len(telegram.calls), before)
        await dispatcher.feed_update(bot, update(2, 111, "/stats"))
        text = telegram.calls[-1][1]["text"]
        self.assertIn("Открыли сайт: 40 / 40", text)
        self.assertIn("Собрали ТЗ: 4 / 4", text)
        self.assertIn("дошли 10% посетителей", text)
        self.assertIn("отправили 25% собравших ТЗ", text)
        self.assertIn("—", stats_text({}, {}))                                        # пустая статистика не делит на ноль

    async def test_header_has_tashkent_time(self) -> None:
        await self.client.post("/api/order", json=order_body())
        header = order_header(await self.storage.get(1))
        self.assertIn("(Ташкент)", header)
        self.assertIn("Ориентир: 3–9 млн сум, 1–2 нед.", header)


@needs_database
class AdminAccessCase(unittest.IsolatedAsyncioTestCase):
    """Права в боте проверяются у человека, а уведомления об админских действиях доходят до чатов."""

    GROUP = -100500
    ADMIN = 111
    MEMBER = 555

    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "site").mkdir()
        (self.root / "site" / "index.html").write_text(PAGE, encoding="utf-8")
        self.cfg = make_config(self.root, admin_chat_ids=(self.GROUP,), admin_user_ids=(self.ADMIN,), trust_proxy=True)
        no_delay(self)
        self.storage = Storage(await database_for(self))
        await self.storage.init()
        self.alerts: list[str] = []
        self.client = TestClient(TestServer(create_app(self.cfg, self.storage, lambda: None, on_admin_action=self.alerts.append)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.telegram = FakeTelegram()
        url = await self.telegram.start()
        self.addAsyncCleanup(self.telegram.close)
        self.bot = Bot("123456:TEST", default=DefaultBotProperties(parse_mode=None), session=AiohttpSession(api=TelegramAPIServer.from_base(url)))
        self.addAsyncCleanup(self.bot.session.close)

    async def asyncTearDown(self) -> None:
        self.tmp.cleanup()

    @staticmethod
    def update(update_id: int, chat_id: int, user_id: int, text: str) -> Update:
        chat_type = "private" if chat_id > 0 else "supergroup"
        return Update.model_validate({"update_id": update_id, "message": {
            "message_id": update_id, "date": 1700000000, "chat": {"id": chat_id, "type": chat_type},
            "from": {"id": user_id, "is_bot": False, "first_name": "Тест"}, "text": text,
            "entities": [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]}})

    def test_who_is_admin(self) -> None:
        cfg = self.cfg
        self.assertTrue(cfg.is_admin(self.GROUP, self.ADMIN))             # администратор в служебной группе
        self.assertTrue(cfg.is_admin(self.ADMIN, self.ADMIN))             # и в личном чате с ботом
        self.assertFalse(cfg.is_admin(self.GROUP, self.MEMBER))           # участник группы — нет
        self.assertFalse(cfg.is_admin(self.MEMBER, self.MEMBER))          # посторонний в личке — нет
        self.assertFalse(cfg.is_admin(-999, self.ADMIN))                  # в чужой группе заявки не показываем
        self.assertFalse(cfg.is_admin(self.GROUP, None))                  # сообщение без автора
        old_style = make_config(self.root, admin_chat_ids=(111, -5))      # настройка без ADMIN_USER_IDS
        self.assertTrue(old_style.is_admin(111, 111))                     # личный чат работает как раньше
        self.assertTrue(old_style.is_admin(-5, 111))                      # и в группе этот человек остаётся администратором
        self.assertFalse(old_style.is_admin(-5, 222))                     # а остальные участники группы — нет
        self.assertEqual(old_style.admin_users, (111,))

    async def test_group_member_gets_no_admin_commands(self) -> None:
        await self.client.post("/api/order", json=order_body())
        dispatcher = build_dispatcher(self.cfg, self.storage)
        for number, text in enumerate(("/last", "/stats", "/forget 1"), 1):
            await dispatcher.feed_update(self.bot, self.update(number, self.GROUP, self.MEMBER, text))
        self.assertEqual(self.telegram.calls, [])
        self.assertIsNotNone(await self.storage.get(1))                   # заявка не удалена
        await dispatcher.feed_update(self.bot, self.update(4, self.GROUP, self.ADMIN, "/last"))
        self.assertIn("Азиз", self.telegram.calls[-1][1]["text"])

    async def test_group_start_and_id(self) -> None:
        dispatcher = build_dispatcher(self.cfg, self.storage)
        await dispatcher.feed_update(self.bot, self.update(1, self.GROUP, self.MEMBER, "/start"))
        self.assertIn("только администраторам", self.telegram.calls[-1][1]["text"])
        await dispatcher.feed_update(self.bot, self.update(2, self.GROUP, self.MEMBER, "/id"))
        self.assertIn(f"Ваш личный номер: {self.MEMBER}", self.telegram.calls[-1][1]["text"])

    async def test_guessing_from_many_addresses_raises_alarm_but_keeps_login_open(self) -> None:
        wrong = {"Authorization": "Bearer не-тот-пароль"}
        for number in range(30):                                          # каждый раз новый адрес: лимит на адрес не срабатывает
            response = await self.client.post("/api/publish", data=PAGE, headers={**wrong, "X-Forwarded-For": f"8.8.{number}.1"})
            self.assertEqual(response.status, 401)
        wrong_alerts = [text for text in self.alerts if "Неверный пароль" in text]
        self.assertEqual(len(wrong_alerts), 10)                           # о каждом — но не больше 10 сообщений в час
        self.assertIn("Подбор пароля", self.alerts[-1])                   # и одно — о подборе со многих адресов
        self.assertEqual(len(self.alerts), 11)
        right = {"Authorization": f"Bearer {quote(PASSWORD)}", "X-Forwarded-For": "8.8.200.1"}
        self.assertEqual((await self.client.post("/api/publish", data=PAGE, headers=right)).status, 200)   # чужой подбор вход не закрыл
        self.assertIn("Сайт опубликован", self.alerts[-1])

    async def test_each_wrong_password_is_reported(self) -> None:
        headers = {"Authorization": "Bearer не-тот-пароль", "X-Forwarded-For": "8.8.8.8"}
        self.assertEqual((await self.client.post("/api/publish", data=PAGE, headers=headers)).status, 401)
        self.assertEqual(len(self.alerts), 1)
        self.assertIn("Неверный пароль администратора", self.alerts[0])
        self.assertIn("POST /api/publish", self.alerts[0])
        self.assertIn("Адрес: 8.8.8.8", self.alerts[0])
        self.assertIn("Неверных за час: 1, порог тревоги — 30", self.alerts[0])
        self.assertNotIn("не-тот-пароль", self.alerts[0])                 # сам введённый пароль в чат не уходит
        self.assertEqual((await self.client.post("/api/publish", data=PAGE, headers=headers)).status, 401)
        self.assertEqual(len(self.alerts), 2)
        self.assertIn("Неверных за час: 2, порог тревоги — 30", self.alerts[1])

    async def test_publish_is_reported(self) -> None:
        headers = {"Authorization": f"Bearer {quote(PASSWORD)}", "X-Forwarded-For": "8.8.4.4"}
        self.assertEqual((await self.client.post("/api/publish", data=PAGE, headers=headers)).status, 200)
        self.assertEqual(len(self.alerts), 1)
        self.assertIn("Адрес: 8.8.4.4", self.alerts[0])
        self.assertIn("Публикация №1: страница целиком", self.alerts[0])  # номер — чтобы вернуть прежнюю

    async def test_alert_waits_until_telegram_is_back(self) -> None:
        notifier = Notifier(self.cfg, self.storage, self.bot)
        notifier.alert("Сайт опубликован")
        self.telegram.fail = True
        await notifier.deliver_alerts()
        self.telegram.fail = False
        await notifier.deliver_alerts()
        await notifier.deliver_alerts()                                   # второй раз не дублирует
        self.assertEqual([fields["text"] for method, fields in self.telegram.calls], ["Сайт опубликован"] * 2)
        self.assertEqual(self.telegram.calls[-1][1]["chat_id"], str(self.GROUP))


class AdminConfigCase(unittest.TestCase):
    def test_admin_user_ids_are_read_and_checked(self) -> None:
        with mock.patch.dict(os.environ, {"ADMIN_CHAT_IDS": "-100500", "ADMIN_USER_IDS": "111, 222"}), mock.patch("app.config.load_env_file"):
            self.assertEqual(Config.from_env().admin_user_ids, (111, 222))
        with mock.patch.dict(os.environ, {"ADMIN_USER_IDS": "-100500"}), mock.patch("app.config.load_env_file"):
            with self.assertRaises(ConfigError):
                Config.from_env()


class FakeSite:
    """Сайт без базы: публикации только запоминаются."""

    def __init__(self) -> None:
        self.published: list[str] = []

    async def page(self) -> None:
        return None

    async def publish(self, html: str) -> tuple[int, bool]:
        self.published.append(html)
        return len(self.published), True


class AdminLoginThrottleCase(unittest.IsolatedAsyncioTestCase):
    """Подбор пароля замедляют и отсекают по адресу; верный пароль с другого адреса проходит. База не нужна."""

    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.cfg = make_config(root, trust_proxy=True)       # тестовый клиент ходит с 127.0.0.1 — как наш Caddy
        self.sleeps: list[float] = []

        async def fake_sleep(seconds: float) -> None:          # задержку запоминаем, но не ждём
            self.sleeps.append(seconds)
        sleep = mock.patch("app.web._auth_sleep", fake_sleep)
        sleep.start()
        self.addCleanup(sleep.stop)
        self.alerts: list[str] = []
        self.site = FakeSite()
        self.client = TestClient(TestServer(create_app(self.cfg, SimpleNamespace(db=None), lambda: None,
                                                       on_admin_action=self.alerts.append, site=self.site)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def publish(self, password: str, address: str) -> int:
        headers = {"Authorization": f"Bearer {quote(password)}", "X-Forwarded-For": address}
        return (await self.client.post("/api/publish", data=PAGE, headers=headers)).status

    async def test_wrong_passwords_from_other_addresses_do_not_lock_out_admin(self) -> None:
        for number in range(30):
            self.assertEqual(await self.publish("не-тот-пароль", f"8.8.{number}.1"), 401)
        self.assertTrue(any("Подбор пароля" in text for text in self.alerts))   # тревога ушла
        self.assertEqual(await self.publish(PASSWORD, "9.9.9.9"), 200)          # а владелец входит
        self.assertEqual(self.site.published, [PAGE])

    async def test_many_wrong_passwords_from_one_address_get_429(self) -> None:
        statuses = [await self.publish("не-тот-пароль", "8.8.8.8") for _ in range(8)]
        self.assertEqual(statuses[:5], [401] * 5)
        self.assertEqual(statuses[5:], [429] * 3)
        self.assertEqual(await self.publish(PASSWORD, "8.8.8.8"), 429)          # этот адрес ждёт, даже с верным паролем
        self.assertEqual(await self.publish(PASSWORD, "8.8.4.4"), 200)          # другой адрес — нет
        self.assertEqual(self.sleeps, sorted(self.sleeps))                      # задержка растёт с числом ошибок адреса
        self.assertGreater(self.sleeps[-1], self.sleeps[0])

    async def test_delay_is_bounded(self) -> None:
        for number in range(30):                                                # пять ошибок с каждого из шести адресов
            self.assertEqual(await self.publish("не-тот-пароль", f"8.8.{number // 5}.1"), 401)
        self.assertEqual(len(self.sleeps), 30)
        self.assertEqual(max(self.sleeps), web_module.AUTH_DELAY_MAX)               # потолок достигнут, но не превышен

    async def test_waiting_responses_are_limited(self) -> None:
        with mock.patch("app.web.AUTH_MAX_WAITING", 0):                          # все места для ожидания заняты
            self.assertEqual(await self.publish("не-тот-пароль", "8.8.8.8"), 429)   # неверный — отказ без ожидания
            self.assertEqual(await self.publish(PASSWORD, "8.8.4.4"), 200)          # верный — проходит
        self.assertEqual(self.sleeps, [])

    async def test_concurrent_waits_are_capped_and_released(self) -> None:
        release, all_waiting, waiting_now = asyncio.Event(), asyncio.Event(), [0]

        async def held_sleep(seconds: float) -> None:          # ответы «висят», пока не отпустим
            waiting_now[0] += 1
            if waiting_now[0] == 3:
                all_waiting.set()
            await release.wait()
        with mock.patch("app.web._auth_sleep", held_sleep), mock.patch("app.web.AUTH_MAX_WAITING", 3):
            waiting = [asyncio.ensure_future(self.publish("не-тот-пароль", f"8.8.{n}.1")) for n in range(3)]
            await asyncio.wait_for(all_waiting.wait(), 10)      # все трое встали в ожидание
            self.assertEqual(await self.publish("не-тот-пароль", "8.8.9.1"), 429)   # четвёртому места нет
            self.assertEqual(await self.publish(PASSWORD, "8.8.4.4"), 200)          # верный пароль не ждёт
            release.set()
            self.assertEqual(await asyncio.wait_for(asyncio.gather(*waiting), 10), [401] * 3)
            self.assertEqual(await self.publish("не-тот-пароль", "8.8.10.1"), 401)  # места освободились

    async def test_refusal_for_full_waiting_counts_against_address(self) -> None:
        with mock.patch("app.web.AUTH_MAX_WAITING", 0):
            for _ in range(5):
                self.assertEqual(await self.publish("не-тот-пароль", "8.8.8.8"), 429)
        self.assertEqual(await self.publish(PASSWORD, "8.8.8.8"), 429)          # пять неудач засчитаны адресу
        self.assertEqual(await self.publish(PASSWORD, "8.8.4.4"), 200)

    async def test_alarm_at_most_once_per_hour(self) -> None:
        for number in range(70):
            self.assertEqual(await self.publish("не-тот-пароль", f"8.8.{number}.1"), 401)
        self.assertEqual(len([text for text in self.alerts if "Подбор пароля" in text]), 1)
        self.assertEqual(len([text for text in self.alerts if "Неверный пароль" in text]), 10)
        self.assertIn("порог тревоги — 30", self.alerts[0])

    async def test_password_never_reaches_log(self) -> None:
        with self.assertLogs("site.web", "INFO") as logs:
            await self.publish("секрет-который-подбирают", "8.8.8.8")
            await self.publish(PASSWORD, "8.8.4.4")
        self.assertTrue(any("неверный пароль" in line for line in logs.output))
        joined = "\n".join(logs.output)
        self.assertNotIn("секрет-который-подбирают", joined)
        self.assertNotIn(PASSWORD, joined)

    def test_short_password_refused(self) -> None:
        """ADMIN_PASSWORD короче 16 символов сервер не принимает: при подборе со многих адресов держит только длина."""
        def load(password: str) -> Config:
            with mock.patch.dict(os.environ, {"ADMIN_PASSWORD": password}, clear=True), mock.patch("app.config.load_env_file"):
                return Config.from_env()
        with self.assertRaises(ConfigError) as caught:
            load("short-pass-1234")                                                    # 15 символов
        self.assertIn("16", str(caught.exception))
        self.assertNotIn("short-pass-1234", str(caught.exception))                      # сам пароль в текст не попадает
        self.assertTrue(load("long-enough-1234").publish_enabled)                     # 16 — можно
        self.assertFalse(load("").publish_enabled)                                     # пустой — публикация выключена

    async def test_ipv6_failures_are_counted_per_48(self) -> None:
        for number in range(5):                                 # пять разных сетей /64 внутри одной /48
            self.assertEqual(await self.publish("не-тот-пароль", f"2001:db8:1:{number}::1"), 401)
        self.assertEqual(await self.publish(PASSWORD, "2001:db8:1:ffff::9"), 429)    # вся /48 ждёт
        self.assertEqual(await self.publish(PASSWORD, "2001:db8:2::1"), 200)         # соседняя /48 — нет

    async def test_crowded_mode_tightens_limit_per_address(self) -> None:
        for number in range(30):                                # подбор со многих адресов: порог тревоги достигнут
            self.assertEqual(await self.publish("не-тот-пароль", f"8.8.{number}.1"), 401)
        self.assertEqual(await self.publish("не-тот-пароль", "9.9.9.9"), 401)
        self.assertEqual(await self.publish("не-тот-пароль", "9.9.9.9"), 401)
        self.assertEqual(await self.publish("не-тот-пароль", "9.9.9.9"), 429)        # теперь хватает двух неудач
        self.assertEqual(await self.publish(PASSWORD, "9.9.9.9"), 429)
        self.assertEqual(await self.publish(PASSWORD, "7.7.7.7"), 200)               # верный пароль с чистого адреса проходит


class RateLimiterCase(unittest.TestCase):
    def test_reads_do_not_create_keys(self) -> None:
        limiter = RateLimiter(limit=2, window=10)
        self.assertFalse(limiter.blocked("a"))
        self.assertEqual(limiter.count("b"), 0)
        self.assertEqual(len(limiter._hits), 0)

    def test_expired_keys_are_swept(self) -> None:
        now = [0.0]
        limiter = RateLimiter(limit=2, window=10, clock=lambda: now[0])
        for number in range(RateLimiter.SWEEP_FROM - 1):
            limiter.hit(f"old-{number}")
        self.assertEqual(len(limiter._hits), RateLimiter.SWEEP_FROM - 1)
        now[0] = 11.0                                           # окно у всех прошло
        limiter.hit("new")                                      # словарь дорос до порога — уборка
        self.assertEqual(list(limiter._hits), ["new"])
        self.assertEqual(limiter.count("old-1"), 0)

    def test_ipv6_auth_key_is_48(self) -> None:
        self.assertEqual(_auth_key("2001:db8:1:2::/64"), "2001:db8:1::/48")
        self.assertEqual(_auth_key("5.6.7.8"), "5.6.7.8")
        self.assertEqual(_auth_key("unknown"), "unknown")


if __name__ == "__main__":
    unittest.main()
