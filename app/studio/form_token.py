"""Одноразовый подписанный токен формы заявки на сайте клиента.

Страницу сайта (/sites/<slug>/) сервер отдаёт с токеном в <meta name="wl-form-token">; форма шлёт его вместе
с заявкой. Токен подписан ключом процесса (HMAC-SHA256), привязан к сайту, живёт MAX_AGE секунд и годится один
раз. Скрипт, который шлёт заявки, не открывая страницу, токена не имеет: такой запрос отклоняется до лимитов и
лимит сайта (100 заявок в час) не тратит. Заполнить форму быстрее MIN_AGE секунд после загрузки страницы человек
не успевает — такой токен тоже не годится.

Честно: это не капча. Бот, который сначала скачивает страницу, токен получит — его держат лимиты на адрес
и на сайт. Против такого бота нужна капча (например, Cloudflare Turnstile) — по решению владельца.

Ключ — случайный при каждом запуске: после перезапуска старые токены не подходят, форма получает отказ и
предлагает написать владельцу в Telegram или на почту; обновлённая страница отправляет заявку как обычно.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time
from typing import Callable

MIN_AGE = 3.0              # секунд от загрузки страницы до заявки: быстрее человек форму не заполнит
MAX_AGE = 6 * 3600.0       # столько живёт токен: вкладка со страницей могла долго быть открыта
MAX_USED = 50_000          # сколько использованных токенов помним: память не растёт без конца


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


class FormTokens:
    def __init__(self, key: bytes | None = None, *, min_age: float | None = None, max_age: float | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        self._key = key or secrets.token_bytes(32)
        self.min_age = MIN_AGE if min_age is None else min_age
        self.max_age = MAX_AGE if max_age is None else max_age
        self._clock = clock
        self._used: dict[str, float] = {}       # подпись использованного токена → когда он истечёт сам

    def _sign(self, body: str) -> str:
        return _b64(hmac.new(self._key, body.encode("ascii"), hashlib.sha256).digest())

    def issue(self, slug: str) -> str:
        """Новый токен для формы сайта slug."""
        body = f"{slug}.{int(self._clock())}.{_b64(secrets.token_bytes(12))}"
        return f"{body}.{self._sign(body)}"

    def take(self, token: object, slug: str) -> str | None:
        """Проверяет токен и сразу помечает его использованным. Ответ — ключ для release(); None — токен не годится.

        Помечается до первого await обработчика: два одновременных запроса с одним токеном не пройдут оба."""
        if not isinstance(token, str) or len(token) > 200 or not token.isascii():
            return None
        body, _, signature = token.rpartition(".")
        parts = body.split(".")
        if len(parts) != 3 or parts[0] != slug or not hmac.compare_digest(signature, self._sign(body)):
            return None
        try:
            issued = int(parts[1])
        except ValueError:
            return None
        now = self._clock()
        age = now - issued
        if not self.min_age <= age <= self.max_age or signature in self._used:
            return None
        self._forget_expired(now)
        self._used[signature] = issued + self.max_age
        return signature

    def release(self, key: str) -> None:
        """Вернуть токен: заявку с ним отклонили (нет имени, тело не прочиталось) — человек исправит и отправит снова."""
        self._used.pop(key, None)

    def _forget_expired(self, now: float) -> None:
        if len(self._used) < MAX_USED:
            return
        for key, expires in list(self._used.items()):
            if expires < now:
                del self._used[key]
        # Все ещё живы (поток заявок огромный) — забываем самые старые: их токены уже почти истекли
        while len(self._used) >= MAX_USED:
            del self._used[next(iter(self._used))]
