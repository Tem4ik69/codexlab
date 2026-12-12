"""Telegram-бот: пересылает заявки администраторам и отвечает на служебные команды."""
from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Callable

from aiogram import Bot, Dispatcher, Router
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import (BufferedInputFile, CallbackQuery, ErrorEvent, InlineKeyboardButton, InlineKeyboardMarkup,
                           Message)

from app.bot_state import ChatPrefsMiddleware, PgStateStorage
from app.brief_bot import ChatPrefs, SitePricing, build_brief_router, main_menu, welcome_text
from app.site_content import SiteContent, SiteStore
from app.config import Config
from app.news import NewsStore
from app.privacy import Forgotten, PrivacyStore, valid_phone
from app.rates import RateService
from app.storage import Order, Storage
from app.studio.pipeline import Studio
from app.studio.store import StudioStore
from app.tg_errors import chat_fault
from app.user_bot import build_user_router

log = logging.getLogger("site.bot")

MAX_ATTEMPTS = 30            # после этого заявка остаётся в базе, но пересылать её перестаём (вернуть — /resend)
RETRY_EVERY = 60             # секунд между проходами доставки
MAX_BACKOFF = 3600           # пауза после неудачи растёт вдвое (1, 2, 4… минуты), но не больше часа
PURGE_EVERY = 3600           # секунд между проверками срока хранения заявок
MAX_ALERTS = 50              # столько служебных уведомлений ждут, пока Telegram недоступен
ORDER_SURGE = 120            # новых заявок за час: дальше в чат — не по одной, а сводкой
DIGEST_EVERY = 600           # секунд между сводками во время наплыва
MESSAGE_LIMIT = 3900         # у Telegram предел 4096 знаков в сообщении
TASHKENT = timezone(timedelta(hours=5))
SORRY = {                                  # ответ человеку, если обработчик упал
    "ru": "Что-то пошло не так. Попробуйте позже.",
    "uz": "Nimadir xato ketdi. Keyinroq urinib ko‘ring.",
    "en": "Something went wrong. Please try again later.",
}
ORDER_NUMBER = re.compile(r"[0-9]{1,9}")   # номер заявки в командах: только цифры ASCII, в пределах integer базы
# /forget тел +998 90 123-45-67 и /forget чат 123456789: только цифры ASCII («²» и «١» — не цифры номера)
FORGET_PHONE = re.compile(r"(?:тел|телефон|phone|tel)\s+(\+?[0-9][0-9 ()\-]{5,30})", re.IGNORECASE)
FORGET_CHAT = re.compile(r"(?:чат|chat)\s+(-?[1-9][0-9]{0,15})", re.IGNORECASE)   # номер чата Telegram — в пределах bigint
FORGET_HELP = ("Как удалить данные человека:\n"
               "/forget 12 — заявку № 12 вместе с контактами клиента\n"
               "/forget тел +998901234567 — по телефону: заявки, заявки с сайтов клиентов, контакты в брифах проектов\n"
               "/forget чат 123456789 — по номеру чата: подписку на новости, контакты и чат в проектах студии, "
               "разговор с ботом")
BACKUP_DAYS = 90             # столько живут копии базы (deploy/uzcloud/backup.sh, KEEP_DAYS); так и в политике


def _cutoff(days: int) -> str:
    """Время UTC days дней назад — в том же виде, что created_at в базе."""
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")


def forgotten_text(what: str, result: Forgotten) -> str:
    """Ответ на /forget тел и /forget чат: что удалено, что обезличено и что осталось сделать руками."""
    if not result.anything:
        return f"По {what} ничего не нашлось."
    parts = [f"{label}: {count}" for label, count in (
        ("заявок", result.orders), ("заявок с сайтов клиентов", result.leads),
        ("проектов студии обезличено", result.projects), ("подписок на новости", result.subscribers),
        ("записей разговора с ботом", result.bot_rows)) if count]
    text = f"По {what} удалено или обезличено — " + ", ".join(parts) + "." if parts else f"По {what} пока ничего не удалено."
    if result.slugs:
        text += ("\n\nВ опубликованных сайтах контакты ещё видны: " + ", ".join(f"/sites/{slug}/" for slug in result.slugs)
                 + ". Снять сайт или его старые версии (/sites/<адрес>/v1, v2…) командой бота нельзя — "
                 "их нужно удалить из базы вручную (таблица studio_sites).")
    if result.building:
        back = "контакты и номер чата" if what == "номеру чата" else "контакты"
        text += ("\n\nЕщё в работе у студии: " + ", ".join(result.building) + f". После сборки {back} "
                 "вернутся из памяти сборщика — повторите команду, когда сборка закончится.")
    if result.chats_cleared:
        text += ("\n\nФорма на сайтах этих проектов продолжит принимать заявки, но доставлять их больше некому: "
                 "они копятся в базе (срок хранения — LEAD_RETENTION_DAYS).")
    return text + f"\nИз резервных копий базы данные исчезнут сами через {BACKUP_DAYS} дней."


