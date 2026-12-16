-- Шаг 6. Карточка проекта для машины сайта — без контактов клиента.
--
-- Роль codexlab_web по шагу 4 читает таблицу projects целиком, а в ней
-- chat_id клиента, brief_json (бриф с телефоном, Telegram, почтой и адресом)
-- и spec_json (проверка 16.12, №4). Новый код машины сайта берёт проект из
-- представления project_cards: название, ниша и стиль из брифа, статус,
-- версия, оценки, token — без чата и контактов.
--
-- Шаг только добавляет: права роли на projects пока прежние. Этот шаг
-- выполняет машина админки до выкладки машины сайта, и прежний код сайта
-- (SELECT * FROM projects) должен работать и тогда, и при откате релиза
-- сайта. Права роли на projects сузятся отдельным следующим шагом — когда
-- новый код выложен на обе машины.
--
-- Бриф, который не разбирается как jsonb (например, с \u0000 из старых
-- записей), не роняет карточку: название — адрес сайта, ниша и стиль пустые.

CREATE VIEW project_cards AS
SELECT id, token, slug, status, version, review, rating, created_at,
       COALESCE(NULLIF(brief ->> 'business', ''), slug) AS name,
       COALESCE(brief ->> 'niche', '') AS niche,
       COALESCE(brief ->> 'style', '') AS style
FROM (SELECT p.*, CASE WHEN pg_input_is_valid(p.brief_json, 'jsonb') THEN p.brief_json::jsonb END AS brief
      FROM projects p) AS cards;

GRANT SELECT ON project_cards TO codexlab_web;
