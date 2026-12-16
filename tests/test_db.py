"""Проверки базы PostgreSQL: схема, одновременные запросы, перенос из SQLite.

Нужна тестовая база — см. tests/pgdb.py и README, «Проверки для разработчика».
"""
from __future__ import annotations

import asyncio
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import psycopg

from app.db import MIGRATIONS, Database, utc_now
from app.import_sqlite import ImportRefused, import_folder
from app.news import NewsStore
from app.storage import Storage
from app.studio.store import StudioStore
from pgdb import database_for, needs_database, test_url

BRIEF = {"business": "Пекарня", "audience": "соседи"}
SINCE = "2000-01-01T00:00:00+00:00"


def slow_clock() -> str:
    """Часы с задержкой: между чтением и записью в транзакции появляется окно, и одновременные запросы
    гарантированно пересекаются. Без защиты в коде такие проверки падают."""
    time.sleep(0.3)
    return utc_now()


class GuardTest(unittest.TestCase):
    def test_unit_run_refuses_database(self) -> None:
        """Режим unit (tests/run.py unit): проверка без метки @needs_database, пошедшая в базу, падает с подсказкой."""
        import pgdb

        with mock.patch.dict(os.environ, {"CODEXLAB_TESTS": "unit"}):
            with self.assertRaisesRegex(RuntimeError, "needs_database"):
                pgdb._require_reachable(test_url())

    def test_refuses_database_without_test_in_name(self) -> None:
        with mock.patch.dict(os.environ, {"TEST_DATABASE_URL": "postgresql://u:p@localhost/codexlab"}):
            with self.assertRaises(RuntimeError):
                test_url()
        with mock.patch.dict(os.environ, {"TEST_DATABASE_URL": "postgresql://u:p@localhost/codexlab_test"}):
            self.assertTrue(test_url().endswith("/codexlab_test"))


@needs_database
class NoDatabaseCase(unittest.IsolatedAsyncioTestCase):
    async def test_fails_fast_with_hint_when_database_is_down(self) -> None:
        """Базы нет — сразу понятная ошибка с командой docker run, а не 30 секунд ожидания у каждой проверки."""
        import pgdb

        saved = pgdb._reachable
        self.addCleanup(setattr, pgdb, "_reachable", saved)
        pgdb._reachable = None
        url = "postgresql://codexlab:codexlab@127.0.0.1:1/codexlab_test"     # порт 1 — там никто не слушает
        with mock.patch.dict(os.environ, {"TEST_DATABASE_URL": url}):
            started = time.monotonic()
            for _ in range(2):                                                # вторая — без новой попытки
                with self.assertRaises(RuntimeError) as caught:
                    await pgdb.fresh_database()
                self.assertIn("docker run", str(caught.exception))
                self.assertIn("127.0.0.1:1/codexlab_test", str(caught.exception))
                self.assertNotIn("codexlab:codexlab@", str(caught.exception))   # пароль в текст не попадает
            self.assertLess(time.monotonic() - started, 10)


#: Сделанные шаги схемы не правятся: в базах, где шаг уже записан, правка не выполнится, и схемы разойдутся.
#: Новый шаг — новый файл и строка здесь.
DONE_STEPS = {
    "0001_init.sql": "b4b2d6ea936c2b4a83f985ff45a6855ed2edf3b1e54a1260a0d67c5362042061",
    "0002_site_publications.sql": "80ec3a349bdb040485387f44f4a0d6a056d8a30c3fba89bfdbb4784b02c12aa4",
    "0003_studio_sites.sql": "0aae10c2dc4283b36c795b294a8ecf9afbfcbf85a775fb61e540e82a3661e6d6",
    "0004_web_role.sql": "300c191597f7663231d7ecc0f27230363e1de42929c00cfacae07abe92446349",
    "0005_bot_state.sql": "834d8837040744e022a489b1d9a34a36886fc7e528405d315a6ad83b43392912",
    "0006_web_project_columns.sql": "0db1332f4e1db0ec0158df8c79f4bcc82f3121c65b3e292f51757d8414fff385",
}


