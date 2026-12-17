# Студия ИИ-агентов и новости

Код — `app/studio/web.py` (`setup_studio`). Все адреса этого файла заводятся только при
`STUDIO_ENABLED=1`. **Сейчас студия выключена** (решение 12.12) — на сайте их нет. Общие правила —
[README.md](README.md).

## Машина сайта

### `GET /sites/{slug}`

`301` на `/sites/{slug}/`. `slug` — `[a-z0-9-]{1,48}`, иначе `404`.

### `GET /sites/{slug}/`
### `GET /sites/{slug}/v{version}`

Сайт клиента: последняя версия или версия `version` (1–4 цифры). Нет — `404`. В страницу сервер кладёт
одноразовый токен формы заявки (`<meta name="wl-form-token">`); `Cache-Control: no-store`; CSP разрешает
только `runtime.js` по хешу.

### `POST /api/sites/{slug}/lead`

Заявка с формы сайта клиента. Тело — [lead-request.schema.json](schemas/lead-request.schema.json), до 8 КБ
и 3 с; ответ — [lead-response.schema.json](schemas/lead-response.schema.json) с токеном для следующей
заявки.

| Статус | Когда |
| --- | --- |
| `400` | не JSON; нет имени или в телефоне меньше 7 цифр |
| `403` | не со страницы этого сайта (`Origin` / `Sec-Fetch-Site` / `Referer`); токен формы неверный или уже потрачен — «обновите страницу» |
| `404` | нет такого сайта |
| `408`, `413` | тело шло дольше 3 с; больше 8 КБ |
| `429` | 5 заявок за 10 минут с адреса; 100 в час на сайт (тревога в Telegram раз в час) |

Ловушка `website` — `200` без токена, заявка не сохраняется. После сохранения — событие `studio`
([bot-events.md](bot-events.md)).

### `GET /studio/p/{token}`

Страница хода работ для клиента по ссылке. `token` — `[A-Za-z0-9_-]{10,40}`, иначе `404`. Скрипт —
`GET /studio/council.js` с этой же машины.

### `GET /studio/council.js`

Скрипт страницы хода работ.

### `GET /api/studio/p/{token}/feed`

Ход работ: [studio-feed.schema.json](schemas/studio-feed.schema.json) — карточка проекта без токена, чата,
расходов и ошибок ([project-card.schema.json](schemas/project-card.schema.json)); агенты; сообщения после `?after=<id>` (до 300); задачи. Нет проекта — `404`.

### `GET /api/news`

Последние 10 новостей: [news-list.schema.json](schemas/news-list.schema.json).

## Машина админки

Пароль — как в [admin.md](admin.md).

### `GET /council`
### `GET /council/council.js`

Страница совета агентов и её скрипт. Скрипт — только с машины админки: на этой странице вводят
`ADMIN_PASSWORD`, машина сайта не должна иметь возможности его подменить.

### `POST /api/council/login`

Пароль в `Authorization` (лимиты неудач — как у служебного API) меняется на куки сессии `council_session`:
`HttpOnly`, `Secure`, `SameSite=Strict`, путь `/api/council`, 12 часов. Ответ —
[ok.schema.json](schemas/ok.schema.json). Сессии — в памяти процесса: после перезапуска войти снова.

### `POST /api/council/logout`

Сессия забывается, куки стирается. Всегда `200`.

### `GET /api/council/state`

Сессия или пароль. Агенты, последние 50 проектов ([project.schema.json](schemas/project.schema.json): карточка
и ещё токен ссылки, чат клиента, расходы, ошибка), уроки, задачи —
[council-state.schema.json](schemas/council-state.schema.json). Ни сессии, ни пароля — `401` без
учёта в лимитах неудач.

### `GET /api/council/feed`

Сессия или пароль. `?after=<id>` и `?project=<id>` — сообщения (до 300) и задачи проекта:
[council-feed.schema.json](schemas/council-feed.schema.json). Не число — `400`.

### `POST /api/studio/projects`

Новый проект: [project-request.schema.json](schemas/project-request.schema.json) → 
[project-response.schema.json](schemas/project-response.schema.json). Без `business` — `400`. Будит
студию.

### `POST /api/studio/projects/{id}/revise`

Правки клиента в очередь: [revise-request.schema.json](schemas/revise-request.schema.json) → `ok`.
Нет готового проекта — `404`; пустой `request` — `400`.

### `POST /api/studio/projects/{id}/rate`

Оценка клиента 1–5: [rate-request.schema.json](schemas/rate-request.schema.json) →
[rate-response.schema.json](schemas/rate-response.schema.json) — сколько уроков агентов поменялось.

### `POST /api/news`

Новость в рассылку подписчикам бота: [news-request.schema.json](schemas/news-request.schema.json) →
[news-response.schema.json](schemas/news-response.schema.json). Без `title` — `400`; новости выключены —
`503`. В Telegram администраторам — номер, адрес и заголовок.
