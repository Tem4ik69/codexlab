"""Запуск проверок: unit — без базы, integration — с тестовой базой (классы с @needs_database), all — все.

    python tests/run.py unit           # быстро, PostgreSQL не нужен
    python tests/run.py integration    # нужна база: TEST_DATABASE_URL, README «Проверки для разработчика»
    python tests/run.py all            # то же, что python -m unittest discover -s tests

В CI это две задачи tests.yml: unit — без базы, integration — с PostgreSQL той же версии, что на машине админки.
Модуль, который не импортируется, показывается в обоих режимах — ошибка не теряется.
"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS.parent))        # app/ — из корня репозитория


def _cases(suite: unittest.TestSuite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from _cases(item)
        else:
            yield item


def main(level: str) -> int:
    if level not in ("unit", "integration", "all"):
        print("Что запускать: unit, integration или all", file=sys.stderr)
        return 2
    if level == "unit":
        os.environ["CODEXLAB_TESTS"] = "unit"
    found = unittest.defaultTestLoader.discover(str(TESTS), top_level_dir=str(TESTS))
    chosen = unittest.TestSuite()
    for case in _cases(found):
        broken = type(case).__name__ == "_FailedTest"          # модуль не импортировался — в любом режиме
        needs = bool(getattr(type(case), "needs_database", False))
        if broken or level == "all" or needs == (level == "integration"):
            chosen.addTest(case)
    print(f"Проверки: {level}, {chosen.countTestCases()} шт.", file=sys.stderr)
    result = unittest.TextTestRunner(verbosity=2 if "-v" in sys.argv else 1).run(chosen)
    if chosen.countTestCases() == 0:
        print("Ни одной проверки не выбрано", file=sys.stderr)
        return 1
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "all"))