class MigrationFilesTest(unittest.TestCase):
    def test_done_steps_unchanged(self) -> None:
        import hashlib

        from app.db import MIGRATIONS_DIR

        files = {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                 for path in sorted(MIGRATIONS_DIR.glob("*.sql"))}
        for name, digest in DONE_STEPS.items():
            self.assertEqual(files.get(name), digest, f"{name}: сделанный шаг схемы изменился — нужен новый шаг")
        self.assertEqual([number for number, _ in MIGRATIONS], list(range(1, len(files) + 1)))

    def test_bad_names_and_gaps_refused(self) -> None:
        from app.db import load_migrations

        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "0001_init.sql").write_text("SELECT 1;")
            Path(folder, "0003_skip.sql").write_text("SELECT 3;")
            with self.assertRaisesRegex(RuntimeError, "не подряд"):
                load_migrations(Path(folder))
            Path(folder, "0003_skip.sql").unlink()
            Path(folder, "2_Bad name.sql").write_text("SELECT 2;")
            with self.assertRaisesRegex(RuntimeError, "имя"):
                load_migrations(Path(folder))


@needs_database
class SchemaCase(unittest.IsolatedAsyncioTestCase):
    async def test_migrations_run_once(self) -> None:
        db = await database_for(self)
        again = Database(test_url(), max_size=1)
        self.assertEqual(await again.open(), [])                       # всё уже сделано — второй запуск ничего не меняет
        await again.close()
        versions = await db.run(lambda conn: [row["version"] for row in conn.execute(
            "SELECT version FROM schema_migrations ORDER BY version")])
        self.assertEqual(versions, [version for version, _ in MIGRATIONS])

    async def test_pool_survives_database_restart(self) -> None:
        db = await database_for(self)
        await db.run(lambda conn: conn.execute("SELECT 1"))            # соединение лежит в пуле
        killer = psycopg.connect(test_url(), autocommit=True)
        self.addCleanup(killer.close)
        killer.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                       "WHERE application_name = 'codexlab' AND pid <> pg_backend_pid()")  # как перезапуск PostgreSQL
        row = await db.run(lambda conn: conn.execute("SELECT 1 AS one").fetchone())
        self.assertEqual(row, {"one": 1})                                 # пул проверил и заменил оборванное

    async def test_busy_table_retries_and_then_gives_up(self) -> None:
        """Шаг схемы ждёт чужую блокировку таблицы не дольше lock_timeout, откатывается и повторяется:
        отпустили — шаг сделан; держат все попытки — ошибка, схема не тронута."""
        import psycopg

        import app.db as dbmod

        db = await database_for(self)
        step = (999, "ALTER TABLE orders ADD COLUMN lock_check integer")
        settings = {"MIGRATIONS": (*MIGRATIONS, step), "MIGRATE_LOCK_TIMEOUT": "200ms",
                    "MIGRATE_ATTEMPTS": 3, "MIGRATE_RETRY_PAUSE": 0.3}

        async def cleanup() -> None:
            def work(conn) -> None:
                conn.execute("ALTER TABLE orders DROP COLUMN IF EXISTS lock_check")
                conn.execute("DELETE FROM schema_migrations WHERE version = 999")
            await db.run(work)
        self.addAsyncCleanup(cleanup)

        def holder(seconds: float) -> None:
            """Другая машина: долгий запрос держит таблицу orders."""
            with psycopg.connect(test_url(), autocommit=False) as conn:
                conn.execute("LOCK TABLE orders IN ACCESS SHARE MODE")
                time.sleep(seconds)

        async def migrate_while_held(seconds: float):
            thread = asyncio.create_task(asyncio.to_thread(holder, seconds))
            await asyncio.sleep(0.2)                        # блокировка взята
            with mock.patch.multiple(dbmod, **settings):
                try:
                    return await db.migrate()
                finally:
                    await thread

        # Держат все три попытки — LockNotAvailable, шаг не записан
        with self.assertRaises(psycopg.errors.LockNotAvailable):
            await migrate_while_held(3.0)
        done = await db.run(lambda conn: conn.execute(
            "SELECT count(*) AS n FROM schema_migrations WHERE version = 999").fetchone())
        self.assertEqual(done["n"], 0)

        # Отпустили после первой попытки — шаг сделан со второй
        self.assertEqual(await migrate_while_held(0.5), [999])

    async def test_time_columns_compare_bytewise(self) -> None:
        db = await database_for(self)
        rows = await db.run(lambda conn: conn.execute(
            "SELECT table_name, column_name, collation_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND column_name IN ('created_at', 'updated_at', 'done_at', 'day')").fetchall())
        self.assertTrue(rows)
        self.assertEqual({row["collation_name"] for row in rows}, {"C"}, rows)   # «раньше / позже» — как в SQLite


