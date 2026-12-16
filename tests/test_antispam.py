"""Защита заявок от автоспама: ловушка и лимиты /api/order, сводка в чат при наплыве, лимит сайта и Origin
для заявок сайтов клиентов.

База не нужна: вместо хранилищ — заглушки в памяти.
"""
from __future__ import annotations

import asyncio
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request

from app.bot import Notifier
from app.site_content import SiteContent
from app.storage import Order
from app.studio.form_token import FormTokens
from app.studio.web import from_site_page, setup_studio
from app.web import RateLimiter, create_app
from test_server import PAGE, make_config, order_body

INDEX = Path(__file__).resolve().parent.parent / "site" / "index.html"
OVERLOADED = "Приём временно перегружен. Попробуйте позже или напишите нам."


class FakeOrders:
    """Заявки в памяти: как Storage.add_order — повтор с тем же client_id новой заявки не создаёт.
    gate — придержать сохранение, чтобы запросы шли одновременно."""

    db = None

    def __init__(self) -> None:
        self.orders: dict[str, int] = {}
        self.bumps: list[str] = []
        self.gate: asyncio.Event | None = None
        self.max_before = 0                       # последний номер, который «уже был в базе» до запуска

    async def max_number(self) -> int:
        return self.max_before + len(self.orders)

    async def add_order(self, *, client_id: str, **_: object) -> tuple[int, bool]:
        if self.gate is not None:
            await self.gate.wait()
        if client_id in self.orders:
            return self.orders[client_id], False
        self.orders[client_id] = self.max_before + len(self.orders) + 1
        return self.orders[client_id], True

    async def bump(self, name: str, day: str) -> None:
        self.bumps.append(name)


class OrderAntispamCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "site").mkdir()
        (root / "site" / "index.html").write_text(PAGE, encoding="utf-8")
        self.cfg = make_config(root, trust_proxy=True)       # адрес клиента — из X-Forwarded-For от 127.0.0.1
        self.storage = FakeOrders()
        self.woken = 0
        self.alerts: list[str] = []

    async def start(self, **limits: int) -> None:
        def wake() -> None:
            self.woken += 1
        app = create_app(self.cfg, self.storage, wake, on_admin_action=self.alerts.append,
                         site=SiteContent(self.cfg.index_file, None), **limits)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def post(self, body: dict, ip: str = "5.5.5.5"):
        return await self.client.post("/api/order", json=body, headers={"X-Forwarded-For": ip})

    async def test_trap_answers_like_real_but_order_is_dropped(self) -> None:
        await self.start()
        real = await (await self.post(order_body("order-real-1"), ip="6.6.6.6")).json()
        with self.assertLogs("site.web", "INFO") as logs:
            response = await self.post(dict(order_body("order-trap-1"), website="http://spam.example"))
        self.assertEqual(response.status, 200)
        trap = await response.json()
        self.assertEqual(set(trap), set(real))                                       # та же форма ответа
        self.assertIsInstance(trap["number"], int)
        self.assertNotIn(trap["number"], self.storage.orders.values())               # но номер не настоящий
        self.assertEqual((list(self.storage.orders), self.storage.bumps, self.woken), (["order-real-1"], ["order"], 1))
        line = next(line for line in logs.output if "ловушк" in line)                # посчитана в журнале
        self.assertIn("5.5.5.0/24", line)
        self.assertNotIn("5.5.5.5", line)                                            # сеть, а не полный адрес

    async def test_trap_number_continues_from_database(self) -> None:
        self.storage.max_before = 41
        await self.start()
        number = (await (await self.post(dict(order_body("order-trap-1"), website="x"))).json())["number"]
        self.assertIn(number, (42, 43, 44))

    async def raw_post(self, path: str, extra: str = "") -> bytes:
        """Запрос, тело которого так и не доходит: заголовки обещают 100 байт, приходит 10."""
        url = self.client.make_url(path)
        reader, writer = await asyncio.open_connection(url.host, url.port)
        writer.write((f"POST {path} HTTP/1.1\r\nHost: {url.host}:{url.port}\r\nContent-Type: application/json\r\n"
                      f"Content-Length: 100\r\nX-Forwarded-For: 5.5.5.5\r\n{extra}\r\n").encode() + b'{"id": "or')
        await writer.drain()
        try:
            return await asyncio.wait_for(reader.read(200), 5)
        finally:
            writer.close()

    async def test_slow_body_times_out_and_returns_place(self) -> None:
        await self.start(order_per_ip=1, read_timeout=0.2)
        self.assertTrue((await self.raw_post("/api/order")).startswith(b"HTTP/1.1 408"))
        self.assertEqual((await self.post(order_body("order-real-1"))).status, 200)     # место адреса вернулось

    async def test_trap_hits_count_per_address(self) -> None:
        await self.start()
        for i in range(5):
            self.assertEqual((await self.post(dict(order_body(f"order-trap-{i}"), website="x"))).status, 200)
        self.assertEqual((await self.post(order_body("order-real-1"))).status, 429)        # тот же адрес — лимит набран
        self.assertEqual((await self.post(order_body("order-real-1"), ip="6.6.6.6")).status, 200)

    async def test_refusals_return_address_place(self) -> None:
        await self.start()
        for i in range(10):
            self.assertEqual((await self.post(order_body(f"order-bad-{i:02d}", name=""))).status, 400)
        self.assertEqual((await self.post(order_body("order-real-1"))).status, 200)

    async def test_trap_and_refusals_do_not_spend_total_limit(self) -> None:
        await self.start(order_hard=2)
        for i in range(30):                                            # бот со сменой адресов
            ip = f"10.1.{i}.1"
            await self.post(dict(order_body(f"order-trap-{i:02d}"), website="x"), ip=ip)
            await self.post(order_body(f"order-bad-{i:02d}", name=""), ip=ip)       # отказ: нет имени
        self.assertEqual(self.storage.orders, {})
        self.assertEqual((await self.post(order_body("order-real-1"))).status, 200)
        self.assertEqual((await self.post(order_body("order-real-1"))).status, 200)   # дубль тоже не тратит
        self.assertEqual((await self.post(order_body("order-real-2"), ip="7.7.7.7")).status, 200)
        self.assertEqual(len(self.storage.orders), 2)

    async def test_hard_limit_closes_with_one_alert(self) -> None:
        await self.start(order_hard=3)
        for i in range(3):
            self.assertEqual((await self.post(order_body(f"order-ok-{i:02d}"), ip=f"10.2.{i}.1")).status, 200)
        for i in range(2):
            response = await self.post(order_body(f"order-over-{i}"), ip=f"10.3.0.{i}")
            self.assertEqual(response.status, 429)
            self.assertEqual((await response.json())["error"], OVERLOADED)
        self.assertEqual(len([a for a in self.alerts if "закрыт" in a]), 1)
        self.assertEqual(len(self.storage.orders), 3)

    async def gather_held(self, bodies_ips: list[tuple[dict, str]]) -> list[int]:
        """Запросы одновременно: сохранение придержано, пока все не дошли до сервера."""
        self.storage.gate = asyncio.Event()
        tasks = [asyncio.create_task(self.post(body, ip)) for body, ip in bodies_ips]
        await asyncio.sleep(0.3)
        self.storage.gate.set()
        return [(await t).status for t in tasks]

    async def test_simultaneous_requests_cannot_pass_address_limit(self) -> None:
        await self.start()
        statuses = await self.gather_held([(order_body(f"order-par-{i:02d}"), "5.5.5.5") for i in range(10)])
        self.assertEqual(sorted(statuses), [200] * 5 + [429] * 5)
        self.assertEqual(len(self.storage.orders), 5)

    async def test_simultaneous_requests_cannot_pass_total_limit(self) -> None:
        await self.start(order_hard=3)
        statuses = await self.gather_held([(order_body(f"order-par-{i:02d}"), f"10.4.{i}.1") for i in range(8)])
        self.assertEqual(sorted(statuses), [200] * 3 + [429] * 5)
        self.assertEqual(len(self.storage.orders), 3)


class RateLimiterUndoCase(unittest.TestCase):
    def test_undo_removes_own_stamp_only(self) -> None:
        now = [0.0]
        limiter = RateLimiter(limit=2, window=600, clock=lambda: now[0])
        held = limiter.hit("ip")                  # запрос держался дольше окна
        now[0] = 700.0
        limiter.hit("ip")
        limiter.hit("ip")
        limiter.undo("ip", held)                  # его отметка уже вне окна — чужие не трогаем
        self.assertTrue(limiter.blocked("ip"))
        fresh = limiter.hit("other")
        limiter.undo("other", fresh)
        self.assertEqual(limiter.count("other"), 0)


