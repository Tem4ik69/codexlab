"""Две машины: роли web и admin, события между ними через базу, ожидание схемы, доверенный прокси."""
from __future__ import annotations

import asyncio
import os
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request

from app.config import Config, ConfigError
from app.db import MIGRATIONS, Database, Listener
from app.news import NewsStore
from app.storage import Storage
from app.studio.store import StudioStore
from app.web import StudioContext, _internal, client_ip, create_app
from pgdb import database_for, needs_database, test_url

PASSWORD = "очень-длинный-пароль-123"
CADDYFILE = Path(__file__).resolve().parent.parent / "deploy" / "uzcloud" / "caddy" / "Caddyfile"
PAGE = '<!doctype html><html><body><script type="application/json" id="site-data">{}</script><script id="site-js"></script></body></html>'
# Пути для посетителей и для админки: (метод, путь). Каждый должен быть ровно на одной из машин.
PUBLIC = [("GET", "/"), ("GET", "/prices"), ("GET", "/robots.txt"), ("GET", "/sitemap.xml"), ("GET", "/api/rate"),
          ("POST", "/api/order"), ("POST", "/api/event"), ("GET", "/sites/demo/"), ("POST", "/api/sites/demo/lead"),
          ("GET", "/studio/p/token"), ("GET", "/studio/council.js"), ("GET", "/api/news")]
ADMIN = [("POST", "/api/publish"), ("GET", "/council"), ("GET", "/council/council.js"), ("POST", "/api/council/login"),
         ("POST", "/api/council/logout"), ("GET", "/api/council/state"),
         ("GET", "/api/council/feed"),
         ("POST", "/api/studio/projects"), ("POST", "/api/studio/projects/1/revise"), ("POST", "/api/studio/projects/1/rate"),
         ("POST", "/api/news")]


def load(**env: str) -> Config:
    with mock.patch.dict(os.environ, env, clear=True), mock.patch("app.config.load_env_file"):
        return Config.from_env()


class ConfigTest(unittest.TestCase):
    def test_role(self) -> None:
        self.assertEqual(load().role, "all")                        # по умолчанию — всё в одном процессе
        self.assertEqual(load(ROLE=" Web ").role, "web")
        self.assertEqual(load(ROLE="admin").role, "admin")
        with self.assertRaises(ConfigError):
            load(ROLE="worker")

    def test_trusted_proxies(self) -> None:
        self.assertEqual(load().trusted_proxies, ())
        self.assertEqual(load(TRUSTED_PROXIES="10.0.0.5, 10.1.0.0/24;fd00::1").trusted_proxies, ("10.0.0.5", "10.1.0.0/24", "fd00::1"))
        with self.assertRaises(ConfigError):
            load(TRUSTED_PROXIES="10.0.0.5, caddy")


class ClientIpTest(unittest.TestCase):
    def test_trusted_proxy_on_other_machine(self) -> None:
        request = lambda remote, forwarded="": SimpleNamespace(remote=remote, headers={"X-Forwarded-For": forwarded} if forwarded else {})
        trusted = ("10.0.0.5", "10.2.0.0/24")
        self.assertEqual(client_ip(request("10.0.0.5", "1.1.1.1, 5.6.7.8"), True, trusted=trusted), "5.6.7.8")
        self.assertEqual(client_ip(request("10.2.0.77", "5.6.7.8"), True, trusted=trusted), "5.6.7.8")      # адрес из сети
        self.assertEqual(client_ip(request("10.0.0.6", "5.6.7.8"), True, trusted=trusted), "10.0.0.6")      # чужая машина — не верим
        self.assertEqual(client_ip(request("10.0.0.5", "5.6.7.8"), False, trusted=trusted), "10.0.0.5")     # TRUST_PROXY=0 — не верим никому
        self.assertEqual(client_ip(request("10.0.0.5", "5.6.7.8"), True), "10.0.0.5")                      # список пуст — только 127.0.0.1

    def test_health_details_only_from_inside(self) -> None:
        """Подробный /api/health — только запросу не через прокси с этой машины или из частной сети."""
        request = lambda remote, **headers: SimpleNamespace(remote=remote, headers=headers)
        self.assertTrue(_internal(request("127.0.0.1")))                     # watch.sh, HEALTHCHECK образа
        self.assertTrue(_internal(request("10.0.0.5")))                      # машина сайта → машина админки
        self.assertTrue(_internal(request("::1")))
        self.assertFalse(_internal(request("8.8.8.8")))                      # сервер открыт наружу напрямую
        self.assertFalse(_internal(request("127.0.0.1", **{"X-Forwarded-For": "203.0.113.7"})))   # через Caddy
        self.assertFalse(_internal(request("127.0.0.1", Forwarded="for=203.0.113.7")))
        self.assertFalse(_internal(request(None)))