def _when(created_at: str) -> str:
    try:
        return datetime.fromisoformat(created_at).astimezone(TASHKENT).strftime("%d.%m.%Y %H:%M")
    except ValueError:
        return created_at


def _share(part: int, whole: int) -> str:
    return f"{part * 100 / whole:.0f}%".replace(".", ",") if whole else "—"


def stats_text(week: dict[str, int], month: dict[str, int]) -> str:
    """Воронка за 7 и 30 дней: сколько зашло, начало ТЗ, собрало ТЗ, отправило заявку."""
    rows = [("Открыли сайт", "visit"), ("Начали ТЗ", "brief_start"), ("Собрали ТЗ", "brief_done"), ("Отправили заявку", "order")]
    lines = ["Воронка сайта: 7 дней / 30 дней"]
    for title, key in rows:
        lines.append(f"{title}: {week.get(key, 0)} / {month.get(key, 0)}")
    visits, done, orders = month.get("visit", 0), month.get("brief_done", 0), month.get("order", 0)
    lines.append("")
    lines.append(f"За 30 дней до готового ТЗ дошли {_share(done, visits)} посетителей (цель — 5%).")
    lines.append(f"Заявку отправили {_share(orders, done)} собравших ТЗ (цель — 50%).")
    lines.append("Считаются сеансы, а не люди: имена, адреса и устройства не записываются.")
    return "\n".join(lines)


def order_header(order: Order) -> str:
    lines = [f"Новая заявка № {order.number}", f"Проект: {order.project}", f"Имя: {order.name}"]
    if order.phone:
        lines.append(f"Телефон: {order.phone}")
    if order.telegram:
        lines.append(f"Telegram: @{order.telegram}")
    if order.estimate:
        lines.append(f"Ориентир: {order.estimate}")
    lines.append(f"Получена: {_when(order.created_at)} (Ташкент)")
    return "\n".join(lines)