@needs_database
class ConcurrencyCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        db = await database_for(self)
        self.storage, self.news, self.studio = Storage(db), NewsStore(db), StudioStore(db)

    def slow(self) -> None:
        for target in ("app.storage.utc_now", "app.studio.store.utc_now"):
            patcher = mock.patch(target, slow_clock)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_same_order_twice_at_once_is_one_order(self) -> None:
        fields = dict(client_id="order-race1", name="Али", phone="+998901234567", telegram="", project="Лендинг",
                      estimate="от 3 млн", text="ТЗ", brief_json="{}")
        self.slow()
        results = await asyncio.gather(*(self.storage.add_order(**fields) for _ in range(4)))
        self.assertEqual({number for number, _ in results}, {1})
        self.assertEqual(sum(created for _, created in results), 1)
        self.assertEqual(len(await self.storage.last(10)), 1)

    async def test_daily_limit_holds_under_fast_clicks(self) -> None:
        self.slow()
        results = await asyncio.gather(*(self.studio.create_within_limit(BRIEF, f"s{i}", 42, SINCE, 2) for i in range(4)))
        self.assertEqual(sum(project is not None for project in results), 2)
        self.assertEqual(await self.studio.count_since(42, SINCE), 2)

    async def test_two_workers_never_take_one_project(self) -> None:
        await self.studio.create_project(BRIEF, "only")
        self.slow()
        taken = await asyncio.gather(self.studio.next_job(), self.studio.next_job())
        self.assertEqual(sum(job is not None for job in taken), 1)

    async def test_double_rating_counts_once(self) -> None:
        project = await self.studio.create_project(BRIEF, "rated", chat_id=5)
        self.slow()
        await asyncio.gather(self.studio.rate(project.id, 5, ["critic"]), self.studio.rate(project.id, 4, ["critic"]))
        self.assertEqual((await self.studio.agent_stats())["critic"]["score_n"], 1)

    async def test_group_chat_ids_fit(self) -> None:
        group = -1001234567890                                          # у групп Telegram номер длиннее 32 бит
        self.assertTrue(await self.news.subscribe(group, "Группа"))
        self.assertFalse(await self.news.subscribe(group))
        news_id = await self.news.add_news("Новость", "Текст")
        self.assertEqual(await self.news.recipients(news_id), [group])
        project = await self.studio.create_project(BRIEF, "group", chat_id=group)
        self.assertEqual((await self.studio.get(project.id)).chat_id, group)


