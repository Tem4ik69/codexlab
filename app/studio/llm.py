"""Доступ к Claude для агентов студии.

Каждый ответ агента — JSON по схеме (structured outputs), поэтому код не разбирает свободный текст.
Если ключа нет, Claude отказал, сеть упала, ответ не пришёл за отведённое время или исчерпан лимит вызовов
(на проект или общий дневной) — агент отвечает запасным детерминированным ответом (offline), и сайт всё равно
собирается.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Protocol

log = logging.getLogger("site.studio.llm")

DEFAULT_MODEL = "claude-opus-5-5"
DEFAULT_TIMEOUT = 180.0      # секунд ждать ответа на одну попытку; без него SDK ждёт до 10 минут
CONNECT_TIMEOUT = 10.0       # на подключение — отдельно и коротко: если сервер недоступен, это видно сразу
RETRY_DELAY = 2.0            # пауза перед единственным повтором, если сервер не назвал свою (retry-after)
BREAKER_FAILURES = 3         # столько сбоев API подряд — и вся студия на паузу без нейросети
BREAKER_COOLDOWN = 600.0     # пауза, секунд
TASHKENT = timezone(timedelta(hours=5))
# цены за миллион токенов (вход, выход) — только для отчёта о стоимости проекта
PRICES = {"claude-opus-5-5": (4.0, 20.0), "claude-sonnet-5-5": (2.0, 10.0), "claude-haiku-4-5": (1.0, 5.0),
          "claude-fable-5-1": (10.0, 50.0)}


def obj(**props: Any) -> dict[str, Any]:
    """Схема объекта для structured outputs: все поля обязательны, лишних нет."""
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


def arr(items: dict[str, Any]) -> dict[str, Any]:
    return {"type": "array", "items": items}


STR = {"type": "string"}
INT = {"type": "integer"}
BOOL = {"type": "boolean"}


def enum(values: Any) -> dict[str, Any]:
    return {"type": "string", "enum": list(values)}


class LLM(Protocol):
    online: bool

    async def json(self, *, system: str, prompt: str, schema: dict[str, Any], effort: str,
                   offline: Callable[[], dict[str, Any]]) -> dict[str, Any]: ...


@dataclass
class Usage:
    calls: int = 0               # запросы, ушедшие в API (они и стоят денег)
    refused: int = 0             # вызовы, не отправленные из-за лимита проекта, дневного потолка или паузы после сбоев
    fallbacks: int = 0
    timeouts: int = 0
    errors: int = 0              # ошибки API: 4xx/5xx и обрыв связи
    crashes: int = 0             # непредвиденные сбои (не ошибки API)
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0


def utc_clock() -> datetime:
    return datetime.now(timezone.utc)


def tashkent_day(now: datetime | None = None) -> str:
    return (now or utc_clock()).astimezone(TASHKENT).strftime("%Y-%m-%d")


def send_alert(on_alert: Callable[[str], None] | None, text: str) -> None:
    """Тревога администраторам (через Notifier.alert) и в журнал. Сбой отправки не ломает вызов агента."""
    log.warning("%s", text)
    if on_alert:
        try:
            on_alert(text)
        except Exception as exc:
            log.warning("тревога о Claude не отправлена: %s", type(exc).__name__)


class DailyBudget:
    """Общий на процесс дневной потолок запросов к Claude: все проекты и все пользователи вместе.

    limit 0 — потолка нет (запросы только считаются). Сутки — по Ташкенту. Счётчик в памяти процесса и после
    перезапуска начинается с нуля — известная дыра до счётчика в базе. Тревога — один раз за сутки на 80 % и на 100 %.
    """

    THRESHOLDS = (80, 100)

    def __init__(self, limit: int = 0, on_alert: Callable[[str], None] | None = None,
                 clock: Callable[[], datetime] = utc_clock) -> None:
        self.limit = max(0, limit)
        self.on_alert = on_alert
        self.clock = clock
        self.day = ""
        self.used = 0
        self._alerted: set[int] = set()

    def _roll(self) -> None:
        day = tashkent_day(self.clock())
        if day != self.day:
            self.day, self.used = day, 0
            self._alerted.clear()

    def _crossed(self) -> list[int]:
        return [p for p in self.THRESHOLDS if self.limit and self.used * 100 >= self.limit * p]

    def take(self) -> bool:
        """Берёт один запрос из дневного бюджета. False — потолок достигнут, звать Claude нельзя."""
        self._roll()
        if self.limit and self.used >= self.limit:
            return False
        self.used += 1
        crossed = self._crossed()
        if crossed and crossed[-1] not in self._alerted:   # при маленьком потолке — одна тревога, старшая
            self._alerted.update(crossed)
            if crossed[-1] >= 100:
                send_alert(self.on_alert, f"Студия: дневной потолок вызовов Claude исчерпан ({self.used} из {self.limit}). "
                                          "До конца суток (по Ташкенту) агенты отвечают без нейросети.")
            else:
                send_alert(self.on_alert, f"Студия: израсходовано {crossed[-1]} % дневного потолка вызовов Claude "
                                          f"({self.used} из {self.limit}).")
        return True


class Breaker:
    """Выключатель: после нескольких сбоев связи или сервера подряд все проекты на время работают без нейросети —
    запросы не уходят, чтобы не платить за заведомо неудачные. После паузы — один пробный запрос, остальные
    ждут его результата (получают запасной ответ). Успешный ответ сбрасывает счёт."""

    def __init__(self, failures: int = BREAKER_FAILURES, cooldown: float = BREAKER_COOLDOWN,
                 on_alert: Callable[[str], None] | None = None, clock: Callable[[], float] = time.monotonic) -> None:
        self.failures, self.cooldown, self.on_alert, self.clock = failures, cooldown, on_alert, clock
        self.streak = 0
        self.until = 0.0          # до какого момента пауза; 0 — выключатель замкнут
        self.probing = False      # пробный запрос после паузы уже ушёл

    @property
    def tripped(self) -> bool:
        return self.until > 0

    def blocked(self) -> bool:
        """Звать Claude нельзя: идёт пауза или пробный запрос ещё не вернулся."""
        return self.tripped and (self.clock() < self.until or self.probing)

    def start(self) -> None:
        """Запрос уходит. Если пауза кончилась — это пробный запрос."""
        if self.tripped:
            self.probing = True

    def success(self) -> None:
        if self.tripped:
            log.warning("Claude снова отвечает: студия работает через нейросеть")
        self.streak, self.until, self.probing = 0, 0.0, False

    def release(self) -> None:
        """Исход запроса ничего не говорит о связи (непредвиденный сбой): пробу можно повторить."""
        self.probing = False

    def failure(self) -> None:
        if self.tripped:          # пробный запрос не прошёл — новая пауза, без второй тревоги
            self.until, self.probing = self.clock() + self.cooldown, False
            return
        self.streak += 1
        if self.streak >= self.failures:
            self.streak = 0
            self.until = self.clock() + self.cooldown
            send_alert(self.on_alert, f"Студия: {self.failures} сбоя Claude подряд — {round(self.cooldown / 60)} мин "
                                      "агенты отвечают без нейросети, потом пробный запрос.")


class CrashAlarm:
    """Непредвиденные сбои (не ошибки API): считаются отдельно, тревога — при первом за сутки."""

    def __init__(self, on_alert: Callable[[str], None] | None = None, clock: Callable[[], datetime] = utc_clock) -> None:
        self.on_alert, self.clock = on_alert, clock
        self.count = 0
        self.day = ""

    def report(self, exc: BaseException) -> None:
        self.count += 1
        day = tashkent_day(self.clock())
        if day != self.day:
            self.day = day
            send_alert(self.on_alert, f"Студия: непредвиденный сбой при вызове Claude ({type(exc).__name__}). "
                                      "Подробности — в журнале сервера.")


class OfflineLLM:
    """Без нейросети: всегда запасной ответ. Для проверок и работы без ключа."""

    online = False

    def __init__(self) -> None:
        self.usage = Usage()

    async def json(self, *, system: str, prompt: str, schema: dict[str, Any], effort: str,
                   offline: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        self.usage.calls += 1
        self.usage.fallbacks += 1
        return offline()


class ClaudeLLM:
    """Claude через официальный SDK: адаптивное мышление, уровень усилия на агента, JSON по схеме.

    Повторы SDK выключены: после таймаута не повторяем (долгий ответ оплачен бы дважды), после 429, 5xx
    или обрыва связи — один повтор здесь, и он тоже проходит через лимиты.
    """

    online = True

    def __init__(self, model: str = DEFAULT_MODEL, max_calls: int = 120, client: Any = None,
                 timeout: float = DEFAULT_TIMEOUT, budget: DailyBudget | None = None,
                 breaker: Breaker | None = None, crash_alarm: CrashAlarm | None = None) -> None:
        import anthropic                       # импорт здесь: без ключа сервер работает и без пакета
        self._anthropic = anthropic
        import httpx2                          # httpx, на котором работает SDK anthropic 1.x: его ошибки подключения
        self._httpx = httpx2
        self._timeout = anthropic.Timeout(timeout, connect=CONNECT_TIMEOUT)
        self._client = client or anthropic.AsyncAnthropic(timeout=self._timeout, max_retries=0)
        self.model = model
        self.max_calls = max_calls
        self.timeout = timeout
        self.deadline = timeout + CONNECT_TIMEOUT + 5    # последний рубеж, если SDK сам не уложится
        self.retry_delay = RETRY_DELAY
        self.budget, self.breaker, self.crash_alarm = budget, breaker, crash_alarm
        self.usage = Usage()

    def _count(self, response: Any) -> None:
        usage = getattr(response, "usage", None)
        if usage is None:
            return
        tokens_in = (usage.input_tokens or 0) + (getattr(usage, "cache_creation_input_tokens", 0) or 0)
        cached = getattr(usage, "cache_read_input_tokens", 0) or 0
        self.usage.input_tokens += tokens_in + cached
        self.usage.output_tokens += usage.output_tokens or 0
        price_in, price_out = PRICES.get(self.model, PRICES[DEFAULT_MODEL])
        self.usage.cost_usd += (tokens_in * price_in + cached * price_in * 0.1 + (usage.output_tokens or 0) * price_out) / 1_000_000

    def _allowed(self) -> bool:
        if self.usage.calls >= self.max_calls:              # бюджет проекта исчерпан
            return False
        if self.breaker is not None and self.breaker.blocked():   # пауза после сбоев подряд
            return False
        if self.budget is not None and not self.budget.take():    # общий дневной потолок
            return False
        if self.breaker is not None:
            self.breaker.start()
        return True

    def _retry_after(self, exc: Exception) -> float:
        headers = getattr(getattr(exc, "response", None), "headers", None) or {}
        try:
            return min(max(float(headers.get("retry-after", self.retry_delay)), 0.0), 30.0)
        except (TypeError, ValueError):
            return self.retry_delay

    async def json(self, *, system: str, prompt: str, schema: dict[str, Any], effort: str,
                   offline: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        for attempt in range(2):
            if not self._allowed():
                self.usage.refused += 1
                break
            self.usage.calls += 1
            data, retry_after = await self._ask(system, prompt, schema, effort)
            if data is not None:
                return data
            if retry_after is None or attempt:
                break
            await asyncio.sleep(retry_after)
        self.usage.fallbacks += 1
        return offline()

    async def _send(self, system: str, prompt: str, schema: dict[str, Any], effort: str) -> Any:
        return await asyncio.wait_for(self._client.beta.messages.create(
            model=self.model,
            max_tokens=16000,
            system=system,
            messages=[{"role": "user", "content": prompt}],
            thinking={"type": "adaptive"},
            output_config={"effort": effort, "format": {"type": "json_schema", "schema": schema}},
            cache_control={"type": "ephemeral"},
            # если классификатор безопасности откажет, запрос сам повторится на рекомендованной модели
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            timeout=self._timeout,
        ), self.deadline)

    async def _ask(self, system: str, prompt: str, schema: dict[str, Any], effort: str) -> tuple[dict[str, Any] | None, float | None]:
        """Один запрос. Ответ — (данные, None); сбой — (None, пауза перед повтором или None, если не повторять)."""
        errors = self._anthropic
        started = time.monotonic()
        retry: float | None = None
        try:
            response = await self._send(system, prompt, schema, effort)
        except asyncio.CancelledError:              # проход отменили снаружи: исход неизвестен — проба свободна
            if self.breaker is not None:
                self.breaker.release()
            raise
        except (errors.APITimeoutError, TimeoutError) as exc:
            self.usage.timeouts += 1
            stage = "подключения" if isinstance(exc.__cause__, self._httpx.ConnectTimeout) else "ответа"
            failure, outage = f"таймаут {stage}", True
        except errors.APIStatusError as exc:
            self.usage.errors += 1
            code = exc.status_code
            failure, outage = f"ошибка {code}", code in (401, 403, 408, 429) or code >= 500
            if code == 429 or code >= 500:          # сервер не принял запрос — повтор не оплачивается дважды
                retry = self._retry_after(exc)
        except errors.APIConnectionError as exc:
            self.usage.errors += 1
            failure, outage = "нет связи", True
            if isinstance(exc.__cause__, self._httpx.ConnectError):   # не подключились — запрос не ушёл
                retry = self.retry_delay
            else:                                   # обрыв посреди ответа: запрос мог быть оплачен — не повторяем
                failure = "обрыв связи"
        except errors.APIError as exc:              # прочие ошибки SDK: в тексте может быть ответ модели — только тип
            self.usage.crashes += 1
            failure, outage = f"сбой SDK {type(exc).__name__}", None
            if self.crash_alarm is not None:
                self.crash_alarm.report(exc)
        except Exception as exc:                    # нет ключа и прочие сбои у нас — с трассировкой
            self.usage.crashes += 1
            failure, outage = f"непредвиденный сбой {type(exc).__name__}", None
            log.warning("Claude: непредвиденный сбой", exc_info=True)
            if self.crash_alarm is not None:
                self.crash_alarm.report(exc)
        else:
            elapsed = time.monotonic() - started
            if self.breaker is not None:
                self.breaker.success()              # сервер ответил — связь есть
            return self._read(response, elapsed, effort), None
        if self.breaker is not None:
            if outage:
                self.breaker.failure()
            elif outage is None:
                self.breaker.release()
            else:
                self.breaker.success()              # 400 и подобное: сервер ответил, со связью всё в порядке
        log.warning("Claude: %s через %.1f с (усилие %s), агент отвечает без нейросети", failure,
                    time.monotonic() - started, effort)
        return None, retry

    def _read(self, response: Any, elapsed: float, effort: str) -> dict[str, Any] | None:
        """Разбор ответа. Текст модели в журнал не попадает — ни в сообщения, ни в трассировку."""
        try:
            self._count(response)
            usage = getattr(response, "usage", None)
            log.info("Claude: ответ за %.1f с (усилие %s, %s, токены %s/%s)", elapsed, effort, response.stop_reason,
                     getattr(usage, "input_tokens", "?"), getattr(usage, "output_tokens", "?"))
            if response.stop_reason in ("refusal", "max_tokens"):
                log.warning("Claude: ответ не получен (%s)", response.stop_reason)
                return None
            text = next((b.text for b in response.content if b.type == "text"), "")
            data = json.loads(text)
        except json.JSONDecodeError:
            log.warning("Claude: ответ не разобрался как JSON")
            return None
        except Exception as exc:
            log.warning("Claude: ответ не разобран (%s)", type(exc).__name__)
            return None
        return data if isinstance(data, dict) else None


@dataclass
class LLMFactory:
    """Каждому проекту — свой счётчик вызовов и стоимости; дневной потолок и выключатель — общие."""

    model: str = DEFAULT_MODEL
    max_calls: int = 120
    enabled: bool = True
    make_client: Callable[[], Any] | None = field(default=None, repr=False)
    timeout: float = DEFAULT_TIMEOUT
    daily_calls: int = 0                                    # общий дневной потолок запросов; 0 — нет потолка
    on_alert: Callable[[str], None] | None = field(default=None, repr=False)
    budget: DailyBudget = field(init=False, repr=False)
    breaker: Breaker = field(init=False, repr=False)
    crash_alarm: CrashAlarm = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self.budget = DailyBudget(self.daily_calls, self.on_alert)
        self.breaker = Breaker(on_alert=self.on_alert)
        self.crash_alarm = CrashAlarm(self.on_alert)

    def __call__(self) -> LLM:
        if not self.enabled:
            return OfflineLLM()
        try:
            client = self.make_client() if self.make_client else None
            return ClaudeLLM(self.model, self.max_calls, client=client, timeout=self.timeout, budget=self.budget,
                             breaker=self.breaker, crash_alarm=self.crash_alarm)
        except Exception as exc:                            # нет пакета или ключа — работаем без нейросети
            log.warning("Claude недоступен (%s): агенты работают без нейросети", type(exc).__name__)
            return OfflineLLM()
