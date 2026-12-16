"""Ссылка клиента на страницу хода работ (/studio/p/<токен>): перевыпуск.

Запуск:  python -m app.studio.links bodom-coffee   — новая ссылка проекта с адресом сайта /sites/bodom-coffee/

По ссылке видна вся переписка агентов о проекте, и срока у неё нет. Если ссылка попала не туда (переслали,
утекла из чата), перевыпустите её: прежняя сразу перестаёт открываться, новую отправьте клиенту сами.
Запускать на машине админки (роль базы codexlab_web менять проекты не может).
"""
from __future__ import annotations

import argparse
import asyncio
import sys

from app.config import Config, ConfigError
from app.db import Database
from app.studio.store import StudioStore
from app.studio.web import SLUG


async def reissue(store: StudioStore, slug: str, public_url: str = "") -> str | None:
    """Новая ссылка проекта. None — проекта с таким адресом нет."""
    token = await store.reissue_token(slug)
    return None if token is None else f"{public_url}/studio/p/{token}"


async def _main(cfg: Config, slug: str) -> int:
    db = Database(cfg.database_url, max_size=1)
    await db.open(migrate=False)
    try:
        link = await reissue(StudioStore(db), slug, cfg.public_url)
    finally:
        await db.close()
    if link is None:
        print(f"Проекта с адресом /sites/{slug}/ нет.")
        return 1
    print(f"Готово: прежняя ссылка больше не открывается. Новая: {link}")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m app.studio.links",
                                     description="Перевыпуск ссылки клиента на страницу хода работ.")
    parser.add_argument("slug", help="адрес сайта проекта: bodom-coffee для /sites/bodom-coffee/")
    args = parser.parse_args()
    if not SLUG.match(args.slug):
        sys.exit("Адрес проекта — латиница, цифры и дефис, например bodom-coffee.")
    try:
        cfg = Config.from_env()
    except ConfigError as exc:
        sys.exit(f"Ошибка в настройках (.env): {exc}")
    if not cfg.database_url:
        sys.exit("Ошибка в настройках (.env): не задан DATABASE_URL.")
    sys.exit(asyncio.run(_main(cfg, args.slug)))


if __name__ == "__main__":
    main()
