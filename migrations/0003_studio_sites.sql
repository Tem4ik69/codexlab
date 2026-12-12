-- Шаг 3. Сайты клиентов, которые собирает студия: каждая версия — строка. Так
-- их видят обе машины без общей папки.

CREATE TABLE studio_sites (
    project_id  bigint NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    version     integer NOT NULL,                  -- /sites/<slug>/v<версия>; последняя — по /sites/<slug>/
    html        text NOT NULL,
    created_at  text COLLATE "C" NOT NULL,
    PRIMARY KEY (project_id, version)
);
