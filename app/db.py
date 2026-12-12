"""База PostgreSQL: пул соединений, схема и общая основа хранилищ.

Каждое обращение к базе — одна транзакция в отдельном потоке, чтобы не тормозить сервер: удачно — запись
сохраняется, ошибка — откатывается целиком. Схема меняется только нумерованными шагами — файлами migrations/*.sql:
шаг, уже сделанный в этой базе, не повторяется, а новый выполняется один раз, даже если серверов несколько.
"""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, TypeVar, cast

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

T = TypeVar("T")
Conn = psycopg.Connection[dict[str, Any]]
log = logging.getLogger("site.db")
CHANNEL = "codexlab"                 # канал NOTIFY: машина сайта будит машину админки (новая заявка и т. п.)

# Шаги схемы — файлы migrations/NNNN_что.sql в корне репозитория (в образе — /app/migrations): номер шага —
# из имени, шаги идут подряд с 1. Новый шаг — новый файл со следующим номером; сделанные шаги не правятся —
# в базе, где шаг уже записан в schema_migrations, он больше не выполнится (их текст сверяет tests/test_db.py).
MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"
_STEP_NAME = re.compile(r"(\d{4})_[a-z0-9_]+\.sql")


def load_migrations(directory: Path = MIGRATIONS_DIR) -> tuple[tuple[int, str], ...]:
    """(номер, SQL) всех шагов схемы по порядку. Чужое имя файла или пропуск в номерах — ошибка сразу при старте."""
    steps: list[tuple[int, str]] = []
    for path in sorted(directory.glob("*.sql")):
        found = _STEP_NAME.fullmatch(path.name)
        if found is None:
            raise RuntimeError(f"Шаг схемы {path.name}: имя — четыре цифры, подчёркивание, латиница: 0004_add_x.sql")
        steps.append((int(found.group(1)), path.read_text(encoding="utf-8")))
    numbers = [number for number, _ in steps]
    if numbers != list(range(1, len(steps) + 1)):
        raise RuntimeError(f"Шаги схемы в {directory} идут не подряд с 1: {numbers}")
    return tuple(steps)


MIGRATIONS: tuple[tuple[int, str], ...] = load_migrations()

_MIGRATE_LOCK = 724_201_101          # номер блокировки: два сервера не меняют схему одновременно
# Шаг схемы ждёт чужую блокировку таблицы не дольше этого: иначе ALTER встаёт
# в очередь за долгим запросом, а за ALTER — все запросы сайта к таблице
MIGRATE_LOCK_TIMEOUT = "5s"
MIGRATE_ATTEMPTS = 5                 # столько попыток, между ними — пауза
MIGRATE_RETRY_PAUSE = 3.0            # секунд


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _migrate(conn: Conn) -> list[int]:
    conn.execute("SELECT pg_advisory_xact_lock(%s)", (_MIGRATE_LOCK,))
    # После своей блокировки (вторая машина ждёт её сколько нужно): дальше
    # каждая блокировка таблицы — не дольше MIGRATE_LOCK_TIMEOUT, до конца транзакции
    conn.execute(f"SET LOCAL lock_timeout = '{MIGRATE_LOCK_TIMEOUT}'")
    conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations ("
                 "version integer PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())")
    done = {row["version"] for row in conn.execute("SELECT version FROM schema_migrations")}
    applied = []
    for version, sql in MIGRATIONS:
        if version in done:
            continue
        conn.execute(sql)                    # несколько команд без параметров — одним запросом
        conn.execute("INSERT INTO schema_migrations (version) VALUES (%s)", (version,))
        applied.append(version)
    return applied


