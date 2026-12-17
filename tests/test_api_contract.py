"""Контракт API (docs/api) и сервер говорят одно и то же: адреса, машины, тела ответов.

Поменяли адрес или поле — поправьте docs/api тем же PR (docs/api/README.md)."""
from __future__ import annotations

import fnmatch
import json
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import quote

from aiohttp.test_utils import TestClient, TestServer

from app.news import NewsStore
from app.rates import Rate
from app.storage import Storage
from app.studio.llm import OfflineLLM
from app.studio.pipeline import Studio
from app.studio.store import StudioStore
from app.studio.worker import StudioWorker
from app.web import StudioContext, create_app
from pgdb import database_for, needs_database
from test_server import PAGE, PASSWORD, make_config, no_delay

ROOT = Path(__file__).resolve().parent.parent
API = ROOT / "docs" / "api"
SCHEMAS = API / "schemas"
HEADING = re.compile(r"^#{2,3} `([A-Z]+) (/[^`]*)`", re.M)
EVERYWHERE = {("GET", "/api/health")}         # заводят обе роли


# ---------- схемы ----------
def schema(name: str) -> dict:
    return json.loads((SCHEMAS / f"{name}.schema.json").read_text(encoding="utf-8"))


TYPES = {"object": dict, "array": list, "string": str, "boolean": bool, "null": type(None)}


def _is(value: object, kind: str) -> bool:
    if kind == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if kind == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return isinstance(value, TYPES[kind])


def errors(value: object, rule: dict, where: str = "$") -> list[str]:
    """Проверка по JSON Schema — та часть, что есть в docs/api/schemas (зависимость ради неё не нужна)."""
    if "$ref" in rule:
        return errors(value, schema(rule["$ref"].removesuffix(".schema.json")), where)
    if "oneOf" in rule:
        fits = [option for option in rule["oneOf"] if not errors(value, option, where)]
        return [] if len(fits) == 1 else [f"{where}: подходит вариантов oneOf — {len(fits)}, нужен один"]
    found: list[str] = []
    if "const" in rule and value != rule["const"]:
        found.append(f"{where}: {value!r} ≠ {rule['const']!r}")
    if "enum" in rule and value not in rule["enum"]:
        found.append(f"{where}: {value!r} не из {rule['enum']}")
    if "type" in rule:
        kinds = rule["type"] if isinstance(rule["type"], list) else [rule["type"]]
        if not any(_is(value, kind) for kind in kinds):
            return found + [f"{where}: {type(value).__name__}, а нужен {rule['type']}"]
    if isinstance(value, str):
        if len(value) < rule.get("minLength", 0) or len(value) > rule.get("maxLength", len(value)):
            found.append(f"{where}: длина {len(value)}")
        if "pattern" in rule and not re.search(rule["pattern"], value):
            found.append(f"{where}: не по шаблону {rule['pattern']}")
    if _is(value, "number"):
        if "minimum" in rule and value < rule["minimum"] or "maximum" in rule and value > rule["maximum"]:
            found.append(f"{where}: {value} вне границ")
        if "exclusiveMinimum" in rule and value <= rule["exclusiveMinimum"]:
            found.append(f"{where}: {value} не больше {rule['exclusiveMinimum']}")
    if isinstance(value, list):
        if len(value) > rule.get("maxItems", len(value)) or len(value) < rule.get("minItems", 0):
            found.append(f"{where}: элементов {len(value)}")
        for i, item in enumerate(value):
            found += errors(item, rule.get("items", {}), f"{where}[{i}]")
    if isinstance(value, dict):
        props = rule.get("properties", {})
        found += [f"{where}: нет поля {key}" for key in rule.get("required", []) if key not in value]
        extra = rule.get("additionalProperties", True)
        for key, item in value.items():
            if key in props:
                found += errors(item, props[key], f"{where}.{key}")
            elif extra is False:
                found.append(f"{where}: лишнее поле {key} — его нет в контракте")
            elif isinstance(extra, dict):
                found += errors(item, extra, f"{where}.{key}")
    return found


