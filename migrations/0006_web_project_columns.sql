-- Шаг 6. Машина сайта читает из projects только то, что нужно посетителям.
--
-- По шагу 4 роль codexlab_web читала таблицу projects целиком, а в ней
-- chat_id клиента, brief_json (бриф с телефоном, Telegram, почтой и адресом)
-- и spec_json. Взлом машины сайта открывал их все (проверка 16.12, №4).
--
-- Теперь:
-- | Что            | Права                         | Зачем                                              |
-- | -------------- | ----------------------------- | -------------------------------------------------- |
-- | projects       | только id, slug, version      | сайт клиента по адресу /sites/<slug>/ (studio_sites) |
-- | project_cards  | SELECT                        | заявка с сайта и страница хода работ по ссылке     |
--
-- project_cards — представление с карточкой проекта: из брифа в нём только
-- название, ниша и стиль, без контактов клиента. Представление читает
-- projects правами владельца (codexlab), поэтому самой таблицы роли сайта
-- больше не нужно. token в карточке есть: по нему страница хода работ
-- находит проект. NUL (\u0000) в брифе jsonb не принимает — его убираем
-- до разбора, чтобы такой бриф не ронял карточку.

CREATE VIEW project_cards AS
SELECT id, token, slug, status, version, review, rating, created_at,
       COALESCE(NULLIF(replace(brief_json, '\u0000', '')::jsonb ->> 'business', ''), slug) AS name,
       COALESCE(replace(brief_json, '\u0000', '')::jsonb ->> 'niche', '') AS niche,
       COALESCE(replace(brief_json, '\u0000', '')::jsonb ->> 'style', '') AS style
FROM projects;

REVOKE SELECT ON projects FROM codexlab_web;
GRANT SELECT (id, slug, version) ON projects TO codexlab_web;
GRANT SELECT ON project_cards TO codexlab_web;