class Database:
    """Пул соединений с PostgreSQL. Адрес — DATABASE_URL, например postgresql://codexlab:пароль@localhost/codexlab."""

    def __init__(self, url: str, *, max_size: int = 10) -> None:
        # check: соединение проверяется перед выдачей — после перезапуска PostgreSQL пул не отдаёт оборванные
        self._pool = ConnectionPool(url, min_size=1, max_size=max_size, open=False, timeout=30,
                                    check=ConnectionPool.check_connection,
                                    kwargs={"row_factory": dict_row, "application_name": "codexlab"})

    async def open(self, migrate: bool = True) -> list[int]:
        """Открывает пул и (migrate) доводит схему до последней версии. Возвращает номера сделанных сейчас шагов.
        На двух машинах схему меняет только машина админки, машина сайта ждёт её — wait_schema()."""
        await asyncio.to_thread(self._pool.open, wait=True, timeout=30)
        return await self.migrate() if migrate else []

    async def schema_version(self) -> int:
        """Последний сделанный шаг схемы; 0 — схемы ещё нет."""
        def work(conn: Conn) -> int:
            if conn.execute("SELECT to_regclass('schema_migrations') AS t").fetchone() == {"t": None}:
                return 0
            row = conn.execute("SELECT COALESCE(MAX(version), 0) AS v FROM schema_migrations").fetchone()
            return int(row["v"]) if row else 0
        return await self.run(work)

    async def wait_schema(self, timeout: float = 120, every: float = 2) -> bool:
        """Ждёт, пока машина админки доведёт схему до версии этого кода. False — не дождались."""
        needed = MIGRATIONS[-1][0]
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        said = False
        while (version := await self.schema_version()) < needed:
            if not said:
                log.info("схема базы — шаг %s, этой версии сайта нужен %s: ждём, пока её обновит машина админки", version, needed)
                said = True
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(every)
        return True

    async def notify(self, event: str) -> None:
        """Событие для других машин: его получит Listener (машина админки)."""
        await self.run(lambda conn: conn.execute("SELECT pg_notify(%s, %s)", (CHANNEL, event)))

    async def close(self) -> None:
        await asyncio.to_thread(self._pool.close)

    async def migrate(self) -> list[int]:
        """Доводит схему до последней версии. Таблицу держит долгий запрос — шаг откатывается
        (lock_timeout) и повторяется через паузу, до MIGRATE_ATTEMPTS раз; не вышло — ошибка."""
        for attempt in range(1, MIGRATE_ATTEMPTS + 1):
            try:
                return await self.run(_migrate)
            except psycopg.errors.LockNotAvailable:
                if attempt == MIGRATE_ATTEMPTS:
                    raise
                log.warning("схема базы: таблица занята дольше %s, попытка %s из %s — повтор через %s с",
                            MIGRATE_LOCK_TIMEOUT, attempt, MIGRATE_ATTEMPTS, MIGRATE_RETRY_PAUSE)
                await asyncio.sleep(MIGRATE_RETRY_PAUSE)
        raise AssertionError("недостижимо")

    async def run(self, work: Callable[[Conn], T]) -> T:
        """Выполняет work(conn) одной транзакцией в отдельном потоке."""
        def call() -> T:
            with self._pool.connection() as conn:     # без ошибки — сохранить, с ошибкой — откатить
                return work(cast(Conn, conn))         # строки — словари: row_factory=dict_row в пуле
        return await asyncio.to_thread(call)


class Listener:
    """Слушает события других машин (LISTEN codexlab) и будит нужные задачи.

    Связь с базой пропала — переподключается и на всякий случай будит всех: события, пришедшие без него,
    иначе дождались бы только обычного опроса (заявки — раз в минуту, студия — раз в 30 секунд).
    """

    def __init__(self, url: str, handlers: dict[str, Callable[[], None]], retry: float = 5.0) -> None:
        self._url, self._handlers, self._retry = url, handlers, retry
        self.ready = asyncio.Event()              # подписка действует — для проверок

    def _wake_all(self) -> None:
        for handler in self._handlers.values():
            handler()

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                async with await psycopg.AsyncConnection.connect(self._url, autocommit=True,
                                                                 application_name="codexlab-listen") as conn:
                    await conn.execute(f"LISTEN {CHANNEL}")
                    self.ready.set()
                    self._wake_all()
                    while not stop.is_set():
                        async for note in conn.notifies(timeout=1.0):
                            handler = self._handlers.get(note.payload)
                            if handler is not None:
                                handler()
            except (psycopg.Error, OSError) as exc:
                log.warning("события других машин: нет связи с базой (%s), переподключаюсь", type(exc).__name__)
            except Exception:                 # любая другая ошибка не должна молча останавливать приём событий
                log.exception("события других машин: сбой, переподключаюсь")
            self.ready.clear()
            try:
                await asyncio.wait_for(stop.wait(), timeout=self._retry)
            except asyncio.TimeoutError:
                pass


class PgStore:
    """Общая основа хранилищ: все они живут в одной базе."""

    def __init__(self, db: Database) -> None:
        self._db = db

    @property
    def db(self) -> Database:
        return self._db

    async def _run(self, work: Callable[[Conn], T]) -> T:
        return await self._db.run(work)

    async def init(self) -> None:
        """Схема общая для всех хранилищ; повторный вызов ничего не меняет."""
        await self._db.migrate()
