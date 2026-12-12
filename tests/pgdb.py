"""Тестовая база PostgreSQL для проверок.

Адрес — TEST_DATABASE_URL, по умолчанию postgresql://codexlab:codexlab@localhost:5432/codexlab_test.
Каждая проверка начинает с пустых таблиц, поэтому в имени базы обязательно слово «test»: так проверки
не сотрут настоящую базу, даже если адрес перепутали.

Проверки с базой (integration) помечаются @needs_database у класса; без метки — unit, им база не нужна.
tests/run.py запускает unit, integration или всё; в режиме unit (CODEXLAB_TESTS=unit) проверка, которая
всё-таки пошла в базу, сразу падает с подсказкой поставить метку.
"""
from __future__ import annotations

import os
import unittest
from typing import TypeVar

import psycopg
from psycopg.conninfo import conninfo_to_dict

from app.db import Conn, Database

DEFAULT_URL = "postgresql://codexlab:codexlab@localhost:5432/codexlab_test"

C = TypeVar("C", bound=type)


def needs_database(case: C) -> C:
    """Метка класса проверок: нужна тестовая база (integration). tests/run.py отбирает по ней."""
    setattr(case, "needs_database", True)
    return case


#: Одна команда — тестовая база в Docker, та же версия, что на машине админки (README, «Проверки для разработчика»)
DOCKER_HINT = ("docker run -d --name codexlab-test-db -p 5432:5432 -e POSTGRES_USER=codexlab "
               "-e POSTGRES_PASSWORD=codexlab -e POSTGRES_DB=codexlab_test mirror.gcr.io/library/postgres:18.7")

# Итог проверки связи с базой — один на весь прогон: без базы каждая проверка ждала бы пул 30 секунд
_reachable: str | None = None


def test_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL", "").strip() or DEFAULT_URL
    name = str(conninfo_to_dict(url).get("dbname", ""))
    if "test" not in name:
        raise RuntimeError(f"TEST_DATABASE_URL указывает на базу «{name}»: в имени тестовой базы должно быть слово test. "
                           "Проверки очищают таблицы — на настоящей базе они стёрли бы данные.")
    return url


def _empty_tables(conn: Conn) -> None:
    tables = [row["tablename"] for row in conn.execute(
        "SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND tablename <> 'schema_migrations'")]
    if tables:
        conn.execute("TRUNCATE " + ", ".join(f'"{name}"' for name in tables) + " RESTART IDENTITY CASCADE")


def _require_reachable(url: str) -> None:
    """База отвечает — дальше; нет — сразу понятная ошибка (и у следующих проверок — та же, без ожидания)."""
    global _reachable
    if os.environ.get("CODEXLAB_TESTS") == "unit":
        raise RuntimeError("Проверка ходит в базу, а запущены только unit: пометьте её класс @needs_database "
                           "(from pgdb import needs_database) — тогда она пойдёт в integration.")
    if _reachable is None:
        try:
            psycopg.connect(url, connect_timeout=3).close()
            _reachable = ""
        except psycopg.OperationalError as error:
            parts = conninfo_to_dict(url)
            where = f"{parts.get('host', 'localhost')}:{parts.get('port', 5432)}/{parts.get('dbname', '')}"
            first = str(error).strip().splitlines()[0] if str(error).strip() else type(error).__name__
            reason = first.rsplit(": ", 1)[-1]          # «Connection refused» — без длинного начала
            _reachable = (f"Тестовая база PostgreSQL {where} не отвечает ({reason}). Поднимите её одной командой:\n"
                          f"  {DOCKER_HINT}\n"
                          "или задайте адрес в TEST_DATABASE_URL (README, «Проверки для разработчика»).")
    if _reachable:
        raise RuntimeError(_reachable)


async def fresh_database() -> Database:
    """Открытая база с последней схемой и пустыми таблицами. После проверки — await db.close()."""
    _require_reachable(test_url())
    db = Database(test_url(), max_size=4)
    await db.open()
    await db.run(_empty_tables)
    return db


async def database_for(case: unittest.IsolatedAsyncioTestCase) -> Database:
    """Одна чистая база на проверку: хранилища одной проверки видят одни и те же данные. Закрывается сама."""
    db = getattr(case, "_pgdb", None)
    if db is None:
        db = await fresh_database()
        case.addAsyncCleanup(db.close)
        setattr(case, "_pgdb", db)
    return db
