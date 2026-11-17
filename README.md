# Telegram MCP for GigaCowork

MCP-коннектор к Telegram-аккаунту (полноценный клиент на Telethon/MTProto, не бот):
чтение чатов, отправка по @нику, телефону или ФИО из контактов, файлы, группы,
плюс **вебхук** о новых входящих сообщениях.

## Статус: отложено до зарубежного сервера

| Что | Состояние |
|---|---|
| Код (27 инструментов, вебхук, очередь событий) | готов |
| Локальный тест без Telegram: MCP, авторизация, поиск по ФИО/телефону/@нику, READ_ONLY, вебхук с подписью | пройден |
| Тест на реальном Telegram-аккаунте | **не проводился** |
| Развёртывание на российском хостинге (reg.ru) | **невозможно** — см. ниже |

**Почему не на reg.ru.** Проверка 17.11.2026 с сервера reg.ru (server117): обычный интернет работает
(1.1.1.1:443, 8.8.8.8:443 — OK), HTTPS Bot API `api.telegram.org` отвечает, но **все дата-центры Telegram
для пользовательских клиентов (MTProto) недоступны на портах 443, 80 и 5222** — DC1–DC5 и 91.108.4.0/22.
Это ограничения РКН на сети хостинга, на стороне сервера их не обойти.

**Следующий шаг:** развернуть на зарубежном сервере (VPS вне РФ) по инструкции ниже — вместо Passenger
запускать `uvicorn server:app` + `worker.py` через systemd или Docker, начать с `manage.py diag`.
Запасной вариант: оставить коннектор на российском хостинге, а соединение с Telegram пустить
через прокси на зарубежном VPS (`TG_PROXY=socks5://...` или `mtproxy://...`).

## Запуск на VPS (systemd)

```bash
cd /opt && git clone https://github.com/otstoyotstoy/Telegram-MCP-for-GigaCowork telegram-mcp && cd telegram-mcp
python3 -m venv venv && ./venv/bin/pip install -r requirements.txt
./venv/bin/python manage.py init-env && nano .env     # TG_API_ID, TG_API_HASH, AUTO_SPAWN_WORKER=false
./venv/bin/python manage.py diag && ./venv/bin/python manage.py login
```
Два сервиса: `worker.py` и `uvicorn server:app --host 127.0.0.1 --port 8010`, перед ними — nginx с HTTPS,
проксирующий `/mcp`, `/health`, `/webhook-test` на 127.0.0.1:8010. Примеры юнитов — в `deploy/`.

## Как устроено

```
AI-платформа ──HTTPS /mcp──► server.py (Passenger/uvicorn) ──unix-сокет──► worker.py ──MTProto──► Telegram
                                                                              │
                                                     новые сообщения ─────────┴──► WEBHOOK_URL
```

- **worker.py** — единственный процесс с соединением к Telegram (одна сессия — одно соединение).
  Принимает команды от MCP-сервера, ловит входящие сообщения, складывает их в очередь
  (`data/events.sqlite3`) и доставляет на вебхук с повторами и HMAC-подписью.
- **server.py** — MCP-инструменты (27 шт.), `/health`, тестовый приёмник `/webhook-test`.
  Если воркер не запущен, сервер запускает его сам; на всякий случай есть ещё cron.

## Развёртывание на reg.ru (виртуальный хостинг)

### 0. Проверка доступа к Telegram
```bash
cd ~/telegram-mcp && ./venv/bin/python manage.py diag
```
Если все DC «FAIL» — нужен прокси в `TG_PROXY` (например, SOCKS5 на своём VPS) или другой сервер.