@needs_database
class RoutesCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "site").mkdir()
        (self.root / "site" / "index.html").write_text(PAGE, encoding="utf-8")
        self.db = await database_for(self)

    def app(self, role: str) -> web.Application:
        cfg = Config(bot_token="", admin_chat_ids=(111,), admin_password=PASSWORD, host="127.0.0.1", port=0,
                     site_dir=self.root / "site", data_dir=self.root / "data", trust_proxy=False, role=role)
        studio = StudioContext(store=StudioStore(self.db), studio=SimpleNamespace(), news=NewsStore(self.db),
                               wake_worker=lambda: None, wake_news=lambda: None, claude=False)
        return create_app(cfg, Storage(self.db), lambda: None, studio=studio)

    @staticmethod
    async def served(app: web.Application, method: str, path: str) -> bool:
        """Заведён ли такой путь на машине (не «404/405 от маршрутизатора»)."""
        match = await app.router.resolve(make_mocked_request(method, path))
        return match.http_exception is None

    async def test_each_path_lives_on_its_machine(self) -> None:
        web_app, admin, both = self.app("web"), self.app("admin"), self.app("all")
        for method, path in PUBLIC:
            with self.subTest(path=path):
                self.assertTrue(await self.served(web_app, method, path))
                self.assertFalse(await self.served(admin, method, path))
                self.assertTrue(await self.served(both, method, path))
        for method, path in ADMIN:
            with self.subTest(path=path):
                self.assertFalse(await self.served(web_app, method, path))
                self.assertTrue(await self.served(admin, method, path))
                self.assertTrue(await self.served(both, method, path))

    async def test_council_script_comes_from_admin_machine(self) -> None:
        """На странице совета вводят ADMIN_PASSWORD: её скрипт — с машины админки (/council/*), не с машины сайта."""
        admin, web_app = TestClient(TestServer(self.app("admin"))), TestClient(TestServer(self.app("web")))
        for client in (admin, web_app):
            await client.start_server()
            self.addAsyncCleanup(client.close)
        html = await (await admin.get("/council")).text()
        script = re.search(r'<script src="([^"]+)"', html).group(1)
        self.assertTrue(script.startswith("/council/"), script)
        self.assertEqual((await admin.get(script)).status, 200)
        self.assertEqual((await web_app.get(script)).status, 404)                  # машина сайта его не отдаёт

    async def test_caddy_sends_admin_paths_to_admin_machine(self) -> None:
        """Caddy машины сайта и роли приложения согласны: новый адрес админки не останется без машины."""
        text = CADDYFILE.read_text(encoding="utf-8")
        rules = [(None, m.group(1).split()) for m in re.finditer(r"^\s*@admin\w* path (.+)$", text, re.M)]
        rules += [(m.group(1), m.group(2).split()) for m in re.finditer(r"@admin\w* \{\s*method (\w+)\s*path (.+)", text)]
        self.assertGreaterEqual(len(rules), 2)

        def to_admin(method: str, path: str) -> bool:
            return any((want is None or want == method) and any(path.startswith(p[:-1]) if p.endswith("*") else path == p
                                                                 for p in paths) for want, paths in rules)

        # Новая админка (этап 3): страница и её API уходят на машину админки уже сейчас, до кода
        for method, path in (("GET", "/admin"), ("GET", "/admin/"), ("GET", "/admin/assets/app.js"),
                             ("GET", "/api/admin/site-data"), ("PUT", "/api/admin/site-data"),
                             ("GET", "/api/admin/publications")):
            with self.subTest(future=path):
                self.assertTrue(to_admin(method, path))
        for path in ("/administrator", "/admins", "/"):                        # похожие адреса остаются сайту
            with self.subTest(stays_on_web=path):
                self.assertFalse(to_admin("GET", path))

        for role, expected in (("admin", True), ("web", False)):
            for route in self.app(role).router.routes():
                path = route.resource.canonical if route.resource else ""
                if route.method == "HEAD" or path == "/api/health":
                    continue
                with self.subTest(role=role, method=route.method, path=path):
                    self.assertEqual(to_admin(route.method, path), expected)

    async def test_health_names_role(self) -> None:
        for role in ("web", "admin"):
            client = TestClient(TestServer(self.app(role)))
            await client.start_server()
            self.addAsyncCleanup(client.close)
            health = await (await client.get("/api/health")).json()
            self.assertEqual((health["ok"], health["role"]), (True, role))


