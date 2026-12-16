"""HTTP-часть: сайт, приём заявок, публикация текстов и цен сайта из админки (они хранятся в базе)."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import random
import re
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable
from urllib.parse import unquote

from aiohttp import web

from app.config import Config
from app.health import Health
from app.news import NewsStore
from app.rates import RateService
from app import seo
from app.site_content import SiteContent, SiteStore
from app.storage import Storage
from app.studio.pipeline import Studio
from app.studio.store import StudioStore
from app.studio.web import setup_studio

log = logging.getLogger("site.web")

MAX_ORDER_BYTES = 64 * 1024
MAX_PUBLISH_BYTES = 12 * 1024 * 1024
# Неверный пароль администратора: ответ задерживается на AUTH_DELAY_STEP секунд за каждую неудачу с этого адреса
# (вдвое дольше, когда со всех адресов их больше порога тревоги), но не дольше AUTH_DELAY_MAX.
# Одновременно ждут не больше AUTH_MAX_WAITING ответов: сверх этого неверный пароль сразу получает 429.
# Честно: задержка мешает только последовательному подбору — параллельные запросы её не замечают.
# Защищает лимит неудач на адрес (IPv6 — на сеть /48) и длинный случайный ADMIN_PASSWORD (16+ символов).
AUTH_DELAY_STEP = 0.5
AUTH_DELAY_MAX = 3.0
AUTH_MAX_WAITING = 20
AUTH_MIN_PASSWORD = 16             # короче — предупреждение в журнале при запуске
AUTH_TOTAL_CAP = 10_000            # сколько неверных паролей за час помним со всех адресов: память не растёт без конца
_auth_sleep = asyncio.sleep           # задержка неверного ответа; своё имя — чтобы проверки подменяли только её
MAX_TEXT_CHARS = 20_000
READ_TIMEOUT = 15.0        # секунд на тело заявки: медленная отправка не держит место в лимитах дольше
BRAND_FILE = re.compile(r"[a-z0-9-]{1,40}\.(png|svg|ico)")    # файлы site/brand, которые сервер отдаёт как есть
# Файлы подтверждения прав на сайт в корне сайта: Google Search Console, Яндекс Вебмастер, Bing и ключ IndexNow
VERIFY_FILE = r"(?:google[0-9a-f]{16}\.html|yandex_[0-9a-f]{16}\.html|BingSiteAuth\.xml|[0-9a-f]{32}\.txt)"
VERIFY_TYPES = {".html": "text/html", ".xml": "application/xml", ".txt": "text/plain"}
PROJECTS = {"landing": "Лендинг", "corp": "Сайт компании", "shop": "Интернет-магазин",
            "app": "Веб-сервис с кабинетом", "bot": "Telegram-бот"}
CLIENT_ID = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
ORDER_PER_IP = 5           # заявок за 10 минут с одного адреса (попадания в ловушку тоже)
ORDER_HARD = 600           # новых заявок в час со всех адресов: дальше приём закрывается, пока поток не спадёт
ORDER_TRAP = "website"     # скрытое поле формы: человек его не видит и не заполняет, бот заполняет
# Шаги воронки. «order» сайт прислать не может: его считает сам сервер, когда заявка сохранена.
SITE_EVENTS = ("visit", "brief_start", "brief_done")
TASHKENT = timezone(timedelta(hours=5))


@dataclass
class StudioContext:
    """Всё, что нужно HTTP-части студии и новостей."""

    store: StudioStore
    studio: Studio
    news: NewsStore | None
    wake_worker: Callable[[], None]
    wake_news: Callable[[], None]
    claude: bool = False


def today() -> str:
    """Сегодняшняя дата по Ташкенту: статистика считается по местным суткам."""
    return datetime.now(TASHKENT).strftime("%Y-%m-%d")

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "X-Frame-Options": "DENY",
    # Шрифты — с Google Fonts; картинки проектов — внутри страницы; на «О нас» — встроенная карта Google (frame-src).
    # Встроенных скриптов здесь не разрешено: страницу сайта сервер отдаёт со своим CSP — с хешами её скриптов
    # (site_page_csp), поэтому чужой код, подставленный в страницу или в атрибуты on…=, браузер не выполнит.
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; font-src https://fonts.gstatic.com; "
        "img-src 'self' data:; connect-src 'self'; frame-src https://www.google.com https://maps.google.com; "
        "frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
    ),
}


# Встроенный <script> без type или с type JavaScript. JSON-блоки (application/json, ld+json) браузер не выполняет.
_INLINE_SCRIPT = re.compile(r"<script(\s[^>]*)?>(.*?)</script\s*>", re.IGNORECASE | re.DOTALL)
_SCRIPT_TYPE = re.compile(r"""\btype\s*=\s*["']?([^"'\s>]+)""", re.IGNORECASE)
_JS_TYPES = {"", "text/javascript", "application/javascript", "module"}


def inline_script_hashes(html: str) -> list[str]:
    """Хеши 'sha256-…' всех исполняемых встроенных скриптов страницы — для script-src в CSP."""
    hashes: list[str] = []
    for match in _INLINE_SCRIPT.finditer(html):
        attrs, code = match.group(1) or "", match.group(2)
        kind = _SCRIPT_TYPE.search(attrs)
        if (kind.group(1).lower() if kind else "") not in _JS_TYPES or re.search(r"\bsrc\s*=", attrs, re.IGNORECASE):
            continue
        digest = "'sha256-" + base64.b64encode(hashlib.sha256(code.encode("utf-8")).digest()).decode("ascii") + "'"
        if digest not in hashes:
            hashes.append(digest)
    return hashes


def site_page_csp(html: str) -> str:
    """CSP страницы сайта: как в SECURITY_HEADERS, но script-src разрешает только её собственные скрипты по хешам."""
    hashes = " ".join(inline_script_hashes(html))
    return SECURITY_HEADERS["Content-Security-Policy"].replace(
        "script-src 'self';", f"script-src 'self' {hashes};" if hashes else "script-src 'self';", 1)


class RateLimiter:
    """Не больше `limit` событий за `window` секунд на один ключ (обычно IP-адрес)."""

    SWEEP_FROM = 1024                                  # с какого числа ключей начинаем убирать ключи с истёкшими событиями

    def __init__(self, limit: int, window: float, clock: Callable[[], float] = time.monotonic) -> None:
        self.limit, self.window, self._clock = limit, window, clock
        self._hits: dict[str, deque[float]] = {}
        self._sweep_at = self.SWEEP_FROM

    def _live(self, key: str) -> int:
        """Сколько событий ключа ещё в окне. Проверка не заводит новых ключей, а истёкший ключ удаляет."""
        hits = self._hits.get(key)
        if hits is None:
            return 0
        edge = self._clock() - self.window
        while hits and hits[0] <= edge:
            hits.popleft()
        if not hits:
            del self._hits[key]
        return len(hits)

    def blocked(self, key: str) -> bool:
        return self._live(key) >= self.limit

    def count(self, key: str) -> int:
        return self._live(key)

    def hit(self, key: str) -> float:
        stamp = self._clock()
        self._live(key)
        self._hits.setdefault(key, deque()).append(stamp)
        # Уборка ключей с истёкшими событиями — когда словарь вырос вдвое с прошлой уборки: в среднем O(1) на событие.
        if len(self._hits) >= self._sweep_at:
            for stale in list(self._hits):
                self._live(stale)
            self._sweep_at = max(self.SWEEP_FROM, 2 * len(self._hits))
        return stamp

    def undo(self, key: str, stamp: float) -> None:
        """Вернуть место, занятое hit() (stamp — её ответ): запрос, ради которого его заняли, отклонён.
        Снимается именно эта отметка; если она уже ушла из окна — ничего: чужие отметки не трогаем."""
        hits = self._hits.get(key)
        if hits:
            try:
                hits.remove(stamp)
            except ValueError:
                pass
            if not hits:
                del self._hits[key]


async def _read_limited(request: web.Request, limit: int) -> bytes | None:
    """Читает тело запроса целиком, но не больше limit байт. None — тело слишком большое."""
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.content.iter_chunked(64 * 1024):
        size += len(chunk)
        if size > limit:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


def _json_error(status: int, message: str) -> web.Response:
    return web.json_response({"ok": False, "error": message}, status=status)


def _clean(value: object, limit: int) -> str:
    return " ".join(str(value).split())[:limit] if isinstance(value, (str, int, float)) else ""


def _is_loopback(address: str | None) -> bool:
    try:
        return ipaddress.ip_address(address or "").is_loopback
    except ValueError:
        return False


def _parse_ip(address: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        ip = ipaddress.ip_address(address.strip())
    except ValueError:
        return None
    return ip.ipv4_mapped if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped else ip


def _internal(request: web.Request) -> bool:
    """Запрос изнутри: не через прокси и с адреса этой машины или частной сети.

    Caddy всегда ставит X-Forwarded-For (deploy/uzcloud/caddy/Caddyfile), поэтому посетитель из интернета сюда
    не попадёт даже через Caddy на этой же машине. Изнутри — проверки выкладки и watch.sh (curl на 127.0.0.1 и на
    частный адрес машины админки), HEALTHCHECK образа."""
    if request.headers.get("X-Forwarded-For") is not None or request.headers.get("Forwarded") is not None:
        return False
    ip = _parse_ip(request.remote or "")
    return ip is not None and (ip.is_loopback or ip.is_private)


def _rate_key(address: str) -> str:
    """Ключ для ограничений частоты. IPv6 считаем по сети /64: провайдер выдаёт её целиком одному клиенту,
    и иначе можно было бы обходить лимиты (и подбирать пароль), просто меняя адрес внутри своей сети."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return address
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped:                           # ::ffff:1.2.3.4 — это обычный IPv4-клиент
            return str(ip.ipv4_mapped)
        return str(ipaddress.ip_network(f"{ip}/64", strict=False))
    return str(ip)


def _from_trusted(address: str | None, trusted: tuple[str, ...]) -> bool:
    ip = _parse_ip(address or "")
    return ip is not None and any(ip in ipaddress.ip_network(net, strict=False) for net in trusted
                                  if ipaddress.ip_network(net, strict=False).version == ip.version)


def client_ip(request: web.Request, trust_proxy: bool, trusted: tuple[str, ...] = ()) -> str:
    """Адрес клиента — ключ для ограничений частоты."""
    # X-Forwarded-For читаем, только если запрос пришёл от своего прокси: на этой же машине (Caddy)
    # или с машины из TRUSTED_PROXIES (Caddy машины сайта для машины админки). Иначе, если сервер случайно открыт
    # наружу напрямую, клиент подставил бы любой адрес и обошёл все лимиты.
    if trust_proxy and (_is_loopback(request.remote) or _from_trusted(request.remote, trusted)):
        forwarded = request.headers.get("X-Forwarded-For", "")
        if forwarded:
            # Берём последний адрес: его дописал наш собственный прокси. Первые значения клиент может подделать.
            return _rate_key(forwarded.split(",")[-1].strip())
    return _rate_key(request.remote or "unknown")


def _auth_key(rate_key: str) -> str:
    """Ключ лимита неудач входа: IPv6 — по сети /48. Провайдер нередко выдаёт клиенту /48 — это 65 536 сетей /64,
    и по /64 подбор пароля шёл бы в 65 536 раз быстрее. IPv4 и прочее — как в client_ip."""
    try:
        net = ipaddress.ip_network(rate_key, strict=False)
    except ValueError:
        return rate_key
    if net.version == 6 and net.prefixlen > 48:
        return str(net.supernet(new_prefix=48))
    return rate_key


def _network(key: str) -> str:
    """Сеть адреса для журнала: IPv4 — /24, IPv6 — /64 (ключ лимита уже такой). Полный адрес в журнал не пишем."""
    try:
        return str(ipaddress.ip_network(f"{key}/24", strict=False)) if "/" not in key else key
    except ValueError:
        return "?"


def _estimate_text(estimate: object) -> str:
    """«3–9 млн сум, 1–2 нед.» из чисел, которые прислал сайт. Чужие строки сюда не попадают."""
    if not isinstance(estimate, dict):
        return ""
    try:
        lo, hi, wl, wh = (float(estimate[k]) for k in ("lo", "hi", "wl", "wh"))
    except (KeyError, TypeError, ValueError):
        return ""
    number = lambda x: f"{x:g}".replace(".", ",")
    return f"{number(lo)}–{number(hi)} млн сум, {number(wl)}–{number(wh)} нед."


def create_app(cfg: Config, storage: Storage, on_new_order: Callable[[], None],
               bot_enabled: bool = False, studio: StudioContext | None = None,
               rates: RateService | None = None, on_site_changed: Callable[[], None] = lambda: None,
               on_admin_action: Callable[[str], None] = lambda text: None,
               site: SiteContent | None = None, tasks: Health | None = None,
               order_per_ip: int = ORDER_PER_IP, order_hard: int = ORDER_HARD,
               read_timeout: float = READ_TIMEOUT) -> web.Application:
    # Страница сайта: вёрстка из site/index.html, тексты и цены — последняя публикация из админки в базе.
    site = site or SiteContent(cfg.index_file, SiteStore(storage.db))
    order_limit = RateLimiter(limit=order_per_ip, window=600)  # с одного адреса за 10 минут (и попаданий в ловушку)
    # Со всех адресов считаются только новые заявки, прошедшие проверки: ловушка, дубли и отказы общий счётчик не тратят.
    # Потолок высокий: он защищает базу и чат от бота со сменой адресов, но не даёт дёшево выключить приём настоящих
    # заявок. Бот с десятками адресов может набрать и его — без капчи это остаётся. О наплыве ниже потолка заявки
    # приходят в чат сводкой (Notifier в app/bot.py), а не по одной.
    order_total = RateLimiter(limit=order_hard, window=3600)
    order_closed_alert = RateLimiter(limit=1, window=3600)  # о закрытом приёме — одно сообщение в час
    trap_log = RateLimiter(limit=1, window=600)            # о ловушке — в журнал не чаще раза в 10 минут
    trapped = {"count": 0, "last_number": 0, "loaded": False}
    auth_fails = RateLimiter(limit=5, window=900)         # 5 неверных паролей за 15 минут с адреса (IPv6 — с сети /48)
    auth_crowded = RateLimiter(limit=2, window=3600)      # а во время подбора со многих адресов — 2 в час
    auth_total = RateLimiter(limit=30, window=3600)       # 30 в час со всех адресов — тревога, задержка и строже лимит
                                                          # на адрес; верный пароль это не задевает
    auth_alerts = RateLimiter(limit=10, window=3600)      # о неверном пароле — не больше 10 сообщений в час, чтобы не засыпать чат
    auth_alarm = RateLimiter(limit=1, window=3600)        # о подборе со многих адресов — одно сообщение в час
    auth_waiting = [0]                                    # сколько неверных паролей сейчас ждут ответа
    event_limit = RateLimiter(limit=30, window=600)       # счётчик воронки: до 30 событий за 10 минут с адреса

    if cfg.publish_enabled and len(cfg.admin_password) < AUTH_MIN_PASSWORD:
        log.warning("ADMIN_PASSWORD короче %s символов: задайте длинный случайный пароль", AUTH_MIN_PASSWORD)

    @web.middleware
    async def headers(request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]):
        try:
            response = await handler(request)
        except web.HTTPException as exc:      # 404 и подобные тоже получают защитные заголовки
            for key, value in SECURITY_HEADERS.items():
                exc.headers.setdefault(key, value)
            raise
        for key, value in SECURITY_HEADERS.items():
            response.headers.setdefault(key, value)
        return response

    page_cache: dict[object, object] = {}

    async def load_page() -> tuple[str, seo.PageMeta, float] | None:
        """Страница и её настройки для поисковиков. Новая — после релиза (файл) или публикации из админки (база)."""
        live = await site.page()
        if live is None:
            return None
        if page_cache.get("key") != live.key:
            page_cache.clear()
            page_cache.update(key=live.key)
        return live.text, live.meta, live.modified

    def site_base(request: web.Request, meta: seo.PageMeta | None) -> str:
        """Адрес сайта для robots.txt и sitemap.xml: из админки («Адрес сайта»), иначе PUBLIC_URL, иначе адрес запроса."""
        if meta is not None and meta.site:
            return meta.site
        return cfg.public_url or f"https://{request.host}"

    verify = dict(cfg.search_verify)

    async def index(request: web.Request) -> web.StreamResponse:
        """Страница сайта на языке: «/», «/examples», «/prices», «/about», «/partners», «/brief» и «?lang=uz|en».
        Один файл site/index.html; по адресу остаются только блоки этой страницы (app/seo.py)."""
        name = seo.page_of_path(request.path)
        if request.path not in ("/", "/index.html") and request.path.endswith("/"):
            raise web.HTTPMovedPermanently(seo.PAGES[name] + (f"?{request.query_string}" if request.query_string else ""))
        lang = request.query.get("lang", "")
        lang = lang if lang in seo.LANGS else seo.LANGS[0]
        loaded = await load_page()
        if loaded is None:
            return web.Response(status=503, text="Сайт ещё не загружен: положите index.html в папку site.")
        page, meta, _ = loaded
        variant = page_cache.get((name, lang))
        if not isinstance(variant, tuple):
            html = seo.localize_page(page, lang, meta, verify, name)
            body = html.encode("utf-8")
            variant = page_cache[(name, lang)] = (body, '"' + hashlib.sha256(body).hexdigest()[:32] + '"', site_page_csp(html))
        body, etag, csp = variant
        headers = {"Cache-Control": "no-cache", "ETag": etag, "Content-Security-Policy": csp}
        if etag in request.headers.get("If-None-Match", ""):    # страница не менялась — браузер берёт свою копию
            return web.Response(status=304, headers=headers)
        return web.Response(body=body, content_type="text/html", charset="utf-8", headers=headers)

    async def robots(request: web.Request) -> web.Response:
        loaded = await load_page()
        text = seo.robots_txt(site_base(request, loaded[1] if loaded else None))
        return web.Response(text=text, content_type="text/plain", charset="utf-8", headers={"Cache-Control": "public, max-age=3600"})

    async def sitemap(request: web.Request) -> web.Response:
        loaded = await load_page()
        xml = seo.sitemap_xml(site_base(request, loaded[1] if loaded else None), loaded[2] if loaded else None,
                              loaded[1].hidden if loaded else frozenset())
        return web.Response(text=xml, content_type="application/xml", charset="utf-8", headers={"Cache-Control": "public, max-age=3600"})

    async def brand(request: web.Request) -> web.StreamResponse:
        """Логотипы, значки и картинка-превью из site/brand: только плоские имена png/svg/ico, без подпапок."""
        name = request.match_info.get("name", "favicon.ico")
        path = cfg.site_dir / "brand" / name
        if not BRAND_FILE.fullmatch(name) or not path.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(path, headers={"Cache-Control": "public, max-age=86400"})

    async def verify_file(request: web.Request) -> web.StreamResponse:
        """Файл подтверждения (Search Console, Вебмастер, Bing) или ключ IndexNow: лежит в site/verify, отдаётся из корня."""
        path = cfg.site_dir / "verify" / request.match_info["name"]
        if not path.is_file():
            raise web.HTTPNotFound()
        kind = VERIFY_TYPES[path.suffix]
        return web.FileResponse(path, headers={"Cache-Control": "no-cache", "Content-Type": f"{kind}; charset=utf-8"})

    async def health(request: web.Request) -> web.Response:
        # Снаружи — только «жив» и имя приложения (по нему site/index.html узнаёт свой сервер заявок).
        # Роль машины, публикация, бот, студия и фоновые задачи — только изнутри (_internal).
        if not _internal(request):
            return web.json_response({"app": "codexlab-site", "ok": True}, headers={"Cache-Control": "no-store"})
        live = await site.page()
        data = {"app": "codexlab-site", "ok": True, "role": cfg.role, "publish": cfg.publish_enabled, "bot": bot_enabled,
                "site": live.source if live else "none"}
        if studio is not None:
            data["studio"] = "claude" if studio.claude else "offline"
        if tasks is not None:                 # фоновые задачи: ok, stale (бот давно без связи) или down (остановилась)
            data["tasks"] = tasks.snapshot()
        return web.json_response(data, headers={"Cache-Control": "no-store"})

    async def rate(request: web.Request) -> web.Response:
        """Курс доллара для цен в USD на сайте. Сервер сам ходит на nbu.uz и кеширует ответ."""
        found = await rates.usd() if rates is not None else None
        if found is None:
            return _json_error(503, "Курс сейчас недоступен.")
        return web.json_response({"ok": True, "usd": round(found.usd, 2), "date": found.date, "source": found.source},
                                 headers={"Cache-Control": "public, max-age=600"})

    async def check_admin(request: web.Request) -> web.Response | None:
        """Пароль администратора для служебного API. None — пускаем."""
        ip = client_ip(request, cfg.trust_proxy, cfg.trusted_proxies)
        if not cfg.publish_enabled:
            return _json_error(403, "Не задан ADMIN_PASSWORD.")
        key = _auth_key(ip)
        # Лимит на адрес — до сравнения пароля: иначе во время блокировки подбор всё равно отличал бы верный пароль.
        # Общего запрета на вход нет: чужие попытки с других адресов не должны закрывать вход владельцу.
        # Во время подбора со многих адресов лимит на адрес строже: 2 неудачи в час.
        if auth_fails.blocked(key) or (auth_total.blocked("all") and auth_crowded.blocked(key)):
            return _json_error(429, "Слишком много попыток. Подождите и попробуйте позже.")
        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        password = unquote(token.strip()) if scheme.lower() == "bearer" else ""
        if hmac.compare_digest(password.encode("utf-8"), cfg.admin_password.encode("utf-8")):
            return None
        auth_fails.hit(key)
        auth_crowded.hit(key)
        if auth_total.count("all") < AUTH_TOTAL_CAP:
            auth_total.hit("all")
        log.warning("%r: неверный пароль администратора, адрес %s", request.path, ip)
        tries = auth_total.count("all")
        crowded = tries >= auth_total.limit                  # подбор со многих адресов: тревога и задержка вдвое
        if not auth_alerts.blocked("all") and not crowded:
            auth_alerts.hit("all")
            quiet = "\nДальше в этот час — только сообщение о подборе со многих адресов." if auth_alerts.blocked("all") else ""
            on_admin_action(f"⚠️ Неверный пароль администратора\nДействие: {request.method} {request.path}\n"
                            f"Адрес: {ip}\nНеверных за час: {tries}, порог тревоги — {auth_total.limit}{quiet}")
        if crowded and not auth_alarm.blocked("all"):
            auth_alarm.hit("all")
            log.warning("подбор пароля администратора: %s неверных за час со всех адресов", tries)
            on_admin_action(f"🚨 Подбор пароля администратора: {tries} неверных попыток за час.\n"
                            "Вход открыт для верного пароля; неверные ответы замедлены, частые адреса получают отказ. "
                            "Если пароль мог утечь — смените ADMIN_PASSWORD.")
        # Задержка растёт с числом неудач этого адреса и ограничена сверху; число ждущих ответов тоже ограничено,
        # чтобы подбор не держал открытыми сколько угодно соединений.
        if auth_waiting[0] >= AUTH_MAX_WAITING:
            return _json_error(429, "Слишком много попыток. Попробуйте позже.")
        delay = min(AUTH_DELAY_MAX, AUTH_DELAY_STEP * auth_fails.count(key) * (2 if crowded else 1))
        if delay > 0:
            auth_waiting[0] += 1
            try:
                await _auth_sleep(delay)
            finally:
                auth_waiting[0] -= 1
        return _json_error(401, "Неверный пароль.")

    async def fake_number() -> int:
        """Номер для ответа ловушке: правдоподобный (чуть больше последнего настоящего), но не номер настоящей заявки.
        Последний номер берётся из базы один раз, дальше — из ответов на настоящие заявки."""
        if not trapped["loaded"]:
            try:
                trapped["last_number"] = max(trapped["last_number"], await storage.max_number())
                trapped["loaded"] = True
            except Exception:                     # база недоступна — ловушке хватит и примерного номера
                log.warning("ловушка: не удалось узнать последний номер заявки", exc_info=True)
        return trapped["last_number"] + random.randint(1, 3)

    async def order(request: web.Request) -> web.Response:
        ip = client_ip(request, cfg.trust_proxy, cfg.trusted_proxies)
        # Места в лимитах занимаются сразу, до первого await: иначе одновременные запросы с придержанным телом
        # прошли бы проверку все разом. Отклонённый запрос место возвращает (undo).
        if order_limit.blocked(ip):
            return _json_error(429, "Слишком много заявок. Попробуйте позже.")
        ip_stamp = order_limit.hit(ip)
        if order_total.blocked("all"):
            order_limit.undo(ip, ip_stamp)
            if not order_closed_alert.blocked("all"):
                order_closed_alert.hit("all")
                log.warning("приём заявок закрыт: %s новых заявок за час", order_total.count("all"))
                on_admin_action(f"🚨 Приём заявок с сайта закрыт: {order_total.limit} новых заявок за час.\n"
                                "Похоже на бота. Откроется, когда поток спадёт. Клиенты видят просьбу попробовать позже или написать вам.")
            return _json_error(429, "Приём временно перегружен. Попробуйте позже или напишите нам.")
        total_stamp = order_total.hit("all")
        keep_ip = keep_total = False
        try:
            if (request.content_length or 0) > MAX_ORDER_BYTES:
                return _json_error(413, "Заявка слишком большая.")
            try:
                async with asyncio.timeout(read_timeout):
                    raw = await _read_limited(request, MAX_ORDER_BYTES)
            except TimeoutError:
                return _json_error(408, "Заявка отправлялась слишком долго.")
            if raw is None:
                return _json_error(413, "Заявка слишком большая.")
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                return _json_error(400, "Заявка должна быть в формате JSON.")
            if not isinstance(data, dict) or not isinstance(data.get("brief"), dict):
                return _json_error(400, "В заявке нет ответов клиента.")
            if data.get(ORDER_TRAP):              # ловушка: ответ как обычно, но заявку не сохраняем и не шлём
                keep_ip = True
                trapped["count"] += 1
                if not trap_log.blocked("all"):
                    trap_log.hit("all")
                    log.info("заявка с заполненной ловушкой отброшена, сеть %s; всего с запуска: %s",
                             _network(ip), trapped["count"])
                return web.json_response({"ok": True, "number": await fake_number()})

            brief = data["brief"]
            client_id = data.get("id") if isinstance(data.get("id"), str) else ""
            text = data.get("text") if isinstance(data.get("text"), str) else ""
            name = _clean(brief.get("name"), 80)
            phone = _clean(brief.get("phone"), 30)
            telegram = _clean(brief.get("tg"), 40).lstrip("@")
            if not CLIENT_ID.match(client_id):
                return _json_error(400, "У заявки нет номера.")
            if not text.strip() or len(text) > MAX_TEXT_CHARS:
                return _json_error(400, "Текст ТЗ пустой или слишком длинный.")
            if not name:
                return _json_error(400, "Не указано имя.")
            if sum(ch.isdigit() for ch in phone) < 9 and not re.fullmatch(r"[A-Za-z0-9_]{4,32}", telegram):
                return _json_error(400, "Нужен телефон или ник в Telegram.")

            keep_ip = True
            number, created = await storage.add_order(
                client_id=client_id, name=name, phone=phone, telegram=telegram,
                project=PROJECTS.get(str(brief.get("type")), "Проект"), estimate=_estimate_text(data.get("estimate")),
                text=text.strip(), brief_json=json.dumps(brief, ensure_ascii=False)[:MAX_ORDER_BYTES],
            )
            trapped["last_number"] = max(trapped["last_number"], number)
            if created:                           # дубль общий счётчик не тратит
                keep_total = True
                log.info("заявка сохранена: номер %s", number)   # без имени и контактов: в журнал они не попадают
                await storage.bump("order", today())
                on_new_order()
            return web.json_response({"ok": True, "number": number})
        finally:
            if not keep_total:
                order_total.undo("all", total_stamp)
            if not keep_ip:
                order_limit.undo(ip, ip_stamp)

    async def event(request: web.Request) -> web.Response:
        """Счётчик воронки. Хранится только число событий за день: ни адреса, ни устройства не записываются."""
        ip = client_ip(request, cfg.trust_proxy, cfg.trusted_proxies)
        if event_limit.blocked(ip):
            return _json_error(429, "Слишком много событий.")
        raw = await _read_limited(request, 1024)
        try:
            data = json.loads(raw.decode("utf-8")) if raw is not None else None
        except (UnicodeDecodeError, json.JSONDecodeError):
            data = None
        name = data.get("name") if isinstance(data, dict) else None
        if name not in SITE_EVENTS:
            return _json_error(400, "Неизвестное событие.")
        event_limit.hit(ip)
        await storage.bump(name, today())
        return web.json_response({"ok": True})

    async def publish(request: web.Request) -> web.Response:
        if not cfg.publish_enabled:
            return _json_error(403, "Публикация выключена: не задан ADMIN_PASSWORD.")
        denied = await check_admin(request)
        if denied is not None:
            return denied
        if (request.content_length or 0) > MAX_PUBLISH_BYTES:
            return _json_error(413, "Страница слишком большая.")
        raw = await _read_limited(request, MAX_PUBLISH_BYTES)
        if raw is None:
            return _json_error(413, "Страница слишком большая.")
        try:
            html = raw.decode("utf-8")
        except UnicodeDecodeError:
            return _json_error(400, "Страница должна быть в кодировке UTF-8.")
        if not html.lstrip()[:15].lower().startswith("<!doctype html") or 'id="site-js"' not in html or 'id="site-data"' not in html:
            return _json_error(400, "Это не страница сайта.")

        try:
            number, whole = await site.publish(html)
        except ValueError:
            return _json_error(400, "В странице нет данных сайта.")
        ip = client_ip(request, cfg.trust_proxy, cfg.trusted_proxies)
        digest = hashlib.sha256(raw).hexdigest()[:12]
        kept = "страница целиком" if whole else "только тексты и цены: админка была открыта на прежней версии сайта"
        log.info("сайт обновлён из админки: публикация №%s (%s), адрес %s, %s байт, sha256 %s", number, kept, ip, len(raw), digest)
        on_admin_action(f"🔐 Сайт опубликован из админки\nПубликация №{number}: {kept}\nАдрес: {ip}\n"
                        f"Размер: {len(raw)} байт, sha256 {digest}\n\nЕсли это были не вы: смените ADMIN_PASSWORD и верните "
                        f"прежнюю публикацию (python -m app.site_versions).")
        on_site_changed()                     # сообщить поисковикам о новой версии
        return web.json_response({"ok": True})

    # Роль (ROLE): web отвечает только посетителям, admin — только админке и служебному API, all — на всё.
    # На двух машинах Caddy машины сайта пересылает адреса админки на машину админки (deploy/uzcloud/caddy/Caddyfile);
    # здесь чужие адреса даже не заведены — промах в Caddy даст 404, а не админку снаружи.
    public, admin = cfg.role in ("all", "web"), cfg.role in ("all", "admin")
    app = web.Application(middlewares=[headers], client_max_size=MAX_PUBLISH_BYTES + 1024)
    app.router.add_get("/api/health", health)
    if public:
        app.router.add_get("/", index)
        app.router.add_get("/index.html", index)
        for path in seo.PAGES.values():          # страницы сайта; «/prices/» ведёт на «/prices»
            if path != "/":
                app.router.add_get(path, index)
                app.router.add_get(path + "/", index)
        app.router.add_get("/robots.txt", robots)
        app.router.add_get("/sitemap.xml", sitemap)
        app.router.add_get("/{name:" + VERIFY_FILE + "}", verify_file)
        app.router.add_get("/brand/{name}", brand)
        app.router.add_get("/favicon.ico", brand)
        app.router.add_get("/api/rate", rate)
        app.router.add_post("/api/order", order)
        app.router.add_post("/api/event", event)
    if admin:
        app.router.add_post("/api/publish", publish)
    if studio is not None:
        setup_studio(app, store=studio.store, studio=studio.studio, news=studio.news,
                     check_admin=check_admin, client_ip=lambda request: client_ip(request, cfg.trust_proxy, cfg.trusted_proxies),
                     limiter=lambda limit, window: RateLimiter(limit, window), read_timeout=read_timeout, wake_worker=studio.wake_worker,
                     wake_news=studio.wake_news, on_admin_action=on_admin_action, public=public, admin=admin)
    return app

