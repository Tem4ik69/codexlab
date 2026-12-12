"""Какие ошибки Telegram — вина конкретного чата, а какие — сбой связи или самого Telegram.

Вина чата (400, 403, чат не найден, слишком большой файл, группа стала супергруппой): повтор в тот же чат
ничего не изменит, такую попытку можно засчитать. Всё остальное — сеть, 5xx, «подождите» (429), неверный
токен, второй экземпляр бота — к адресату отношения не имеет: попытку не считаем, проход прерываем и
повторяем позже, иначе короткий сбой связи навсегда помечает заявки и подписчиков «не доставлено».
"""
from __future__ import annotations

from aiogram.exceptions import (TelegramBadRequest, TelegramEntityTooLarge, TelegramForbiddenError,
                                TelegramMigrateToChat, TelegramNotFound)

CHAT_FAULTS = (TelegramBadRequest, TelegramForbiddenError, TelegramNotFound, TelegramEntityTooLarge,
               TelegramMigrateToChat)


def chat_fault(exc: BaseException) -> bool:
    """True — ошибка из-за адресата (400/403); False — сбой связи или Telegram, попытку не считать."""
    return isinstance(exc, CHAT_FAULTS)