WEB_ROLE_PASSWORD = "web-role-test-only"       # только для тестовой базы


@needs_database
class WebRoleGrantsCase(unittest.IsolatedAsyncioTestCase):
    """Машина сайта под ролью codexlab_web (migrations/0004): всё, что нужно посетителям, работает;
    имена и телефоны из заявок, подписчики, удаление и правка — недоступны."""

    async def asyncSetUp(self) -> None:
        from psycopg.conninfo import make_conninfo

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "site").mkdir()
        (root / "site" / "index.html").write_text(PAGE, encoding="utf-8")
        owner = await database_for(self)
        # Вход роли — как release.sh admin: пароль задаёт машина админки
        await owner.run(lambda conn: conn.execute(f"ALTER ROLE codexlab_web LOGIN PASSWORD '{WEB_ROLE_PASSWORD}'"))
        studio = StudioStore(owner)
        project = await studio.create_project({"business": "Пекарня"}, "bakery", chat_id=7)
        await studio.save_site(project.id, 1, "<!doctype html><title>Пекарня</title>")
        await studio.update(project.id, version=1, status="done")
        self.token = project.token
        await NewsStore(owner).add_news("Новость", "Текст новости")

        fast = mock.patch("app.studio.form_token.MIN_AGE", 0)      # заявка сразу после загрузки страницы
        fast.start()
        self.addCleanup(fast.stop)
        self.web_db = Database(make_conninfo(test_url(), user="codexlab_web", password=WEB_ROLE_PASSWORD), max_size=2)
        await self.web_db.open(migrate=False)
        self.addAsyncCleanup(self.web_db.close)
        cfg = Config(bot_token="", admin_chat_ids=(111,), admin_password=PASSWORD, host="127.0.0.1", port=0,
                     site_dir=root / "site", data_dir=root / "data", trust_proxy=False, role="web")
        context = StudioContext(store=StudioStore(self.web_db), studio=SimpleNamespace(), news=NewsStore(self.web_db),
                                wake_worker=lambda: None, wake_news=lambda: None, claude=False)
        self.client = TestClient(TestServer(create_app(cfg, Storage(self.web_db), lambda: None, studio=context)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def test_visitor_paths_work(self) -> None:
        self.assertEqual(await self.web_db.schema_version(), MIGRATIONS[-1][0])   # ждёт схему — видит её
        order = {"id": "order-web-1", "brief": {"type": "landing", "name": "Азиз", "phone": "+998 90 123 45 67", "tg": ""},
                 "text": "ТЕХНИЧЕСКОЕ ЗАДАНИЕ\n1. Цель", "estimate": {"lo": 3, "hi": 9, "wl": 1, "wh": 2}}
        calls = [("GET", "/", None), ("GET", "/prices", None), ("GET", "/sitemap.xml", None), ("GET", "/api/health", None),
                 ("GET", "/api/news", None), ("GET", "/sites/bakery/", None), ("GET", f"/studio/p/{self.token}", None),
                 ("GET", f"/api/studio/p/{self.token}/feed", None), ("POST", "/api/event", {"name": "visit"}),
                 ("POST", "/api/event", {"name": "visit"}), ("POST", "/api/order", order), ("POST", "/api/order", order),
                 ("POST", "/api/sites/bakery/lead", {"name": "Аня", "phone": "+998901234567", "message": "Торт"})]
        origin = str(self.client.make_url("")).rstrip("/")
        page = {"Origin": origin, "Referer": f"{origin}/sites/bakery/"}             # заявку сайта шлёт его страница
        html = await (await self.client.get("/sites/bakery/")).text()
        calls[-1][2]["token"] = re.search(r'name="wl-form-token" content="([^"]+)"', html).group(1)   # токен формы со страницы
        for method, path, body in calls:
            with self.subTest(method=method, path=path):
                response = await self.client.request(method, path, json=body, headers=page if path.endswith("/lead") else None)
                self.assertEqual(response.status, 200, await response.text())
        numbers = [(await (await self.client.post("/api/order", json=order)).json())["number"] for _ in range(2)]
        self.assertEqual(numbers[0], numbers[1])                                   # повтор — тот же номер

    async def test_private_data_is_out_of_reach(self) -> None:
        import psycopg

        for sql in ("SELECT name, phone FROM orders", "SELECT * FROM orders", "DELETE FROM orders",
                    "UPDATE orders SET delivered = 1", "SELECT * FROM subscribers", "SELECT name, phone FROM leads",
                    "UPDATE projects SET status = 'failed'", "DELETE FROM site_publications", "SELECT * FROM lessons",
                    "TRUNCATE events", "CREATE TABLE intruder (x int)", "ALTER ROLE codexlab_web SUPERUSER",
                    "SELECT * FROM bot_states", "DELETE FROM bot_states", "SELECT * FROM chat_prefs"):
            with self.subTest(sql=sql):
                with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                    await self.web_db.run(lambda conn, sql=sql: conn.execute(sql))


@needs_database
class EventsCase(unittest.IsolatedAsyncioTestCase):
    async def test_listener_wakes_handlers(self) -> None:
        db = await database_for(self)
        woken: list[str] = []
        got = asyncio.Event()

        def handler(name: str):
            def wake() -> None:
                woken.append(name)
                got.set()
            return wake

        stop = asyncio.Event()
        listener = Listener(test_url(), {"order": handler("order"), "studio": handler("studio")}, retry=0.1)
        task = asyncio.create_task(listener.run(stop))

        async def finish() -> None:
            stop.set()
            await asyncio.wait_for(task, 5)
        self.addAsyncCleanup(finish)
        await asyncio.wait_for(listener.ready.wait(), 10)
        self.assertEqual(sorted(woken), ["order", "studio"])              # подключился — будит всех: вдруг что-то пропустил
        woken.clear()

        got.clear()
        await db.notify("order")
        await asyncio.wait_for(got.wait(), 5)
        self.assertEqual(woken, ["order"])

        got.clear()
        await db.notify("неизвестное")                                     # чужое событие — молча пропускаем
        await db.notify("studio")
        await asyncio.wait_for(got.wait(), 5)
        self.assertEqual(woken, ["order", "studio"])

    async def test_listener_waits_when_database_is_unreachable(self) -> None:
        stop = asyncio.Event()
        listener = Listener("postgresql://nobody:x@127.0.0.1:1/codexlab_test", {"order": lambda: None}, retry=0.05)
        task = asyncio.create_task(listener.run(stop))
        with self.assertLogs("site.db", "WARNING"):
            await asyncio.sleep(0.3)
        self.assertFalse(listener.ready.is_set())
        stop.set()
        await asyncio.wait_for(task, 5)                                     # остановка не ждёт новой попытки


@needs_database
class SchemaWaitCase(unittest.IsolatedAsyncioTestCase):
    async def test_web_machine_waits_for_schema(self) -> None:
        db = await database_for(self)
        latest = MIGRATIONS[-1][0]
        self.assertEqual(await db.schema_version(), latest)
        self.assertTrue(await db.wait_schema(timeout=1, every=0.05))

        web = Database(test_url(), max_size=1)
        self.assertEqual(await web.open(migrate=False), [])                 # машина сайта схему не трогает
        self.addAsyncCleanup(web.close)
        # Схема старее кода: машина сайта ждёт, а когда машина админки обновит её — продолжает.
        await db.run(lambda conn: conn.execute("DELETE FROM schema_migrations WHERE version = %s", (latest,)))

        async def put_back() -> None:                                       # что бы ни случилось — схема снова полная
            await db.run(lambda conn: conn.execute(
                "INSERT INTO schema_migrations (version) VALUES (%s) ON CONFLICT DO NOTHING", (latest,)))
        self.addAsyncCleanup(put_back)
        self.assertFalse(await web.wait_schema(timeout=0.2, every=0.05))
        waiting = asyncio.create_task(web.wait_schema(timeout=5, every=0.05))
        await asyncio.sleep(0.2)
        self.assertFalse(waiting.done())
        await db.run(lambda conn: conn.execute(
            "INSERT INTO schema_migrations (version) VALUES (%s)", (latest,)))
        self.assertTrue(await asyncio.wait_for(waiting, 5))


if __name__ == "__main__":
    unittest.main()
