# Публичное API — машина сайта

Что видит посетитель `codexlab.uz`. Код — `app/web.py` (`create_app`), страница — `site/index.html`.
Общие правила (ошибки, заголовки, лимиты) — [README.md](README.md).

## Страницы сайта

### `GET /`
### `GET /index.html`
### `GET /examples`
### `GET /prices`
### `GET /about`
### `GET /partners`
### `GET /brief`

Страница сайта: один файл `site/index.html` с текстами и ценами последней публикации из админки
(`app/site_content.py`); по адресу остаются блоки этой страницы, заголовки и разметка для поиска — под
неё (`app/seo.py`).

- `?lang=uz` или `?lang=en` — язык; без него или с другим значением — русский.
- Ответ `200`, `text/html`; `ETag`, `Cache-Control: no-cache` — с `If-None-Match` ответ `304`.
- `Content-Security-Policy` — `script-src` разрешает по хешу только скрипты файла из git.
- `503` текстом — файла `site/index.html` нет.

### `GET /examples/`
### `GET /prices/`
### `GET /about/`
### `GET /partners/`
### `GET /brief/`

`301` на тот же адрес без косой черты (запрос сохраняется).

### `GET /robots.txt`
### `GET /sitemap.xml`

Для поисковиков. Адрес сайта — из админки («Адрес сайта»), иначе `PUBLIC_URL`, иначе из запроса.
Страницы, скрытые в админке, в `sitemap.xml` не попадают. `Cache-Control: public, max-age=3600`.

### `GET /{name}`

Файл подтверждения для поисковиков, `name` — `google<16 hex>.html`, `yandex_<16 hex>.html`, `BingSiteAuth.xml`, `<32 hex>.txt` (ключ IndexNow); лежит в
`site/verify/`. Нет файла — `404`.

### `GET /brand/{name}`
### `GET /favicon.ico`

Логотипы и значки из `site/brand/`: только плоские имена `[a-z0-9-]{1,40}.(png|svg|ico)`, иначе `404`.
`Cache-Control: public, max-age=86400`.

## API

### `GET /api/health`

Жив ли сервер. По `app` страница сайта узнаёт свой сервер заявок (тогда заявки уходят на сервер, а админка
публикует прямо на него).

- Снаружи (через Caddy) — только `{"app": "codexlab-site", "ok": true}`.
- Изнутри (без `X-Forwarded-For`, с адреса этой машины или частной сети: проверки выкладки, `watch.sh`) —
  ещё `role`, `publish`, `bot`, `site` (`git` / `published` / `merged` / `none`), `studio` (если студия
  включена), `tasks` — фоновые задачи `ok` / `stale` / `down` (машина админки).
- `Cache-Control: no-store`. Схема — [health.schema.json](schemas/health.schema.json).

### `GET /api/rate`

Курс доллара NBU для цен в USD. Сервер сам ходит на nbu.uz и кеширует курс.

- `200` — [rate.schema.json](schemas/rate.schema.json), `Cache-Control: public, max-age=600`.
- `503` — курса нет: источники не отвечают, а сохранённый курс слишком старый или его нет.

### `POST /api/order`

Заявка из конструктора ТЗ. Тело — [order-request.schema.json](schemas/order-request.schema.json),
ответ — [order-response.schema.json](schemas/order-response.schema.json): номер заявки.

- `id` — номер браузера: повтор с тем же `id` возвращает тот же номер и второй заявки не создаёт.
- Нужно: `text` (1–20 000 символов), `brief.name`, и телефон (не меньше 9 цифр) или ник Telegram `brief.tg`
  (4–32 символа `[A-Za-z0-9_]`). Иначе `400`.
- `brief.type` — тип проекта (`landing`, `corp`, `shop`, `app`, `bot`; остальные — «Проект»).
- `estimate` — вилка цены из браузера, сервер пишет её в заявку как текст. **В v0 цену не пересчитывает**
  (этап 1: `/api/order` считает сам по `shared/catalog.json`).
- Ловушка: непустое `website` — ответ как обычно (`200` и правдоподобный номер), но заявка не сохраняется.
- Ограничения: тело до 64 КБ (`413`), не дольше 15 с (`408`); 5 заявок за 10 минут с адреса и 600 новых
  в час со всех адресов (`429`; о закрытом приёме — тревога в Telegram).
- После сохранения — событие `order` ([bot-events.md](bot-events.md)): машина админки шлёт заявку в Telegram.

### `POST /api/event`

Счётчик воронки: сколько раз за день (по Ташкенту) случился шаг. Ни адреса, ни устройства не хранятся.
Тело — [event-request.schema.json](schemas/event-request.schema.json) (`visit`, `brief_start`,
`brief_done`), до 1 КБ. Ответ — [ok.schema.json](schemas/ok.schema.json); неизвестное событие — `400`;
30 событий за 10 минут с адреса — `429`.
