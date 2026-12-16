"""HTTP-часть студии: сайты клиентов, заявки с них, страница совета агентов и служебное API."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import unquote, urlsplit

from aiohttp import web

from app.news import NewsStore
from app.studio.agents import AGENTS
from app.studio.pipeline import Studio
from app.studio.form_token import FormTokens
from app.studio.renderer import serve_site, site_csp
from app.studio.spec import slugify
from app.studio.store import Project, ProjectCard, StudioStore

log = logging.getLogger("site.studio")

PAGE = Path(__file__).resolve().parent / "assets" / "council.html"
# Скрипт страницы совета — отдельным файлом: CSP (script-src 'self') встроенные скрипты не выполняет
PAGE_JS = Path(__file__).resolve().parent / "assets" / "council.js"
# Вход в совет агентов: пароль меняется на куки сессии HttpOnly — в браузере пароль не хранится
SESSION_COOKIE = "council_session"
SESSION_PATH = "/api/council"        # куки уходит только API совета, не страницам сайтов клиентов
SESSION_TTL = 12 * 3600
SESSION_MAX = 64                     # столько сессий помним; новая сверх — вытесняет самую старую
# Скрипт страницы совета — с машины админки (/council/* Caddy ведёт туда): на этой странице вводят ADMIN_PASSWORD,
# и машина сайта не должна иметь возможности подменить её скрипт. Странице проекта по ссылке (машина сайта) — своя копия.
ADMIN_JS_PATH, PUBLIC_JS_PATH = "/council/council.js", "/studio/council.js"
LEAD_READ_TIMEOUT = 3.0              # секунд на тело заявки с сайта клиента: форма шлёт меньше 2 КБ
LEAD_READING_PER_IP = 2              # одновременных незаконченных отправок с адреса — читаем до лимитов, поэтому ограничены
SLUG = re.compile(r"^[a-z0-9-]{1,48}$")
TOKEN = re.compile(r"^[A-Za-z0-9_-]{10,40}$")


def _error(status: int, message: str) -> web.Response:
    return web.json_response({"ok": False, "error": message}, status=status)


async def _read_limited(request: web.Request, limit: int) -> bytes | None:
    """Тело запроса целиком, но не больше limit байт. None — тело слишком большое."""
    chunks, size = [], 0
    async for chunk in request.content.iter_chunked(16 * 1024):
        size += len(chunk)
        if size > limit:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


DEFAULT_PORTS = {"http": 80, "https": 443}


def _same_host(scheme: str, netloc: str, host: str) -> bool:
    """Адрес из Origin/Referer (scheme://netloc) указывает на этот сервер (Host). Порт по умолчанию для схемы
    равен отсутствующему: https://codexlab.uz и Host codexlab.uz:443 — один адрес."""
    if scheme not in DEFAULT_PORTS:
        return False
    try:
        theirs, ours = urlsplit(f"//{netloc}"), urlsplit(f"//{host}")
        their_port, our_port = theirs.port or DEFAULT_PORTS[scheme], ours.port or DEFAULT_PORTS[scheme]
    except ValueError:                        # порт не число или вне диапазона
        return False
    return bool(theirs.hostname) and theirs.hostname == ours.hostname and their_port == our_port


def from_site_page(request: web.Request, slug: str) -> bool:
    """Заявка пришла со страницы этого сайта клиента на нашем же адресе.

    Форма сайта шлёт заявку fetch-ом с той же страницы (/sites/<slug>/), а браузер к POST добавляет Origin;
    при нашей Referrer-Policy (strict-origin-when-cross-origin) на тот же адрес идёт и полный Referer.
    Origin должен совпадать с адресом сервера (Host: Caddy передаёт его как есть). Если Origin нет или он «null»
    (строгая политика Referer у браузера), хватает Sec-Fetch-Site: same-origin. Referer, если он есть, должен вести
    на страницу этого же сайта. Отсекает отправку чужими страницами; скрипт подставит любые заголовки, поэтому это
    не замена ловушке и лимитам."""
    host = request.host.lower()
    origin = request.headers.get("Origin", "").strip().lower()
    if origin and origin != "null":
        parts = urlsplit(origin)
        if parts.path not in ("", "/") or not _same_host(parts.scheme, parts.netloc, host):
            return False
    elif request.headers.get("Sec-Fetch-Site", "").lower() != "same-origin":
        return False
    referer = request.headers.get("Referer")
    if referer:
        ref = urlsplit(referer)
        if not _same_host(ref.scheme.lower(), ref.netloc.lower(), host):
            return False
        if not (ref.path == f"/sites/{slug}" or ref.path.startswith(f"/sites/{slug}/")):
            return False
    return True


def _clean(value: Any, limit: int) -> str:
    return " ".join(str(value).split())[:limit] if isinstance(value, (str, int, float)) else ""


class Sessions:
    """Сессии совета агентов в памяти процесса машины админки. Перезапуск — войти снова.
    Хранится хеш значения куки, не оно само."""

    def __init__(self, ttl: float = SESSION_TTL, limit: int = SESSION_MAX, clock: Callable[[], float] = time.monotonic) -> None:
        self.ttl, self.limit, self._clock = ttl, limit, clock
        self._live: dict[str, float] = {}           # sha256 куки → когда истекает

    @staticmethod
    def _key(value: str) -> str:
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    def start(self) -> str:
        now = self._clock()
        for key, until in list(self._live.items()):
            if until <= now:
                del self._live[key]
        while len(self._live) >= self.limit:
            del self._live[next(iter(self._live))]
        value = secrets.token_urlsafe(32)
        self._live[self._key(value)] = now + self.ttl
        return value

    def end(self, value: str | None) -> None:
        if value and len(value) <= 100:
            self._live.pop(self._key(value), None)

    def valid(self, value: str | None) -> bool:
        if not value or len(value) > 100:
            return False
        until = self._live.get(self._key(value))
        return until is not None and until > self._clock()


def agents_payload(stats: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for a in AGENTS:
        s = stats.get(a.id, {})
        lessons = int(s.get("lessons", 0))
        out.append({"id": a.id, "name": a.name, "emoji": a.emoji, "role": a.role, "level": 1 + lessons // 2,
                    "lessons": lessons, "messages": int(s.get("messages", 0)), "projects": int(s.get("projects", 0)),
                    "rating": round(s["score_sum"] / s["score_n"], 2) if s.get("score_n") else None})
    return out


def project_payload(p: Project) -> dict[str, Any]:
    """Проект для совета агентов (админка)."""
    data = card_payload(ProjectCard(id=p.id, token=p.token, slug=p.slug, name=p.name, niche=str(p.brief.get("niche", "")),
                                    style=str(p.brief.get("style", "")), status=p.status, version=p.version, review=p.review,
                                    rating=p.rating, created_at=p.created_at))
    data.update({"token": p.token, "calls": p.calls, "cost_usd": round(p.cost_usd, 3), "error": p.error, "chat_id": p.chat_id})
    return data


def card_payload(c: ProjectCard) -> dict[str, Any]:
    """Проект для страницы хода работ по ссылке: без ссылки-токена, чата, расходов и ошибок."""
    return {"id": c.id, "slug": c.slug, "name": c.name, "status": c.status, "version": c.version, "review": c.review,
            "rating": c.rating, "url": f"/sites/{c.slug}/" if c.version else "", "created_at": c.created_at,
            "style": c.style, "niche": c.niche}


def setup_studio(app: web.Application, *, store: StudioStore, studio: Studio, news: NewsStore | None,
                 check_admin: Callable[[web.Request], Awaitable[web.Response | None]], client_ip: Callable[[web.Request], str],
                 limiter: Callable[[int, float], Any], wake_worker: Callable[[], None], wake_news: Callable[[], None],
                 on_admin_action: Callable[[str], None] = lambda text: None, public: bool = True, admin: bool = True,
                 read_timeout: float = 15.0, form_tokens: FormTokens | None = None, sessions: Sessions | None = None) -> None:
    """Адреса студии. public — для посетителей (сайты клиентов, заявки с них, страница проекта по ссылке, новости),
    admin — совет агентов и служебное API по паролю. На двух машинах первые — на машине сайта, вторые — админки."""
    lead_limit = limiter(5, 600)              # 5 заявок за 10 минут с одного адреса на сайты клиентов
    lead_reading: dict[str, int] = {}         # адрес → сколько его заявок сейчас читается (до лимитов)
    # и 100 в час на один сайт со всех адресов. Считаются только сохранённые заявки. Порог заметно выше того, что
    # успевает один адрес (30 в час), — один отправитель сайт не закроет. Если лимит набран, форма сайта получает
    # отказ и сама предлагает написать владельцу в Telegram или на почту — клиент не теряется.
    site_limit = limiter(100, 3600)
    site_alerts = limiter(1, 3600)            # о лимите сайта — одно сообщение админу в час на сайт
    tokens = form_tokens or FormTokens()       # одноразовые токены формы заявки (form_token.py)
    sessions = sessions or Sessions()          # вход в совет агентов по куки

    def admin_only(handler: Callable[[web.Request], Awaitable[web.StreamResponse]]):
        async def wrapped(request: web.Request) -> web.StreamResponse:
            denied = await check_admin(request)
            return denied if denied is not None else await handler(request)
        return wrapped

    def council_only(handler: Callable[[web.Request], Awaitable[web.StreamResponse]]):
        """API совета: живая сессия (куки после входа) или пароль в Authorization, как у остального служебного API."""
        async def wrapped(request: web.Request) -> web.StreamResponse:
            if sessions.valid(request.cookies.get(SESSION_COOKIE)):
                return await handler(request)
            # Ни сессии, ни пароля (страница открыта, сессия истекла) — не попытка подбора: в лимиты неудач и
            # тревоги не идёт, иначе пять заходов на /council закрыли бы вход владельцу
            if not request.headers.get("Authorization"):
                return _error(401, "Нужен вход.")
            denied = await check_admin(request)
            return denied if denied is not None else await handler(request)
        return wrapped

    # ---------- сайты клиентов ----------
    async def site(request: web.Request) -> web.StreamResponse:
        slug = request.match_info["slug"]
        version = request.match_info.get("version")
        if not SLUG.match(slug):
            raise web.HTTPNotFound()
        html = await store.site_html(slug, int(version) if version else None)
        if html is None:
            raise web.HTTPNotFound()
        return web.Response(text=serve_site(html, tokens.issue(slug)), content_type="text/html", charset="utf-8",
                            headers={"Cache-Control": "no-store", "Content-Security-Policy": site_csp()})

    async def site_redirect(request: web.Request) -> web.StreamResponse:
        slug = request.match_info["slug"]
        if not SLUG.match(slug):
            raise web.HTTPNotFound()
        raise web.HTTPMovedPermanently(f"/sites/{slug}/")

    async def lead(request: web.Request) -> web.Response:
        ip = client_ip(request)
        slug = request.match_info["slug"]
        if not SLUG.match(slug):
            return _error(404, "Сайт не найден.")
        # Заголовки — до базы и до лимитов: чужой запрос ничего не тратит.
        if not from_site_page(request, slug):
            return _error(403, "Заявку можно отправить только со страницы сайта.")
        if lead_limit.blocked(ip):
            return _error(429, "Слишком много заявок. Попробуйте позже.")
        # Тело — до лимитов: в нём токен формы. Поэтому чтение коротко (LEAD_READ_TIMEOUT), а одновременных
        # незаконченных отправок с адреса — не больше LEAD_READING_PER_IP: медленными соединениями не завалить.
        if lead_reading.get(ip, 0) >= LEAD_READING_PER_IP:
            return _error(429, "Слишком много заявок. Попробуйте позже.")
        lead_reading[ip] = lead_reading.get(ip, 0) + 1
        try:
            async with asyncio.timeout(min(read_timeout, LEAD_READ_TIMEOUT)):
                raw = await _read_limited(request, 8 * 1024)
        except TimeoutError:
            return _error(408, "Заявка отправлялась слишком долго.")
        finally:
            lead_reading[ip] -= 1
            if not lead_reading[ip]:
                del lead_reading[ip]
        if raw is None:
            return _error(413, "Заявка слишком большая.")
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return _error(400, "Заявка должна быть в формате JSON.")
        if not isinstance(data, dict):
            return _error(400, "Пустая заявка.")
        trap = bool(data.get("website"))          # скрытое поле: его заполняют только боты
        name, phone, message = _clean(data.get("name"), 80), _clean(data.get("phone"), 30), _clean(data.get("message"), 1000)
        # Ошибка ввода — до токена, лимитов и базы: токен не тратит, базу не трогает
        if not trap and (not name or sum(ch.isdigit() for ch in phone) < 7):
            return _error(400, "Нужны имя и телефон.")
        # Без верного токена страницы (form_token.py) заявка отклоняется и ни один лимит не тратит:
        # скрипт, который шлёт заявки, не открывая сайт, не закроет форму настоящим посетителям.
        used = tokens.take(data.get("token"), slug)
        if used is None:
            return _error(403, "Страница устарела: обновите её и отправьте заявку ещё раз.")
        # Проверка и занятие мест — без await между ними: одновременные запросы не проскочат лимит разом.
        if lead_limit.blocked(ip):
            tokens.release(used)
            return _error(429, "Слишком много заявок. Попробуйте позже.")
        if site_limit.blocked(slug):
            tokens.release(used)
            if not site_alerts.blocked(slug):         # в журнал и админу — раз в час на сайт, не на каждый запрос
                site_alerts.hit(slug)
                log.warning("заявки на сайт %s: лимит %s в час набран, новые отклоняются", slug, site_limit.limit)
                on_admin_action(f"⚠️ Сайт клиента {slug}: {site_limit.limit} заявок за час, новые отклоняются до конца часа.\n"
                                "Похоже на бота. Посетителям форма предлагает написать владельцу напрямую.")
            return _error(429, "Слишком много заявок. Попробуйте позже.")
        ip_stamp, site_stamp = lead_limit.hit(ip), site_limit.hit(slug)
        keep_ip = keep_site = keep_token = False
        try:
            project = await store.card_by_slug(slug)
            if project is None or not project.version:
                return _error(404, "Сайт не найден.")
            if trap:                                  # лимит адреса тратит, лимит сайта — нет; нового токена боту нет
                keep_ip = keep_token = True
                return web.json_response({"ok": True})
            keep_ip = keep_site = keep_token = True
            await store.add_lead(project.id, name, phone, message)
            wake_worker()
            # Новый токен — для следующей заявки с этой же открытой страницы
            return web.json_response({"ok": True, "token": tokens.issue(slug)})
        finally:
            if not keep_site:
                site_limit.undo(slug, site_stamp)
            if not keep_ip:
                lead_limit.undo(ip, ip_stamp)
            if not keep_token:
                tokens.release(used)

    # ---------- страница совета ----------
    def council_html(script: str) -> web.Response:
        html = PAGE.read_text(encoding="utf-8").replace(f'src="{ADMIN_JS_PATH}"', f'src="{script}"', 1)
        return web.Response(text=html, content_type="text/html", charset="utf-8", headers={"Cache-Control": "no-cache"})

    async def council_page(request: web.Request) -> web.StreamResponse:
        return council_html(ADMIN_JS_PATH)

    async def council_js(request: web.Request) -> web.StreamResponse:
        return web.FileResponse(PAGE_JS, headers={"Cache-Control": "no-cache",
                                                  "Content-Type": "text/javascript; charset=utf-8"})

    async def project_page(request: web.Request) -> web.StreamResponse:
        if not TOKEN.match(request.match_info["token"]):
            raise web.HTTPNotFound()
        return council_html(PUBLIC_JS_PATH)

    async def council_login(request: web.Request) -> web.Response:
        """Пароль (в Authorization, с теми же лимитами неудач, что у служебного API) меняется на куки сессии.
        HttpOnly — скрипт страницы её не прочтёт; SameSite=Strict — чужой сайт её не отправит; Secure — только HTTPS."""
        denied = await check_admin(request)
        if denied is not None:
            return denied
        response = web.json_response({"ok": True}, headers={"Cache-Control": "no-store"})
        response.set_cookie(SESSION_COOKIE, sessions.start(), max_age=int(sessions.ttl), path=SESSION_PATH,
                            secure=True, httponly=True, samesite="Strict")
        return response

    async def council_logout(request: web.Request) -> web.Response:
        """Выход: сессия забывается на сервере, куки стирается."""
        sessions.end(request.cookies.get(SESSION_COOKIE))
        response = web.json_response({"ok": True}, headers={"Cache-Control": "no-store"})
        response.del_cookie(SESSION_COOKIE, path=SESSION_PATH, secure=True, httponly=True, samesite="Strict")
        return response

    @council_only
    async def council_state(request: web.Request) -> web.Response:
        projects = await store.list_projects(50)
        return web.json_response({
            "ok": True, "agents": agents_payload(await store.agent_stats()), "projects": [project_payload(p) for p in projects],
            "lessons": (await store.all_lessons(100)), "tasks": (await store.tasks(None, 60)),
        }, headers={"Cache-Control": "no-store"})

    @council_only
    async def council_feed(request: web.Request) -> web.Response:
        try:
            after = int(request.query.get("after", "0"))
            project_id = int(request.query["project"]) if request.query.get("project") else None
        except ValueError:
            return _error(400, "Неверные параметры.")
        tasks = await store.tasks(project_id) if project_id else []
        return web.json_response({"ok": True, "messages": await store.messages(project_id, after, 300), "tasks": tasks},
                                 headers={"Cache-Control": "no-store"})

    async def public_feed(request: web.Request) -> web.Response:
        token = request.match_info["token"]
        project = await store.card_by_token(token) if TOKEN.match(token) else None
        if project is None:
            return _error(404, "Проект не найден.")
        try:
            after = int(request.query.get("after", "0"))
        except ValueError:
            after = 0
        return web.json_response({"ok": True, "project": card_payload(project),
                                  "agents": agents_payload(await store.agent_stats()),
                                  "messages": await store.messages(project.id, after, 300), "tasks": await store.tasks(project.id)},
                                 headers={"Cache-Control": "no-store"})

    # ---------- управление ----------
    async def read_json(request: web.Request, limit: int = 32 * 1024) -> dict[str, Any] | None:
        raw = await _read_limited(request, limit)
        if raw is None:
            return None
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None

    @admin_only
    async def create_project(request: web.Request) -> web.Response:
        data = await read_json(request)
        if data is None or not _clean(data.get("business"), 60):
            return _error(400, "Нужно название бизнеса (business).")
        brief = brief_from(data)
        project = await store.create_project(brief, slugify(brief["business"]))
        wake_worker()
        return web.json_response({"ok": True, "project": project_payload(project)})

    async def _project_from(request: web.Request) -> Project | None:
        try:
            return await store.get(int(request.match_info["id"]))
        except ValueError:
            return None

    @admin_only
    async def revise_project(request: web.Request) -> web.Response:
        project = await _project_from(request)
        data = await read_json(request)
        text = _clean((data or {}).get("request"), 1500)
        if project is None or not project.version:
            return _error(404, "Готовый проект не найден.")
        if not text:
            return _error(400, "Опишите правки (request).")
        await store.update(project.id, pending=text)
        wake_worker()
        return web.json_response({"ok": True})

    @admin_only
    async def rate_project(request: web.Request) -> web.Response:
        project = await _project_from(request)
        data = await read_json(request) or {}
        rating = data.get("rating")
        if project is None or not project.version:
            return _error(404, "Готовый проект не найден.")
        if not isinstance(rating, int) or not 1 <= rating <= 5:
            return _error(400, "Оценка — число от 1 до 5.")
        changed = await studio.rate(project, rating)
        return web.json_response({"ok": True, "lessons_changed": len(changed)})

    # ---------- новости ----------
    @admin_only
    async def post_news(request: web.Request) -> web.Response:
        if news is None:
            return _error(503, "Новости выключены.")
        data = await read_json(request)
        title = _clean((data or {}).get("title"), 120)
        if not title:
            return _error(400, "Нужен заголовок (title).")
        body = str((data or {}).get("body") or "")[:3500]
        news_id = await news.add_news(title, body, str((data or {}).get("url") or ""))
        wake_news()
        ip = client_ip(request)
        log.info("новость %s поставлена в рассылку через API: адрес %s", news_id, ip)
        on_admin_action(f"🔐 Новость № {news_id} поставлена в рассылку через API\nАдрес: {ip}\nЗаголовок: {title}\n\n"
                        "Если это были не вы: смените ADMIN_PASSWORD.")
        return web.json_response({"ok": True, "id": news_id})

    async def list_news(request: web.Request) -> web.Response:
        if news is None:
            return web.json_response({"ok": True, "news": []})
        items = [{"id": n.id, "title": n.title, "body": n.body, "url": n.url, "created_at": n.created_at} for n in await news.latest(10)]
        return web.json_response({"ok": True, "news": items})

    r = app.router
    if public:
        r.add_get(PUBLIC_JS_PATH, council_js)          # страница проекта по ссылке
        r.add_get("/sites/{slug}", site_redirect)
        r.add_get("/sites/{slug}/", site)
        r.add_get(r"/sites/{slug}/v{version:\d{1,4}}", site)
        r.add_post("/api/sites/{slug}/lead", lead)
        r.add_get("/studio/p/{token}", project_page)
        r.add_get("/api/studio/p/{token}/feed", public_feed)
        r.add_get("/api/news", list_news)
    if admin:
        r.add_get("/council", council_page)
        r.add_get(ADMIN_JS_PATH, council_js)           # страница совета: скрипт — только с машины админки
        r.add_post("/api/council/login", council_login)
        r.add_post("/api/council/logout", council_logout)
        r.add_get("/api/council/state", council_state)
        r.add_get("/api/council/feed", council_feed)
        r.add_post("/api/studio/projects", create_project)
        r.add_post(r"/api/studio/projects/{id:\d+}/revise", revise_project)
        r.add_post(r"/api/studio/projects/{id:\d+}/rate", rate_project)
        r.add_post("/api/news", post_news)


def brief_from(data: dict[str, Any]) -> dict[str, Any]:
    """Бриф из присланных данных: только известные поля, всё обрезано по длине."""
    contacts_in = data.get("contacts") if isinstance(data.get("contacts"), dict) else {}
    lang = data.get("lang") if data.get("lang") in ("ru", "uz", "en") else "ru"
    return {"business": _clean(data.get("business"), 60), "niche": _clean(data.get("niche"), 120),
            "description": _clean(data.get("description"), 600), "audience": _clean(data.get("audience"), 300),
            "style": _clean(data.get("style"), 200), "colors": _clean(data.get("colors"), 200), "city": _clean(data.get("city"), 60),
            "lang": lang, "contacts": {k: _clean(contacts_in.get(k), 120) for k in ("phone", "telegram", "instagram", "email", "address", "hours")}}


def bearer_password(request: web.Request) -> str:
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    return unquote(token.strip()) if scheme.lower() == "bearer" else ""


def password_ok(given: str, expected: str) -> bool:
    return bool(expected) and hmac.compare_digest(given.encode("utf-8"), expected.encode("utf-8"))