@needs_database
class ImportCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = await database_for(self)

    def _old_files(self) -> None:
        """Файлы SQLite в том виде, в каком их писал прежний сервер."""
        with sqlite3.connect(self.root / "orders.sqlite3") as conn:
            conn.execute("CREATE TABLE orders (number INTEGER PRIMARY KEY AUTOINCREMENT, client_id TEXT NOT NULL UNIQUE, "
                         "created_at TEXT NOT NULL, name TEXT NOT NULL, phone TEXT NOT NULL, telegram TEXT NOT NULL, "
                         "project TEXT NOT NULL, estimate TEXT NOT NULL, text TEXT NOT NULL, brief_json TEXT NOT NULL, "
                         "delivered INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0)")
            conn.execute("INSERT INTO orders VALUES (5, 'order-old', '2026-10-01T10:00:00+00:00', 'Али', '+998901112233', '', "
                         "'Лендинг', 'от 3 млн', 'ТЗ', '{}', 1, 1)")
            conn.execute("CREATE TABLE events (day TEXT NOT NULL, name TEXT NOT NULL, count INTEGER NOT NULL DEFAULT 0, "
                         "PRIMARY KEY (day, name))")
            conn.execute("INSERT INTO events VALUES ('2026-10-01', 'visit', 12)")
        with sqlite3.connect(self.root / "news.sqlite3") as conn:
            conn.execute("CREATE TABLE subscribers (chat_id INTEGER PRIMARY KEY, name TEXT NOT NULL DEFAULT '', "
                         "subscribed INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)")
            conn.execute("INSERT INTO subscribers VALUES (-1009876543210, 'Группа', 1, '2026-10-01', '2026-10-01')")
        for name in ("orders.sqlite3", "news.sqlite3"):
            sqlite3.connect(self.root / name).close()

    async def test_import_keeps_numbers_and_continues_after_them(self) -> None:
        self._old_files()
        counts = await import_folder(self.db, self.root)
        self.assertEqual(counts, {"orders": 1, "events": 1, "subscribers": 1})
        storage, news = Storage(self.db), NewsStore(self.db)
        self.assertEqual((await storage.get(5)).name, "Али")
        self.assertEqual(await storage.totals("2026-10-01"), {"visit": 12})
        self.assertTrue(await news.is_subscribed(-1009876543210))
        number, created = await storage.add_order(client_id="order-new", name="Вали", phone="+998907778899", telegram="",
                                                  project="Магазин", estimate="от 9 млн", text="ТЗ", brief_json="{}")
        self.assertEqual((number, created), (6, True))                  # номера заявок продолжаются, а не начинаются с 1

    async def test_import_moves_client_sites_into_database(self) -> None:
        with sqlite3.connect(self.root / "studio.sqlite3") as conn:
            conn.execute("CREATE TABLE projects (id INTEGER PRIMARY KEY, token TEXT, slug TEXT, status TEXT, brief_json TEXT, "
                         "version INTEGER, created_at TEXT, updated_at TEXT)")
            conn.execute("INSERT INTO projects VALUES (3, 'tok', 'bakery', 'done', '{}', 2, '2026-10-01', '2026-10-02')")
        sqlite3.connect(self.root / "studio.sqlite3").close()
        folder = self.root / "sites" / "bakery"
        folder.mkdir(parents=True)
        for name, text in (("v1.html", "<p>первая</p>"), ("v2.html", "<p>вторая</p>"), ("index.html", "<p>вторая</p>")):
            (folder / name).write_text(text, encoding="utf-8")
        (self.root / "sites" / "nobody").mkdir()
        (self.root / "sites" / "nobody" / "v1.html").write_text("<p>без проекта</p>", encoding="utf-8")
        counts = await import_folder(self.db, self.root)
        self.assertEqual(counts, {"projects": 1, "studio_sites": 2})    # index.html — копия последней версии, не нужен
        studio = StudioStore(self.db)
        self.assertEqual(await studio.site_html("bakery"), "<p>вторая</p>")
        self.assertEqual(await studio.site_html("bakery", 1), "<p>первая</p>")
        self.assertIsNone(await studio.site_html("nobody", 1))

    async def test_import_refuses_folder_without_files(self) -> None:
        with self.assertRaises(ImportRefused):
            await import_folder(self.db, self.root)


if __name__ == "__main__":
    unittest.main()