### 1. Поддомен
Панель reg.ru → «Сайты» → добавить поддомен, например `tg.example.ru`;
в настройках сайта включить **CGI-скрипты** и **Python 3.12**, выпустить SSL (Let's Encrypt).

### 2. Код и окружение
```bash
cd ~ && git clone https://github.com/otstoyotstoy/Telegram-MCP-for-GigaCowork telegram-mcp && cd telegram-mcp
python3.12 -m venv venv
./venv/bin/pip install -U pip && ./venv/bin/pip install -r requirements.txt
./venv/bin/python manage.py init-env        # создаст .env и сгенерирует секреты
nano .env                                    # впишите TG_API_ID и TG_API_HASH
chmod +x run_worker.sh
```

### 3. Вход в Telegram (один раз)
```bash
./venv/bin/python manage.py diag     # должно быть «MTProto-соединение OK»
./venv/bin/python manage.py login    # телефон → код из Telegram → пароль 2FA
```
Сессия хранится зашифрованной в `data/session.enc` (ключ — `SESSION_KEY` в `.env`).
В Telegram → Настройки → Устройства появится «Telegram MCP Connector».

### 4. Подключение к сайту
```bash
cp ~/telegram-mcp/passenger_wsgi.py ~/www/tg.example.ru/passenger_wsgi.py
mkdir -p ~/www/tg.example.ru/tmp && touch ~/www/tg.example.ru/tmp/restart.txt
```
Проверка: `curl https://tg.example.ru/health`

### 5. Cron-страховка воркера
Панель reg.ru → «Планировщик задач (cron)», каждые 5 минут:
```
/bin/bash $HOME/telegram-mcp/run_worker.sh
```
(в панели укажите полный путь, например `/var/www/u1234567/data/telegram-mcp/run_worker.sh`).

### 6. Тест вебхука
В `.env`: `WEBHOOK_URL=https://tg.example.ru/webhook-test`, затем
`./venv/bin/python manage.py stop-worker`. Напишите аккаунту сообщение с другого телефона и откройте
`https://tg.example.ru/webhook-test?token=<MCP_AUTH_TOKEN>` — там будет событие.
Состояние: `./venv/bin/python manage.py status`.

### 7. Подключение к платформе
- URL MCP: `https://tg.example.ru/mcp`
- Заголовок: `Authorization: Bearer <MCP_AUTH_TOKEN>`
- Вебхук: адрес приёма платформы → `WEBHOOK_URL`; если платформа требует свой токен —
  `WEBHOOK_HEADERS={"Authorization": "Bearer ..."}`.
- Когда всё проверено: `READ_ONLY=false` и `manage.py stop-worker` (перезапустится сам).

## Формат вебхука

`POST WEBHOOK_URL`, заголовки `X-Event-Id`, `X-Telegram-MCP-Signature: sha256=<HMAC(WEBHOOK_SECRET, body)>`:
```json
{
  "event": "new_message",
  "event_id": 42,
  "account_id": 123456789,
  "chat": {"id": 987654321, "type": "private", "name": "Иван Петров", "username": "ivanp"},
  "message": {"id": 5511, "date": "2026-11-17T19:20:00+00:00", "text": "Добрый день!", "out": false,
              "sender_id": 987654321, "sender_name": "Иван Петров", "media": null},
  "mentioned": false
}
```
Ответ 2xx — доставлено; иначе повтор с нарастающей паузой (до `WEBHOOK_MAX_ATTEMPTS`).
Если платформа не умеет принимать вебхуки, те же события доступны инструментом `get_events`.

## Безопасность
- `data/session.enc` + `SESSION_KEY` = полный доступ к аккаунту. Не публикуйте `.env` и `data/`.
- Начинайте с `READ_ONLY=true`. Лимиты отправки: `SEND_LIMIT_PER_MIN`, `SEND_LIMIT_PER_DAY`.
- `ALLOW_CHATS` / `DENY_CHATS` ограничивают, с какими чатами работает коннектор.
- Отправка по имени не выполняется, если найдено несколько людей — возвращается список кандидатов.
- Отозвать доступ: Telegram → Настройки → Устройства → завершить сеанс, или `manage.py logout`.

## Команды
| Команда | Что делает |
|---|---|
| `manage.py init-env` | создать `.env`, сгенерировать секреты |
| `manage.py diag` | проверить доступ к Telegram с сервера |
| `manage.py login` | войти в аккаунт |
| `manage.py status` | состояние воркера и вебхука |
| `manage.py stop-worker` | перезапуск воркера (после правки `.env`) |
| `manage.py logout` | выйти и удалить сессию |

## Локальный тест (без Telegram)
```bash
pip install -r requirements.txt
python tests/test_local.py .
```