class FakeQueue:
    """Хранилище для Notifier: сколько заявок за час и какие ждут доставки."""

    db = None                                       # Notifier берёт storage.db для /forget; здесь база не нужна

    def __init__(self, recent: int, pending: list[int]) -> None:
        self.recent, self.waiting, self.delivered = recent, list(pending), []

    async def count_since(self, cutoff: str) -> int:
        return self.recent

    async def pending_numbers(self, max_attempts: int) -> list[int]:
        return list(self.waiting)

    async def pending(self, max_attempts: int, limit: int = 20) -> list[Order]:
        return [Order(n, f"order-{n}", "2026-12-12T00:00:00+00:00", "Азиз", "+998901234567", "", "Лендинг", "", "ТЗ",
                      False, 0) for n in self.waiting[:limit]]

    async def mark_delivered(self, numbers: list[int]) -> None:
        self.delivered += numbers
        self.waiting = [n for n in self.waiting if n not in numbers]

    async def mark(self, number: int, delivered: bool) -> None:
        if delivered:
            await self.mark_delivered([number])


class FakeBot:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send_message(self, chat_id: int, text: str) -> None:
        self.sent.append(text)


class DigestCase(unittest.IsolatedAsyncioTestCase):
    def notifier(self, queue: FakeQueue, bot: FakeBot) -> Notifier:
        notifier = Notifier(make_config(Path(tempfile.gettempdir())), queue, bot, surge=10, digest_every=600)
        self.now = 1000.0
        notifier.clock = lambda: self.now
        return notifier

    async def test_surge_goes_to_chat_as_digest(self) -> None:
        queue, bot = FakeQueue(recent=50, pending=list(range(1, 51))), FakeBot()
        notifier = self.notifier(queue, bot)
        await notifier.deliver_pending()
        self.assertEqual(len(bot.sent), 1)                              # одна сводка, а не 50 сообщений
        self.assertIn("50 новых", bot.sent[0])
        self.assertIn("/last", bot.sent[0])
        self.assertNotIn("+998", bot.sent[0])                           # без контактов
        self.assertEqual(queue.delivered, list(range(1, 51)))
        queue.waiting = [51, 52]
        self.now += 300
        await notifier.deliver_pending()
        self.assertEqual(len(bot.sent), 1)                              # до 10 минут — ждут следующей сводки
        self.now += 301
        await notifier.deliver_pending()
        self.assertEqual(len(bot.sent), 2)
        self.assertIn("2 новых", bot.sent[1])

    async def test_below_surge_one_by_one(self) -> None:
        queue, bot = FakeQueue(recent=3, pending=[1, 2, 3]), FakeBot()
        await self.notifier(queue, bot).deliver_pending()
        self.assertEqual(len(bot.sent), 3)
        self.assertEqual(queue.delivered, [1, 2, 3])


class FakeSites:
    def __init__(self) -> None:
        self.leads: list[tuple[int, str]] = []
        self.projects = {"bakery": SimpleNamespace(id=1, version=1), "flowers": SimpleNamespace(id=2, version=1)}
        self.gate: asyncio.Event | None = None
        self.lookups = 0

    async def card_by_slug(self, slug: str):
        self.lookups += 1
        if self.gate is not None:
            await self.gate.wait()
        return self.projects.get(slug)

    async def add_lead(self, project_id: int, name: str, phone: str, message: str) -> None:
        self.leads.append((project_id, name))


class SiteLeadCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.store = FakeSites()
        self.alerts: list[str] = []
        app = web.Application()

        async def no_admin(request: web.Request) -> web.Response | None:
            return None
        self.now = 1_000_000.0
        self.tokens = FormTokens(min_age=0, clock=lambda: self.now)
        setup_studio(app, store=self.store, studio=SimpleNamespace(), news=None, check_admin=no_admin,
                     client_ip=lambda request: request.headers.get("X-Test-IP", "1.1.1.1"),
                     limiter=lambda limit, window: RateLimiter(limit, window), wake_worker=lambda: None,
                     wake_news=lambda: None, on_admin_action=self.alerts.append, admin=False, form_tokens=self.tokens)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.origin = str(self.client.make_url("")).rstrip("/")

    def page(self, slug: str, ip: str = "1.1.1.1") -> dict[str, str]:
        return {"Origin": self.origin, "Referer": f"{self.origin}/sites/{slug}/", "X-Test-IP": ip}

    async def lead(self, slug: str, headers: dict[str, str], **body: str) -> int:
        """Заявка как от формы: с новым токеном страницы этого сайта, если тест не подставил свой."""
        data = {"name": "Аня", "phone": "+998901234567", "token": self.tokens.issue(slug), **body}
        return (await self.client.post(f"/api/sites/{slug}/lead", json=data, headers=headers)).status

    async def test_lead_needs_form_token_from_page(self) -> None:
        """Скрипт без токена страницы или с чужим, старым, повторным токеном — 403, и лимиты он не тратит."""
        for _ in range(150):                                                                   # больше лимита сайта (100)
            self.assertEqual(await self.lead("bakery", self.page("bakery", "10.1.1.1"), token=""), 403)
        self.assertEqual(await self.lead("bakery", self.page("bakery"), token=self.tokens.issue("flowers")), 403)
        forged = self.tokens.issue("bakery")
        self.assertEqual(await self.lead("bakery", self.page("bakery"), token=forged[:-2] + "xx"), 403)   # подпись не та
        self.assertEqual(await self.lead("bakery", self.page("bakery"), token=FormTokens().issue("bakery")), 403)  # чужой ключ
        self.assertEqual(await self.lead("bakery", self.page("bakery"), token="bakery.1.é.x"), 403)   # не ASCII — 403, не 500
        self.assertEqual(self.store.lookups, 0)                                                # до базы не дошло
        once = self.tokens.issue("bakery")
        self.assertEqual(await self.lead("bakery", self.page("bakery"), token=once), 200)
        self.assertEqual(await self.lead("bakery", self.page("bakery", "2.2.2.2"), token=once), 403)        # второй раз — нет
        old = self.tokens.issue("bakery")
        self.now += self.tokens.max_age + 1
        self.assertEqual(await self.lead("bakery", self.page("bakery"), token=old), 403)       # истёк
        self.assertEqual(await self.lead("bakery", self.page("bakery", "10.1.1.1")), 200)      # 403 адрес не закрыли
        self.assertEqual(len(self.store.leads), 2)

    async def test_form_token_too_fresh_and_returned_after_bad_input(self) -> None:
        self.tokens.min_age = 3
        fresh = self.tokens.issue("bakery")
        self.assertEqual(await self.lead("bakery", self.page("bakery"), token=fresh), 403)     # быстрее человека
        self.now += 3
        self.assertEqual(await self.lead("bakery", self.page("bakery"), token=fresh, phone="12"), 400)
        response = await self.client.post("/api/sites/bakery/lead", json={"name": "Аня", "phone": "+998901234567", "token": fresh},
                                          headers=self.page("bakery"))
        self.assertEqual(response.status, 200)                                                 # ошибка ввода токен не тратит
        self.now += 3
        self.assertEqual(await self.lead("bakery", self.page("bakery"), token=(await response.json())["token"]), 200)  # новый — годится

    async def test_only_from_page_of_same_site(self) -> None:
        self.assertEqual(await self.lead("bakery", {}), 403)                                      # скрипт без заголовков
        self.assertEqual(await self.lead("bakery", {"Origin": "https://evil.example"}), 403)
        self.assertEqual(await self.lead("bakery", {"Origin": "null"}), 403)                      # null без Sec-Fetch-Site
        self.assertEqual(await self.lead("bakery", {"Origin": "null", "Sec-Fetch-Site": "cross-site"}), 403)
        self.assertEqual(await self.lead("bakery", {"Sec-Fetch-Site": "same-site"}), 403)
        self.assertEqual(await self.lead("bakery", self.page("flowers")), 403)                    # со страницы другого сайта
        self.assertEqual(await self.lead("bakery", {"Origin": self.origin, "Referer": "https://evil.example/sites/bakery/"}), 403)
        self.assertEqual(self.store.lookups, 0)                                                   # до базы не дошло
        self.assertEqual(await self.lead("bakery", self.page("bakery")), 200)
        self.assertEqual(await self.lead("bakery", {"Origin": self.origin, "Referer": f"{self.origin}/sites/bakery/v2"}), 200)
        self.assertEqual(await self.lead("bakery", {"Origin": self.origin}), 200)                 # Referer браузер мог не прислать
        self.assertEqual(await self.lead("bakery", {"Origin": "null", "Sec-Fetch-Site": "same-origin"}), 200)
        self.assertEqual(await self.lead("bakery", {"Sec-Fetch-Site": "same-origin", "X-Test-IP": "2.2.2.2"}), 200)
        self.assertEqual(await self.lead("nope", self.page("nope")), 404)
        self.assertEqual(len(self.store.leads), 5)

    async def test_forbidden_requests_spend_nothing(self) -> None:
        for _ in range(20):
            self.assertEqual(await self.lead("bakery", {"Origin": "https://evil.example"}), 403)
        self.assertEqual(await self.lead("bakery", self.page("bakery")), 200)

    async def test_limit_per_site_from_many_addresses(self) -> None:
        for i in range(100):
            self.assertEqual(await self.lead("bakery", self.page("bakery", f"10.0.{i}.1")), 200)
        with self.assertLogs("site.studio", "WARNING") as logs:
            self.assertEqual(await self.lead("bakery", self.page("bakery", "10.9.9.9")), 429)
            self.assertEqual(await self.lead("bakery", self.page("bakery", "10.9.9.8")), 429)
        self.assertEqual(len(logs.output), 1)                                                  # в журнал — тоже раз в час
        self.assertEqual(len([a for a in self.alerts if "bakery" in a]), 1)                     # одно сообщение в час
        self.assertFalse(any("+998" in a or "Аня" in a for a in self.alerts))                   # без контактов
        self.assertEqual(await self.lead("flowers", self.page("flowers", "10.9.9.9")), 200)   # другой сайт — свой лимит

    async def test_one_address_cannot_close_site(self) -> None:
        statuses = [await self.lead("bakery", self.page("bakery", "10.6.6.6")) for _ in range(10)]
        self.assertEqual(statuses, [200] * 5 + [429] * 5)                                     # упёрся в лимит адреса
        self.assertEqual(await self.lead("bakery", self.page("bakery")), 200)                 # остальные отправляют

    async def test_trap_does_not_spend_site_limit(self) -> None:
        for i in range(120):                                                                  # больше лимита сайта (100)
            self.assertEqual(await self.lead("bakery", self.page("bakery", f"10.0.{i}.1"), website="x"), 200)
        self.assertEqual(self.store.leads, [])
        self.assertEqual(await self.lead("bakery", self.page("bakery")), 200)

    async def test_simultaneous_requests_cannot_pass_address_limit(self) -> None:
        self.store.gate = asyncio.Event()
        tasks = [asyncio.create_task(self.lead("bakery", self.page("bakery", "10.7.7.7"))) for _ in range(10)]
        await asyncio.sleep(0.3)
        self.store.gate.set()
        self.assertEqual(sorted([await t for t in tasks]), [200] * 5 + [429] * 5)
        self.assertEqual(len(self.store.leads), 5)

    async def test_slow_body_times_out_and_returns_place(self) -> None:
        app = web.Application()

        async def no_admin(request: web.Request) -> web.Response | None:
            return None
        setup_studio(app, store=self.store, studio=SimpleNamespace(), news=None, check_admin=no_admin,
                     client_ip=lambda request: "1.1.1.1", limiter=lambda limit, window: RateLimiter(1, window),
                     wake_worker=lambda: None, wake_news=lambda: None, admin=False, read_timeout=0.2,
                     form_tokens=self.tokens)
        client = TestClient(TestServer(app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        url = client.make_url("/api/sites/bakery/lead")
        origin = f"http://{url.host}:{url.port}"
        reader, writer = await asyncio.open_connection(url.host, url.port)
        writer.write((f"POST {url.path} HTTP/1.1\r\nHost: {url.host}:{url.port}\r\nOrigin: {origin}\r\n"
                      "Content-Type: application/json\r\nContent-Length: 100\r\n\r\n").encode() + b'{"name": ')
        await writer.drain()
        try:
            self.assertTrue((await asyncio.wait_for(reader.read(200), 5)).startswith(b"HTTP/1.1 408"))
        finally:
            writer.close()
        response = await client.post("/api/sites/bakery/lead", headers={"Origin": origin},
                                     json={"name": "Аня", "phone": "+998901234567", "token": self.tokens.issue("bakery")})
        self.assertEqual(response.status, 200)                                              # лимит 1 — место вернулось

    async def test_slow_senders_per_address_are_capped(self) -> None:
        """Тело заявки читается до лимитов, поэтому незаконченных отправок с адреса — не больше двух."""
        app = web.Application()

        async def no_admin(request: web.Request) -> web.Response | None:
            return None
        setup_studio(app, store=self.store, studio=SimpleNamespace(), news=None, check_admin=no_admin,
                     client_ip=lambda request: request.headers.get("X-Test-IP", "1.1.1.1"),
                     limiter=lambda limit, window: RateLimiter(limit, window), wake_worker=lambda: None,
                     wake_news=lambda: None, admin=False, read_timeout=60, form_tokens=self.tokens)
        client = TestClient(TestServer(app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        url = client.make_url("/api/sites/bakery/lead")
        origin = f"http://{url.host}:{url.port}"
        writers = []
        for _ in range(2):
            reader, writer = await asyncio.open_connection(url.host, url.port)
            writer.write((f"POST {url.path} HTTP/1.1\r\nHost: {url.host}:{url.port}\r\nOrigin: {origin}\r\n"
                          "Content-Type: application/json\r\nContent-Length: 100\r\n\r\n").encode() + b'{"name": ')
            await writer.drain()
            writers.append((reader, writer))
        await asyncio.sleep(0.3)
        try:
            body = {"name": "Аня", "phone": "+998901234567", "token": self.tokens.issue("bakery")}
            self.assertEqual((await client.post(url.path, json=body, headers={"Origin": origin})).status, 429)
            other = await client.post(url.path, json=body, headers={"Origin": origin, "X-Test-IP": "2.2.2.2"})
            self.assertEqual(other.status, 200)                                             # другой адрес — как обычно
            for reader, _ in writers:                                                       # чтение обрезано за 3 с
                self.assertTrue((await asyncio.wait_for(reader.read(200), 6)).startswith(b"HTTP/1.1 408"))
        finally:
            for _, writer in writers:
                writer.close()
        self.assertEqual((await client.post(url.path, headers={"Origin": origin},
                                            json={**body, "token": self.tokens.issue("bakery")})).status, 200)

    def test_from_site_page(self) -> None:
        def ok(host: str = "codexlab.uz", **headers: str) -> bool:
            request = make_mocked_request("POST", "/api/sites/bakery/lead", headers={"Host": host, **headers})
            return from_site_page(request, "bakery")
        self.assertTrue(ok(Origin="https://codexlab.uz", Referer="https://codexlab.uz/sites/bakery/"))
        self.assertTrue(ok(Origin="https://CodexLab.uz"))
        self.assertTrue(ok("codexlab.uz:443", Origin="https://codexlab.uz"))                   # порт по умолчанию
        self.assertTrue(ok("localhost:8080", Origin="http://localhost:8080"))
        self.assertFalse(ok("localhost:8080", Origin="http://localhost:9090"))                 # другой порт
        self.assertFalse(ok("codexlab.uz", Origin="https://codexlab.uz:8443"))
        self.assertFalse(ok("codexlab.uz", Origin="https://codexlab.uz:99999"))                # порт вне диапазона
        self.assertFalse(ok("codexlab.uz:80", Origin="https://codexlab.uz"))
        self.assertFalse(ok(Origin="https://codexlab.uz", Referer="https://codexlab.uz/sites/bakery-2/"))
        self.assertFalse(ok(Origin="https://codexlab.uz", Referer="https://codexlab.uz:8443/sites/bakery/"))
        self.assertFalse(ok(Origin="https://codexlab.uz.evil.example"))
        self.assertFalse(ok(Origin="ftp://codexlab.uz"))
        self.assertFalse(ok(Referer="https://codexlab.uz/sites/bakery/"))                     # без Origin и Sec-Fetch-Site — нет
        self.assertTrue(ok(**{"Sec-Fetch-Site": "same-origin", "Referer": "https://codexlab.uz/sites/bakery/"}))
        self.assertFalse(ok(**{"Origin": "null", "Sec-Fetch-Site": "same-origin", "Referer": "https://evil.example/sites/bakery/"}))
        self.assertFalse(ok())


class SitePageTrapCase(unittest.TestCase):
    def test_trap_field_in_both_copies_and_sent(self) -> None:
        html = INDEX.read_text(encoding="utf-8")
        forms = re.findall(r'<form class="panel" id="form"[^>]*>\s*(<div[^>]*>.*?</div>)', html)
        self.assertEqual(len(forms), 2)                                 # разметка и шаблон в скрипте
        for wrapper in forms:
            self.assertRegex(wrapper, r'^<div class="sr" inert aria-hidden="true">')
            self.assertIn('name="hp_extra"', wrapper)
            self.assertIn('tabindex="-1"', wrapper)
        self.assertEqual(html.count('name="hp_extra"'), 2)
        send = html[html.index("async function sendOrder"):html.index("function doneActions")]
        self.assertRegex(send, r"website: [^,}]*hp_extra")


if __name__ == "__main__":
    unittest.main()