class SchemasTest(unittest.TestCase):
    def test_schemas_are_complete_and_linked(self) -> None:
        files = sorted(SCHEMAS.glob("*.schema.json"))
        self.assertGreater(len(files), 10)
        docs = "".join(path.read_text(encoding="utf-8") for path in API.glob("*.md"))
        for path in files:
            with self.subTest(path.name):
                data = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(data["$schema"], "https://json-schema.org/draft/2020-12/schema")
                self.assertTrue(data["$id"].endswith("/" + path.name))
                self.assertTrue(data.get("title"))
                for ref in re.findall(r'"\$ref": "([^"]+)"', path.read_text(encoding="utf-8")):
                    self.assertTrue((SCHEMAS / ref).is_file(), ref)
                self.assertIn(f"schemas/{path.name}", docs)            # каждую схему называет документ
        for ref in set(re.findall(r"schemas/([a-z-]+\.schema\.json)", docs)):
            self.assertTrue((SCHEMAS / ref).is_file(), ref)            # и каждая названная — есть

    def test_checker_is_not_blind(self) -> None:
        """Проверка схем ловит ошибки — иначе проверки ниже ничего бы не значили."""
        order = schema("order-response")
        self.assertEqual(errors({"ok": True, "number": 5}, order), [])
        self.assertTrue(errors({"ok": True}, order))                       # нет поля
        self.assertTrue(errors({"ok": True, "number": "5"}, order))        # не тот тип
        self.assertTrue(errors({"ok": True, "number": 5, "name": "x"}, order))   # лишнее поле
        self.assertTrue(errors({"ok": False, "error": ""}, schema("error")))       # пустой текст
        health = schema("health")
        self.assertEqual(errors({"app": "codexlab-site", "ok": True}, health), [])
        self.assertTrue(errors({"app": "codexlab-site", "ok": True, "role": "all"}, health))  # ни один вариант
        self.assertTrue(errors({"ok": True, "project": {}, "agents": [], "messages": [], "tasks": []},
                               schema("studio-feed")))                     # $ref проверяется
        self.assertTrue(errors("payment", schema("notify-event")))


# ---------- адреса ----------
def documented() -> dict[str, set[tuple[str, str]]]:
    """Адреса из docs/api по машинам: web, admin. Машина — по файлу, в studio.md — по разделу."""
    out: dict[str, set[tuple[str, str]]] = {"web": set(), "admin": set()}
    for name, machine in (("public.md", "web"), ("admin.md", "admin"), ("studio.md", None)):
        current = machine
        for line in (API / name).read_text(encoding="utf-8").splitlines():
            if machine is None and line.startswith("## "):
                current = {"## Машина сайта": "web", "## Машина админки": "admin"}.get(line.strip())
            found = HEADING.match(line)
            if found:
                assert current is not None, f"{name}: адрес {line} вне раздела машины"
                out[current].add((found.group(1), found.group(2)))
    return out


def registered(role: str) -> set[tuple[str, str]]:
    """Адреса, которые заводит сервер этой роли со включённой студией. База не нужна: создание её не трогает."""
    with tempfile.TemporaryDirectory() as tmp:
        cfg = make_config(Path(tmp), role=role)
    studio = StudioContext(store=SimpleNamespace(), studio=SimpleNamespace(), news=SimpleNamespace(),
                           wake_worker=lambda: None, wake_news=lambda: None)
    app = create_app(cfg, Storage(SimpleNamespace()), lambda: None, studio=studio)
    return {(route.method, route.resource.canonical) for route in app.router.routes() if route.method != "HEAD"}


def caddy_to_admin(method: str, path: str) -> bool:
    """Отправит ли Caddy машины сайта этот запрос на машину админки (deploy/uzcloud/caddy/Caddyfile)."""
    text = (ROOT / "deploy" / "uzcloud" / "caddy" / "Caddyfile").read_text(encoding="utf-8")
    sample = re.sub(r"\{[^}]+\}", "1", path)
    for matcher in ("admin", "admin_panel"):
        paths = re.search(rf"^\s*@{matcher} path (.+)$", text, re.M).group(1).split()
        if any(fnmatch.fnmatchcase(sample, pattern) for pattern in paths):
            return True
    news = re.search(r"@admin_news \{\s*method (\w+)\s*path (\S+)\s*\}", text)
    return method == news.group(1) and sample == news.group(2)


class RoutesTest(unittest.TestCase):
    def test_every_route_is_documented_on_its_machine(self) -> None:
        docs = documented()
        for role in ("web", "admin"):
            with self.subTest(role=role):
                served = registered(role) - EVERYWHERE
                self.assertEqual(served - docs[role], set(), "заведён, но не описан в docs/api")
                self.assertEqual(docs[role] - EVERYWHERE - served, set(), "описан в docs/api, но сервер не заводит")
        self.assertEqual(registered("all"), docs["web"] | docs["admin"] | EVERYWHERE)
        self.assertEqual(docs["web"] & docs["admin"], set())
        self.assertTrue(EVERYWHERE <= docs["web"])

    def test_caddy_sends_each_route_to_its_machine(self) -> None:
        for machine, routes in documented().items():
            for method, path in sorted(routes):
                with self.subTest(method=method, path=path):
                    self.assertEqual(caddy_to_admin(method, path), machine == "admin")


# ---------- ответы ----------
class FixedRates:
    async def usd(self) -> Rate:
        return Rate(usd=12650.5, date="2026-12-17", source="nbu", fetched=0.0)


