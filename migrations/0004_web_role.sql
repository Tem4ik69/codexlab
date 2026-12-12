-- Шаг 4. Роль машины сайта codexlab_web — только то, что нужно посетителям.
--
-- Раньше машина сайта ходила в базу под codexlab — владельцем всех таблиц
-- (в Docker-образе ещё и суперпользователем): взлом единственной внешней
-- машины открывал все заявки, подписчиков и брифы клиентов на чтение и
-- стирание. Теперь у неё своя роль:
--
-- | Таблица           | Права       | Зачем                                                   |
-- | ----------------- | ----------- | ------------------------------------------------------- |
-- | orders            | INSERT; читать только number и client_id | заявка с сайта; повтор той же заявки — тот же номер |
-- | events            | SELECT, INSERT, UPDATE (count) | шаги воронки — только счётчики               |
-- | leads             | INSERT; читать только id | заявка с сайта клиента                          |
-- | site_publications | SELECT      | тексты и цены сайта из админки                          |
-- | news              | SELECT      | новости на сайте                                        |
-- | projects, studio_sites, messages, tasks, agent_stats | SELECT | сайты клиентов и страница хода работ (с карточками агентов) |
-- | schema_migrations | SELECT      | машина сайта ждёт, пока машина админки обновит схему    |
--
-- Имён и телефонов из заявок машина сайта не читает. Подписчики бота,
-- уроки агентов, рассылки и их доставка — ей не видны вовсе.
--
-- Роль — без входа (NOLOGIN): вход и пароль ей даёт машина админки при
-- выкладке (release.sh admin, пароль — в env/web-db.env), в репозитории
-- пароля нет. Роли в PostgreSQL общие на весь сервер, поэтому — «если ещё нет».
-- Новая таблица, которая нужна сайту, — права в том же шаге схемы, что её создаёт.

DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'codexlab_web') THEN
        CREATE ROLE codexlab_web NOLOGIN;
    END IF;
END
$$;

GRANT USAGE ON SCHEMA public TO codexlab_web;

GRANT SELECT (number, client_id), INSERT ON orders TO codexlab_web;
GRANT SELECT, INSERT, UPDATE (count) ON events TO codexlab_web;
GRANT SELECT (id), INSERT ON leads TO codexlab_web;
GRANT SELECT ON site_publications, news, projects, studio_sites, messages, tasks, agent_stats,
    schema_migrations TO codexlab_web;
