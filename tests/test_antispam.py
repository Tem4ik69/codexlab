"""Защита заявок от автоспама: ловушка и лимиты /api/order, лимит сайта и Origin для заявок сайтов клиентов.

База не нужна: вместо хранилищ — заглушки в памяти.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request

import app.web as web_module
from app.site_content import SiteContent
from app.studio.web import from_site_page, setup_studio
from app.web import RateLimiter, create_app
from test_server import PAGE, make_config, order_body


class FakeOrders:
    """Заявки в памяти: как Storage.add_order — повтор с тем же client_id новой заявки не создаёт."""

    db = None

    def __init__(self) -> None:
        self.orders: dict[str, int] = {}
        self.bumps: list[str] = []

    async def add_order(self, *, client_id: str, **_: object) -> tuple[int, bool]:
        if client_id in self.orders:
            return self.orders[client_id], False
        self.orders[client_id] = len(self.orders) + 1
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

    async def start(self) -> None:
        def wake() -> None:
            self.woken += 1
        app = create_app(self.cfg, self.storage, wake, on_admin_action=self.alerts.append,
                         site=SiteContent(self.cfg.index_file, None))
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def post(self, body: dict, ip: str = "5.5.5.5") -> web.Response:
        return await self.client.post("/api/order", json=body, headers={"X-Forwarded-For": ip})

    async def test_trap_answers_ok_but_order_is_dropped(self) -> None:
        await self.start()
        body = order_body("order-trap-1")
        body["website"] = "http://spam.example"
        with self.assertLogs("site.web", "INFO") as logs:
            response = await self.post(body)
        self.assertEqual(response.status, 200)
        self.assertEqual(await response.json(), {"ok": True})
        self.assertEqual((self.storage.orders, self.storage.bumps, self.woken), ({}, [], 0))   # не сохранена и не отправлена
        self.assertTrue(any("ловушк" in line for line in logs.output))                        # но посчитана в журнале
        # пустая ловушка — обычная заявка
        self.assertEqual((await self.post(dict(order_body("order-real-1"), website=""))).status, 200)
        self.assertEqual((list(self.storage.orders), self.woken), (["order-real-1"], 1))

    async def test_trap_hits_count_per_address(self) -> None:
        await self.start()
        for i in range(5):
            self.assertEqual((await self.post(dict(order_body(f"order-trap-{i}"), website="x"))).status, 200)
        self.assertEqual((await self.post(order_body("order-real-1"))).status, 429)        # тот же адрес — лимит набран
        self.assertEqual((await self.post(order_body("order-real-1"), ip="6.6.6.6")).status, 200)

    async def test_trap_and_refusals_do_not_spend_total_limit(self) -> None:
        with mock.patch.object(web_module, "ORDER_HARD", 2):     # потолок читается при создании приложения
            await self.start()
        for i in range(30):                                            # бот со сменой адресов
            ip = f"10.1.{i}.1"
            await self.post(dict(order_body(f"order-trap-{i:02d}"), website="x"), ip=ip)
            await self.post(order_body(f"order-bad-{i:02d}", name=""), ip=ip)       # отказ: нет имени
        self.assertEqual(self.storage.orders, {})
        self.assertEqual((await self.post(order_body("order-real-1"))).status, 200)
        self.assertEqual((await self.post(order_body("order-real-1"))).status, 200)   # дубль тоже не тратит
        self.assertEqual((await self.post(order_body("order-real-2"), ip="7.7.7.7")).status, 200)
        self.assertEqual(len(self.storage.orders), 2)

    async def test_surge_alerts_once_and_hard_limit_closes(self) -> None:
        with mock.patch.object(web_module, "ORDER_SURGE", 2), mock.patch.object(web_module, "ORDER_HARD", 4):
            await self.start()
            for i in range(4):
                self.assertEqual((await self.post(order_body(f"order-ok-{i:02d}"), ip=f"10.2.{i}.1")).status, 200)
            surge = [a for a in self.alerts if "Много заявок" in a]
            self.assertEqual(len(surge), 1)                            # после мягкого порога приём идёт, админу — одно сообщение
            self.assertEqual((await self.post(order_body("order-over-1"), ip="10.3.0.1")).status, 429)
            self.assertEqual((await self.post(order_body("order-over-2"), ip="10.3.0.2")).status, 429)
        closed = [a for a in self.alerts if "закрыт" in a]
        self.assertEqual(len(closed), 1)                               # о закрытии — тоже одно сообщение
        self.assertEqual(len(self.storage.orders), 4)


class FakeSites:
    def __init__(self) -> None:
        self.leads: list[tuple[int, str]] = []
        self.projects = {"bakery": SimpleNamespace(id=1, version=1), "flowers": SimpleNamespace(id=2, version=1)}

    async def by_slug(self, slug: str):
        return self.projects.get(slug)

    async def add_lead(self, project_id: int, name: str, phone: str, message: str) -> None:
        self.leads.append((project_id, name))


class SiteLeadCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.store = FakeSites()
        app = web.Application()

        async def no_admin(request: web.Request) -> web.Response | None:
            return None
        setup_studio(app, store=self.store, studio=SimpleNamespace(), news=None, check_admin=no_admin,
                     client_ip=lambda request: request.headers.get("X-Test-IP", "1.1.1.1"),
                     limiter=lambda limit, window: RateLimiter(limit, window), wake_worker=lambda: None,
                     wake_news=lambda: None, admin=False)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.origin = str(self.client.make_url("")).rstrip("/")

    def page(self, slug: str, **extra: str) -> dict[str, str]:
        return {"Origin": self.origin, "Referer": f"{self.origin}/sites/{slug}/", **extra}

    async def lead(self, slug: str, headers: dict[str, str], **body: str) -> int:
        data = {"name": "Аня", "phone": "+998901234567", **body}
        return (await self.client.post(f"/api/sites/{slug}/lead", json=data, headers=headers)).status

    async def test_only_from_page_of_same_site(self) -> None:
        self.assertEqual(await self.lead("bakery", {}), 403)                                      # скрипт без заголовков
        self.assertEqual(await self.lead("bakery", {"Origin": "https://evil.example"}), 403)
        self.assertEqual(await self.lead("bakery", {"Origin": "null"}), 403)
        self.assertEqual(await self.lead("bakery", self.page("flowers")), 403)                    # со страницы другого сайта
        self.assertEqual(await self.lead("bakery", {"Origin": self.origin, "Referer": "https://evil.example/sites/bakery/"}), 403)
        self.assertEqual(await self.lead("bakery", self.page("bakery")), 200)
        self.assertEqual(await self.lead("bakery", {"Origin": self.origin, "Referer": f"{self.origin}/sites/bakery/v2"}), 200)
        self.assertEqual(await self.lead("bakery", {"Origin": self.origin}), 200)                 # Referer браузер мог не прислать
        self.assertEqual(await self.lead("nope", self.page("nope")), 404)
        self.assertEqual(len(self.store.leads), 3)

    async def test_limit_per_site_from_many_addresses(self) -> None:
        for i in range(100):
            self.assertEqual(await self.lead("bakery", self.page("bakery", **{"X-Test-IP": f"10.0.{i}.1"})), 200)
        self.assertEqual(await self.lead("bakery", self.page("bakery", **{"X-Test-IP": "10.9.9.9"})), 429)
        self.assertEqual(await self.lead("flowers", self.page("flowers", **{"X-Test-IP": "10.9.9.9"})), 200)   # другой сайт — свой лимит

    async def test_one_address_cannot_close_site(self) -> None:
        statuses = [await self.lead("bakery", self.page("bakery", **{"X-Test-IP": "10.6.6.6"})) for _ in range(10)]
        self.assertEqual(statuses, [200] * 5 + [429] * 5)                                     # упёрся в лимит адреса
        self.assertEqual(await self.lead("bakery", self.page("bakery")), 200)                 # остальные отправляют

    async def test_trap_does_not_spend_site_limit(self) -> None:
        for i in range(40):
            self.assertEqual(await self.lead("bakery", self.page("bakery", **{"X-Test-IP": f"10.0.{i}.1"}), website="x"), 200)
        self.assertEqual(self.store.leads, [])
        self.assertEqual(await self.lead("bakery", self.page("bakery")), 200)

    def test_from_site_page(self) -> None:
        def req(**headers: str) -> web.Request:
            return make_mocked_request("POST", "/api/sites/bakery/lead", headers={"Host": "codexlab.uz", **headers})
        self.assertTrue(from_site_page(req(Origin="https://codexlab.uz", Referer="https://codexlab.uz/sites/bakery/"), "bakery"))
        self.assertTrue(from_site_page(req(Origin="https://CodexLab.uz"), "bakery"))
        self.assertFalse(from_site_page(req(Origin="https://codexlab.uz", Referer="https://codexlab.uz/sites/bakery-2/"), "bakery"))
        self.assertFalse(from_site_page(req(Origin="https://codexlab.uz.evil.example"), "bakery"))
        self.assertFalse(from_site_page(req(Referer="https://codexlab.uz/sites/bakery/"), "bakery"))   # без Origin — нет
        self.assertFalse(from_site_page(req(), "bakery"))


if __name__ == "__main__":
    unittest.main()