@needs_database
class ResponsesCase(unittest.IsolatedAsyncioTestCase):
    """Настоящие ответы сервера (роль all, студия включена) — по схемам контракта."""

    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.cfg = make_config(root)
        self.cfg.site_dir.mkdir()
        self.cfg.index_file.write_text(PAGE, encoding="utf-8")
        no_delay(self)
        fast = mock.patch("app.studio.form_token.MIN_AGE", 0)
        fast.start()
        self.addCleanup(fast.stop)
        db = await database_for(self)
        storage = Storage(db)
        await storage.init()
        self.store = StudioStore(db)
        self.studio = Studio(self.store, OfflineLLM)
        ctx = StudioContext(store=self.store, studio=self.studio, news=NewsStore(db),
                            wake_worker=lambda: None, wake_news=lambda: None)
        self.client = TestClient(TestServer(create_app(self.cfg, storage, lambda: None, studio=ctx, rates=FixedRates())))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.auth = {"Authorization": "Bearer " + quote(PASSWORD)}

    async def check(self, response, name: str, status: int = 200) -> dict:
        self.assertEqual(response.status, status, await response.text())
        body = await response.json()
        self.assertEqual(errors(body, schema(name)), [], name)
        return body

    async def test_public(self) -> None:
        await self.check(await self.client.get("/api/health"), "health")                          # изнутри
        await self.check(await self.client.get("/api/health", headers={"X-Forwarded-For": "203.0.113.5"}), "health")
        await self.check(await self.client.get("/api/rate"), "rate")
        order = {"id": "order-0001", "brief": {"type": "landing", "name": "Азиз", "phone": "+998 90 123 45 67", "tg": ""},
                 "text": "ТЕХНИЧЕСКОЕ ЗАДАНИЕ", "estimate": {"lo": 3, "hi": 9, "wl": 1, "wh": 2, "over": False},
                 "sentAt": "2026-12-17T10:00:00Z", "website": ""}
        self.assertEqual(errors(order, schema("order-request")), [])                  # так шлёт site/index.html
        await self.check(await self.client.post("/api/order", json=order), "order-response")
        await self.check(await self.client.post("/api/order", json=dict(order, website="x")), "order-response")
        await self.check(await self.client.post("/api/order", json={"id": "x"}), "error", 400)
        await self.check(await self.client.post("/api/event", json={"name": "visit"}), "ok")
        await self.check(await self.client.post("/api/event", json={"name": "?"}), "error", 400)

    async def test_admin(self) -> None:
        await self.check(await self.client.post("/api/publish", data=PAGE), "error", 401)
        await self.check(await self.client.post("/api/publish", data=PAGE, headers=self.auth), "ok")
        await self.check(await self.client.post("/api/publish", data="<p>", headers=self.auth), "error", 400)

    async def test_studio_and_news(self) -> None:
        created = await self.check(await self.client.post("/api/studio/projects", json={"business": "Nur Beauty", "lang": "uz"},
                                                          headers=self.auth), "project-response")
        project = created["project"]
        await StudioWorker(self.studio, self.store, None).process(await self.store.next_job())
        page = await (await self.client.get(f"/sites/{project['slug']}/")).text()
        token = re.search(r'name="wl-form-token" content="([^"]+)"', page).group(1)
        lead = {"name": "Малика", "phone": "+998 90 000 00 00", "message": "Запись", "token": token, "website": ""}
        self.assertEqual(errors(lead, schema("lead-request")), [])
        origin = {"Origin": str(self.client.make_url("")).rstrip("/")}
        await self.check(await self.client.post(f"/api/sites/{project['slug']}/lead", json=lead, headers=origin), "lead-response")
        feed = await self.check(await self.client.get(f"/api/studio/p/{project['token']}/feed"), "studio-feed")
        self.assertTrue(feed["messages"])
        await self.check(await self.client.post("/api/council/login", headers=self.auth), "ok")
        await self.check(await self.client.get("/api/council/state", headers=self.auth), "council-state")
        await self.check(await self.client.get(f"/api/council/feed?project={project['id']}", headers=self.auth), "council-feed")
        await self.check(await self.client.post(f"/api/studio/projects/{project['id']}/rate", json={"rating": 5},
                                                headers=self.auth), "rate-response")
        await self.check(await self.client.post(f"/api/studio/projects/{project['id']}/revise", json={"request": "Синий цвет"},
                                                headers=self.auth), "ok")
        await self.check(await self.client.post("/api/news", json={"title": "Скидка", "body": "До конца года"}, headers=self.auth),
                         "news-response")
        news = await self.check(await self.client.get("/api/news"), "news-list")
        self.assertEqual(news["news"][0]["title"], "Скидка")


if __name__ == "__main__":
    unittest.main()