class Notifier:
    """Пересылает сохранённые заявки. Не получилось сейчас — повторит позже, заявка не пропадёт."""

    def __init__(self, cfg: Config, storage: Storage, bot: Bot | None, *, surge: int = ORDER_SURGE,
                 digest_every: float = DIGEST_EVERY) -> None:
        self._cfg, self._storage, self._bot = cfg, storage, bot
        self._privacy = PrivacyStore(storage.db)
        self._surge, self._digest_every = surge, digest_every
        self._digest_at = float("-inf")             # когда ушла последняя сводка
        self._wake = asyncio.Event()
        self._alerts: deque[str] = deque(maxlen=MAX_ALERTS)
        self._not_before: dict[int, float] = {}     # номер заявки → раньше этого времени не пробовать
        self.clock: Callable[[], float] = time.monotonic

    def wake(self) -> None:
        self._wake.set()

    def alert(self, text: str) -> None:
        """Служебное уведомление администраторам: действие с паролем администратора. Уйдёт из цикла доставки."""
        self._alerts.append(text)
        self.wake()

    async def _send_alert(self, chat_id: int, text: str) -> bool:
        assert self._bot is not None
        try:
            await self._bot.send_message(chat_id, text)
            return True
        except TelegramRetryAfter as exc:
            log.warning("Telegram просит подождать %s с; уведомление уйдёт позже", exc.retry_after)
        except TelegramAPIError as exc:
            log.warning("уведомление не доставлено в чат %s: %s", chat_id, type(exc).__name__)
        return False

    async def deliver_alerts(self) -> None:
        """Отправляет уведомления по порядку. Никто не получил — оставляем в очереди до следующего круга."""
        if self._bot is None or not self._cfg.admin_chat_ids:
            self._alerts.clear()
            return
        while self._alerts:
            results = [await self._send_alert(chat_id, self._alerts[0]) for chat_id in self._cfg.admin_chat_ids]
            if not any(results):
                return
            self._alerts.popleft()

    async def _send_to(self, chat_id: int, order: Order) -> str:
        """«ok» — доставлено; «chat» — отказ из-за чата (400/403), попытка считается; «down» — сбой связи
        или Telegram (сеть, 5xx, 429): попытку не считаем, весь проход откладываем."""
        assert self._bot is not None
        header = order_header(order)
        try:
            if len(header) + len(order.text) + 2 <= MESSAGE_LIMIT:
                await self._bot.send_message(chat_id, f"{header}\n\n{order.text}")
            else:   # длинное ТЗ уходит файлом, чтобы Telegram не обрезал текст
                await self._bot.send_message(chat_id, header)
                file = BufferedInputFile(order.text.encode("utf-8"), filename=f"TZ-{order.number}.txt")
                await self._bot.send_document(chat_id, file, caption=f"ТЗ к заявке № {order.number}")
            return "ok"
        except TelegramRetryAfter as exc:
            log.warning("Telegram просит подождать %s с; заявка %s уйдёт позже", exc.retry_after, order.number)
            return "down"
        except TelegramAPIError as exc:
            log.warning("заявка %s не доставлена в чат %s: %s", order.number, chat_id, type(exc).__name__)
            return "chat" if chat_fault(exc) else "down"

    def _backoff(self, attempts: int) -> float:
        """Пауза перед следующей попыткой после attempts неудач: 1, 2, 4… минуты, не больше часа."""
        return float(min(MAX_BACKOFF, RETRY_EVERY * 2 ** max(0, min(attempts - 1, 20))))

    async def deliver_pending(self) -> int:
        """Пробует переслать всё недоставленное. Возвращает число доставленных заявок."""
        if self._bot is None or not self._cfg.admin_chat_ids:
            return 0
        now = self.clock()
        hour_ago = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(timespec="seconds")
        if await self._storage.count_since(hour_ago) >= self._surge:
            await self._deliver_digest(now)          # наплыв (часто бот): заявки сохранены, в чат — сводкой
            return 0
        done = 0
        for order in await self._storage.pending(MAX_ATTEMPTS):
            if self._not_before.get(order.number, 0.0) > now:
                continue                      # после неудачи ждёт своей паузы
            results = [await self._send_to(chat_id, order) for chat_id in self._cfg.admin_chat_ids]
            if "ok" in results:               # хватит одного администратора: заявка увидена
                await self._storage.mark(order.number, True)
                self._not_before.pop(order.number, None)
                done += 1
            elif "down" in results:           # сбой связи — не вина заявки: попытку не считаем, проход прерываем
                break
            else:
                await self._storage.mark(order.number, False)
                self._not_before[order.number] = now + self._backoff(order.attempts + 1)
        return done

    async def _deliver_digest(self, now: float) -> None:
        """Во время наплыва — одна сводка раз в DIGEST_EVERY: сколько новых заявок, без контактов."""
        if now - self._digest_at < self._digest_every:
            return
        numbers = await self._storage.pending_numbers(MAX_ATTEMPTS)
        if not numbers:
            return
        text = (f"📈 Наплыв заявок с сайта: {len(numbers)} новых (№ {numbers[0]}–{numbers[-1]}). Возможно, бот.\n"
                f"Заявки сохранены; по одной не пересылаю, чтобы не завалить чат. Смотрите /last.")
        results = [await self._send_alert(chat_id, text) for chat_id in self._cfg.admin_chat_ids]
        if any(results):
            await self._storage.mark_delivered(numbers)
            self._digest_at = now
            log.warning("наплыв заявок: сводка о %s заявках вместо пересылки по одной", len(numbers))

    async def resend(self, number: int) -> bool:
        """Вернуть заявку в доставку заново (кнопка «Переотправить» в /last). False — заявки нет или она доставлена."""
        found = await self._storage.retry(number)
        if found:
            self._not_before.pop(number, None)
            self.wake()
        return found

    async def purge_expired(self) -> int:
        """Удаляет заявки старше срока хранения (ORDER_RETENTION_DAYS) и заявки с сайтов клиентов старше
        LEAD_RETENTION_DAYS. Срок 0 — эти не удаляются. Возвращает число удалённых заявок обоих видов."""
        removed = 0
        for what, days, purge in (("заявок", self._cfg.order_retention_days, self._storage.purge_older),
                                  ("заявок с сайтов клиентов", self._cfg.lead_retention_days, self._privacy.purge_leads_older)):
            if days <= 0:
                continue
            try:                              # сбой одного вида не отменяет удаление другого
                count = await purge(_cutoff(days))
            except Exception:
                log.exception("сбой при удалении %s старше %s дн.", what, days)
                continue
            if count:
                log.info("удалено %s старше %s дн.: %s", what, days, count)
            removed += count
        return removed

    async def run(self, stop: asyncio.Event) -> None:
        loop = asyncio.get_running_loop()
        next_purge = 0.0
        while not stop.is_set():
            try:
                await self.deliver_alerts()
                await self.deliver_pending()
            except Exception:                 # цикл доставки не должен умирать из-за одной ошибки
                log.exception("сбой при пересылке заявок")
            if loop.time() >= next_purge:     # срок хранения проверяем раз в час
                next_purge = loop.time() + PURGE_EVERY
                try:
                    await self.purge_expired()
                except Exception:
                    log.exception("сбой при удалении старых заявок")
            self._wake.clear()
            waiters = [asyncio.create_task(self._wake.wait()), asyncio.create_task(stop.wait())]
            _, pending = await asyncio.wait(waiters, timeout=RETRY_EVERY, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()


def build_dispatcher(cfg: Config, storage: Storage, *, news: NewsStore | None = None, studio_store: StudioStore | None = None,
                     studio: Studio | None = None, wake_news: Callable[[], None] = lambda: None,
                     wake_worker: Callable[[], None] = lambda: None, rates: RateService | None = None,
                     wake_orders: Callable[[], None] = lambda: None, site: SiteContent | None = None,
                     notifier: Notifier | None = None) -> Dispatcher:
    router = Router()
    is_admin = lambda message: cfg.is_admin(message.chat.id, message.from_user.id if message.from_user else None)
    prefs = ChatPrefs(storage.db)             # язык и валюта, которые выбрал человек; переживают перезапуск
    has_studio = studio_store is not None

    @router.message(CommandStart())
    async def start(message: Message, state: FSMContext) -> None:
        await state.clear()
        if is_admin(message):
            # Команды студии — только если она включена (STUDIO_ENABLED): иначе они ничего не делают
            studio_help = ("/studio — проекты студии сайтов\n/lessons — чему научились агенты\n/site — создать сайт (без лимита)\n"
                           if has_studio else "")
            await message.answer(
                "Здравствуйте! Заявки с сайта приходят в этот чат.\n\n"
                "/last — последние пять заявок\n/resend 12 — снова переслать недоставленную заявку № 12\n/stats — воронка сайта за 7 и 30 дней\n/forget 12 — удалить заявку № 12 вместе с контактами клиента\n"
                "/forget тел +998… или /forget чат 123 — удалить всё о человеке по телефону или номеру чата\n"
                "/post Заголовок + текст — разослать новость подписчикам\n/subscribers — сколько подписчиков\n"
                + studio_help
                + "/prices — тарифы, /brief — конструктор ТЗ: так их видят клиенты"
            )
        elif message.chat.id in cfg.admin_chat_ids:   # служебная группа: заявки сюда приходят, команды — только администраторам
            await message.answer("Заявки с сайта приходят в этот чат. Команды доступны только администраторам.")
        elif news is not None:
            await news.subscribe(message.chat.id, message.from_user.full_name if message.from_user else "")
            lang = prefs.lang(message.chat.id, message.from_user)
            await message.answer(welcome_text(lang, studio=has_studio, news=True),
                                 reply_markup=main_menu(lang, studio=has_studio, news=True))
        else:
            await message.answer(
                f"Здравствуйте! Это служебный бот сайта.\n\nНомер этого чата: {message.chat.id}\n"
                "Чтобы получать сюда заявки, впишите этот номер в ADMIN_CHAT_IDS в файле .env и перезапустите сервер."
            )

    @router.message(Command("id"))
    async def chat_id(message: Message) -> None:
        text = f"Номер этого чата: {message.chat.id}\nДля заявок впишите его в ADMIN_CHAT_IDS в файле .env."
        if message.from_user and message.from_user.id != message.chat.id:
            text += f"\n\nВаш личный номер: {message.from_user.id}\nЧтобы управлять ботом из группы, впишите его в ADMIN_USER_IDS."
        await message.answer(text)

    @router.message(Command("last"))
    async def last(message: Message) -> None:
        if not is_admin(message):
            return
        orders = await storage.last(5)
        if not orders:
            await message.answer("Заявок пока нет.")
            return
        rows, buttons = [], []
        for order in orders:
            contact = order.phone or (f"@{order.telegram}" if order.telegram else "без контакта")
            mark = "" if order.delivered else " (не доставлена)"
            rows.append(f"№ {order.number}{mark} · {_when(order.created_at)}\n{order.project} · {order.name} · {contact}")
            if not order.delivered:
                buttons.append([InlineKeyboardButton(text=f"Переотправить № {order.number}",
                                                     callback_data=f"resend:{order.number}")])
        await message.answer("\n\n".join(rows), reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons) if buttons else None)

    async def resend(number: int) -> bool:
        if notifier is not None:
            return await notifier.resend(number)
        found = await storage.retry(number)
        if found:
            wake_orders()
        return found

    @router.callback_query(lambda call: (call.data or "").startswith("resend:"))
    async def resend_button(call: CallbackQuery) -> None:
        chat_id = call.message.chat.id if call.message else call.from_user.id
        if not cfg.is_admin(chat_id, call.from_user.id):
            await call.answer()
            return
        arg = (call.data or "").split(":", 1)[1]
        if not ORDER_NUMBER.fullmatch(arg):
            await call.answer()
            return
        found = await resend(int(arg))
        await call.answer(f"Заявка № {arg} снова в очереди." if found else f"Заявка № {arg} уже доставлена или удалена.")

    @router.message(Command("resend"))
    async def resend_command(message: Message, command: CommandObject) -> None:
        if not is_admin(message):
            return
        arg = (command.args or "").strip()
        if not ORDER_NUMBER.fullmatch(arg):
            await message.answer("Напишите номер заявки: /resend 12")
            return
        found = await resend(int(arg))
        await message.answer(f"Заявка № {arg} снова в очереди." if found else f"Заявка № {arg} уже доставлена или удалена.")

    @router.message(Command("stats"))
    async def stats(message: Message) -> None:
        if not is_admin(message):
            return
        now = datetime.now(TASHKENT)
        day = lambda back: (now - timedelta(days=back)).strftime("%Y-%m-%d")
        await message.answer(stats_text(await storage.totals(day(6)), await storage.totals(day(29))))

    @router.message(Command("forget"))
    async def forget(message: Message, command: CommandObject) -> None:
        if not is_admin(message):
            return
        arg = (command.args or "").strip()
        if ORDER_NUMBER.fullmatch(arg):         # isdigit() пропускал «²» и числа больше, чем помещается в базе
            removed = await storage.forget(int(arg))
            await message.answer(f"Заявка № {arg} удалена." if removed else f"Заявки № {arg} нет.")
            return
        privacy = PrivacyStore(storage.db)
        if (phone := FORGET_PHONE.fullmatch(arg)) and valid_phone(phone.group(1)):
            await message.answer(forgotten_text("телефону", await privacy.forget_phone(phone.group(1))))
            return
        if chat := FORGET_CHAT.fullmatch(arg):
            result = await privacy.forget_chat(int(chat.group(1)))
            prefs.forget(int(chat.group(1)))   # и выбор языка в памяти: иначе следующий save() вернул бы его в базу
            await message.answer(forgotten_text("номеру чата", result))
            return
        await message.answer("Напишите номер заявки: /forget 12\n\n" + FORGET_HELP)

    # Шаг разговора (конструктор ТЗ, заказ сайта) и язык с валютой — в базе: релиз не обрывает клиента на полпути
    dispatcher = Dispatcher(storage=PgStateStorage(storage.db))

    @dispatcher.errors()
    async def on_error(event: ErrorEvent, bot: Bot) -> bool:
        """Любая ошибка обработчика: в журнал, человеку — «попробуйте позже», а не тишина."""
        log.error("бот: ошибка при обработке сообщения", exc_info=event.exception)
        update = event.update
        call = update.callback_query
        user = update.message.from_user if update.message else (call.from_user if call else None)
        chat = update.message.chat if update.message else (call.message.chat if call and call.message else None)
        try:
            if call is not None:
                await call.answer()
            if chat is not None:
                await bot.send_message(chat.id, SORRY.get(prefs.lang(chat.id, user), SORRY["ru"]))
        except Exception as exc:              # Telegram недоступен — ответить некому, ошибка уже в журнале
            log.warning("бот: не удалось ответить после ошибки (%s)", type(exc).__name__)
        return True

    dispatcher.update.outer_middleware(ChatPrefsMiddleware(prefs))
    dispatcher.include_router(router)
    # Тарифы и конструктор ТЗ — раньше студии: их состояния и /cancel должны срабатывать первыми
    dispatcher.include_router(build_brief_router(cfg.admin_users, storage, SitePricing(site or SiteContent(cfg.index_file, SiteStore(storage.db))), prefs, rates=rates,
                                                 wake_orders=wake_orders, studio=has_studio, news=news is not None,
                                                 privacy_url=f"{cfg.public_url}/#privacy" if cfg.public_url else ""))
    if news is not None or studio_store is not None:
        dispatcher.include_router(build_user_router(cfg, news=news, store=studio_store, studio=studio,
                                                    wake_worker=wake_worker, wake_news=wake_news))
    return dispatcher
