-- Шаг 5. Бот помнит незаконченный разговор и выбор человека после релиза.
--
-- Раньше и то и другое жило в памяти процесса: релиз или перезапуск — и
-- клиент посреди конструктора ТЗ нажимает кнопку, а бот уже ничего не
-- помнит; язык и валюта, выбранные вручную, снова брались из Telegram.
--
-- bot_states — состояния aiogram (app/bot_state.py): на каком шаге человек
--   и что уже ответил. В data бывают имя, телефон и Telegram клиента, поэтому
--   незаконченное через 7 дней без движения удаляется (BOT_STATE_DAYS):
--   вернётся позже — начнёт заново.
-- chat_prefs — язык и валюта, которые человек выбрал сам; кроме номера чата,
--   личного здесь нет.
--
-- Обе таблицы нужны только боту на машине админки: роли машины сайта
-- (codexlab_web) прав на них нет. Время — текстом в UTC, как во всей схеме.

CREATE TABLE bot_states (
    key         text COLLATE "C" PRIMARY KEY,      -- бот:чат:пользователь:тема:бизнес:назначение
    chat_id     bigint NOT NULL,
    state       text,                              -- шаг: «Brief:phone»; NULL — разговора нет, только данные
    data        jsonb NOT NULL DEFAULT '{}'::jsonb,
    updated_at  text COLLATE "C" NOT NULL,         -- время в UTC
    CONSTRAINT bot_states_data_object CHECK (jsonb_typeof(data) = 'object')
);
CREATE INDEX bot_states_updated ON bot_states (updated_at);
CREATE INDEX bot_states_chat ON bot_states (chat_id);

CREATE TABLE chat_prefs (
    chat_id     bigint PRIMARY KEY,
    lang        text CHECK (lang IN ('ru', 'uz', 'en')),       -- NULL — как в настройках Telegram
    cur         text CHECK (cur IN ('uzs', 'usd')),            -- NULL — сумы
    updated_at  text COLLATE "C" NOT NULL
);
