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
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Protocol

log = logging.getLogger("site.studio.llm")

DEFAULT_MODEL = "claude-opus-5-5"
DEFAULT_TIMEOUT = 150.0      # секунд на одну попытку вызова; без него SDK ждёт до 10 минут
MAX_RETRIES = 1              # повторов SDK после сбоя связи, 429 или 5xx (по умолчанию в SDK — 2)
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
    calls: int = 0
    fallbacks: int = 0
    timeouts: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0


def tashkent_day() -> str:
    return datetime.now(TASHKENT).strftime("%Y-%m-%d")


class DailyBudget:
    """Общий на процесс дневной потолок вызовов Claude: все проекты и все пользователи вместе.

    limit 0 — потолка нет (вызовы только считаются). Сутки — по Ташкенту. Счётчик живёт в памяти процесса:
    перезапуск обнуляет его, а у нескольких процессов он свой у каждого. Это временно — надёжный счётчик
    должен жить в базе. Тревога администраторам — один раз за сутки на 80 % и на 100 %.
    """

    THRESHOLDS = (80, 100)

    def __init__(self, limit: int = 0, on_alert: Callable[[str], None] | None = None,
                 today: Callable[[], str] = tashkent_day) -> None:
        self.limit = max(0, limit)
        self.on_alert = on_alert
        self.today = today
        self.day = ""
        self.used = 0
        self._alerted: set[int] = set()

    def _roll(self) -> None:
        day = self.today()
        if day != self.day:
            self.day, self.used = day, 0
            self._alerted.clear()

    def take(self) -> bool:
        """Берёт один вызов из дневного бюджета. False — потолок достигнут, звать Claude нельзя."""
        self._roll()
        if self.limit and self.used >= self.limit:
            return False
        self.used += 1
        if self.limit:
            crossed = [p for p in self.THRESHOLDS if self.used * 100 >= self.limit * p]
            if crossed and crossed[-1] not in self._alerted:   # при маленьком потолке — одна тревога, старшая
                self._alerted.update(crossed)
                self._alert(crossed[-1])
        return True

    def _alert(self, percent: int) -> None:
        if percent >= 100:
            text = (f"Студия: дневной потолок вызовов Claude исчерпан ({self.used} из {self.limit}). "
                    "До конца суток (по Ташкенту) агенты отвечают без нейросети.")
        else:
            text = f"Студия: израсходовано {percent} % дневного потолка вызовов Claude ({self.used} из {self.limit})."
        log.warning("%s", text)
        if self.on_alert:
            try:
                self.on_alert(text)
            except Exception as exc:                    # тревога не должна ломать вызов агента
                log.warning("тревога о бюджете Claude не отправлена: %s", type(exc).__name__)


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
    """Claude через официальный SDK: адаптивное мышление, уровень усилия на агента, JSON по схеме."""

    online = True

    def __init__(self, model: str = DEFAULT_MODEL, max_calls: int = 120, client: Any = None,
                 timeout: float = DEFAULT_TIMEOUT, budget: DailyBudget | None = None) -> None:
        import anthropic                       # импорт здесь: без ключа сервер работает и без пакета
        self._anthropic = anthropic
        self._client = client or anthropic.AsyncAnthropic(timeout=timeout, max_retries=MAX_RETRIES)
        self.model = model
        self.max_calls = max_calls
        self.timeout = timeout
        # Последний рубеж, если SDK сам не уложится: все попытки, паузы между ними и запас.
        self.deadline = timeout * (MAX_RETRIES + 1) + 30
        self.budget = budget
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

    async def json(self, *, system: str, prompt: str, schema: dict[str, Any], effort: str,
                   offline: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        self.usage.calls += 1
        if self.usage.calls > self.max_calls:               # бюджет проекта исчерпан — дальше без нейросети
            self.usage.fallbacks += 1
            return offline()
        if self.budget is not None and not self.budget.take():  # общий дневной потолок — тоже без нейросети
            self.usage.fallbacks += 1
            return offline()
        errors = self._anthropic
        try:
            response = await asyncio.wait_for(self._client.beta.messages.create(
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
                timeout=self.timeout,
            ), self.deadline)
        except (errors.APITimeoutError, TimeoutError):
            self.usage.timeouts += 1
            log.warning("Claude: нет ответа за %s с, агент отвечает без нейросети", int(self.timeout))
        except errors.RateLimitError:
            log.warning("Claude: превышен лимит запросов, агент отвечает без нейросети")
        except errors.APIStatusError as exc:
            log.warning("Claude: ошибка %s, агент отвечает без нейросети", exc.status_code)
        except errors.APIConnectionError:
            log.warning("Claude: нет связи, агент отвечает без нейросети")
        except Exception as exc:                            # нет ключа и прочие сбои SDK — тоже запасной ответ
            log.warning("Claude: сбой %s, агент отвечает без нейросети", type(exc).__name__)
        else:
            self._count(response)
            if response.stop_reason in ("refusal", "max_tokens"):
                log.warning("Claude: ответ не получен (%s)", response.stop_reason)
            else:
                text = next((b.text for b in response.content if b.type == "text"), "")
                try:
                    data = json.loads(text)
                    if isinstance(data, dict):
                        return data
                except json.JSONDecodeError:
                    log.warning("Claude: ответ не разобрался как JSON")
        self.usage.fallbacks += 1
        return offline()


@dataclass
class LLMFactory:
    """Каждому проекту — свой счётчик вызовов и стоимости."""

    model: str = DEFAULT_MODEL
    max_calls: int = 120
    enabled: bool = True
    make_client: Callable[[], Any] | None = field(default=None, repr=False)
    timeout: float = DEFAULT_TIMEOUT
    daily_calls: int = 0                                    # общий дневной потолок вызовов; 0 — нет потолка
    on_alert: Callable[[str], None] | None = field(default=None, repr=False)
    budget: DailyBudget = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self.budget = DailyBudget(self.daily_calls, self.on_alert)   # один на все проекты процесса

    def __call__(self) -> LLM:
        if not self.enabled:
            return OfflineLLM()
        try:
            client = self.make_client() if self.make_client else None
            return ClaudeLLM(self.model, self.max_calls, client=client, timeout=self.timeout, budget=self.budget)
        except Exception as exc:                            # нет пакета или ключа — работаем без нейросети
            log.warning("Claude недоступен (%s): агенты работают без нейросети", type(exc).__name__)
            return OfflineLLM()
