# Telegram MCP for GigaCowork

MCP-коннектор к **аккаунту** Telegram (полноценный клиент на Telethon/MTProto, не бот): все чаты и группы,
история, отправка по @нику, телефону или ФИО из контактов, файлы, плюс **вебхук** о новых входящих сообщениях.

Облегчённая версия через бота, которой не нужен VPN, — в репозитории
[TelegramBot-MCP-for-GigaCowork](https://github.com/otstoyotstoy/TelegramBot-MCP-for-GigaCowork).

| | Эта версия (аккаунт) | Бот-версия |
|---|---|---|
| Личные чаты | все чаты аккаунта, с историей | кто написал боту; через бизнес-подключение — новые личные чаты аккаунта |
| Группы | все | куда добавлен бот |
| Написать первым любому | да | нет |
| Сервер | VPS за рубежом **или VPS с VPN** | любой, в т.ч. виртуальный хостинг |

## Главное требование: сервер должен доставать до Telegram

Клиент аккаунта подключается к дата-центрам Telegram по протоколу MTProto. **Из российских сетей они
заблокированы** (проверено 17.11.2026 с хостинга reg.ru: DC1–DC5 недоступны на портах 443, 80 и 5222, при этом
обычный интернет работает). Поэтому подходит один из вариантов:

| Вариант | Что сделать | Оценка |
|---|---|---|
| **A. VPS за рубежом** | ничего дополнительно, Telegram доступен напрямую | ✅ проще и надёжнее всего |
| **B. VPS в РФ + VPN на уровне сервера** | клиент сам ставит на VPS VPN (WireGuard, AmneziaWG, Xray в режиме TUN и т.п.) — коннектор ничего не замечает | ✅ если у клиента есть свой VPN |
| **C. VPS в РФ + прокси для коннектора** | `TG_PROXY=socks5://user:pass@host:port` или `mtproxy://<secret>@host:443` — через прокси идёт только трафик к Telegram | ✅ точечно, остальной трафик сервера не трогается |
| ~~D. Виртуальный хостинг (reg.ru и т.п.)~~ | — | ❌ **нельзя** |

> ⚠️ **Почему нельзя виртуальный хостинг.** Там нет постоянных процессов, а VPN-клиенты и прокси, которые держат
> сетевой порт, хостинг убивает. 17.11.2026 попытка поднять VPN-клиент на reg.ru закончилась блокировкой
> **всех исходящих соединений аккаунта хостинга** («аномалия исходящего трафика») — перестали работать и другие
> коннекторы на том же хостинге. Используйте VPS.

Во всех вариантах проверка одна: `./venv/bin/python manage.py diag` — должно быть «MTProto-соединение OK».

## Статус
| Что | Состояние |
|---|---|
| Код: 27 инструментов, вебхук, очередь событий | готов |
| Авторизация как у других коннекторов: `?token=`, Bearer, `X-API-Key`, `/t/<токен>/mcp` | готово |
| Ошибки — обычным ответом `{"ok": false, ...}` (платформа не снимает инструменты) | готово |
| Локальный тест без Telegram (MCP, авторизация, поиск по ФИО/телефону/@нику, READ_ONLY, вебхук) | пройден |
| Тест на реальном аккаунте | ещё не проводился |

## Как устроено

```
AI-платформа ──HTTPS /mcp──► server.py (uvicorn) ──unix-сокет──► worker.py ──MTProto──► Telegram
                                                                     │        (напрямую / VPN / TG_PROXY)
                                            новые сообщения ─────────┴──► WEBHOOK_URL
```

- **worker.py** — единственный процесс с соединением к Telegram (одна сессия — одно соединение). Принимает
  команды от MCP-сервера, ловит входящие сообщения, складывает их в очередь (`data/events.sqlite3`) и доставляет
  на вебхук с повторами и HMAC-подписью.
- **server.py** — MCP-инструменты, `/health`, тестовый приёмник `/webhook-test`.

## Установка на VPS

### 1. Ключи Telegram
https://my.telegram.org → API development tools → создать приложение → **api_id** и **api_hash**.
Решите заранее, **чей аккаунт** подключаете: коннектор получит полный доступ к его переписке.
Надёжнее отдельный рабочий номер.

### 2. Код и окружение
```bash
sudo useradd -r -m -d /opt/telegram-mcp telegram-mcp   # отдельный пользователь (по желанию)
cd /opt && sudo -u telegram-mcp git clone https://github.com/otstoyotstoy/Telegram-MCP-for-GigaCowork telegram-mcp
cd telegram-mcp
python3 -m venv venv && ./venv/bin/pip install -r requirements.txt
./venv/bin/python manage.py init-env        # создаст .env и сгенерирует секреты
nano .env                                    # TG_API_ID, TG_API_HASH, AUTO_SPAWN_WORKER=false, при необходимости TG_PROXY
```

### 3. Проверка связи и вход
```bash
./venv/bin/python manage.py diag     # должно быть «MTProto-соединение OK»
./venv/bin/python manage.py login    # телефон → код из Telegram → пароль 2FA
```
Сессия хранится зашифрованной в `data/session.enc` (ключ — `SESSION_KEY` в `.env`).
В Telegram → Настройки → Устройства появится «Telegram MCP Connector».

### 4. Сервисы
```bash
sudo cp deploy/telegram-mcp-worker.service deploy/telegram-mcp-server.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now telegram-mcp-worker telegram-mcp-server
```
Перед сервером — nginx с HTTPS (`deploy/nginx.conf.example`, сертификат: `certbot --nginx`).
Проверка: `curl https://tg.example.ru/health` → `worker_alive: true`, `telegram_connected: true`.

### 5. Тест вебхука
В `.env`: `WEBHOOK_URL=https://tg.example.ru/webhook-test`, затем `sudo systemctl restart telegram-mcp-worker`.
Напишите аккаунту с другого телефона и откройте `https://tg.example.ru/webhook-test?token=<MCP_AUTH_TOKEN>`.

### 6. Подключение к GigaCowork
- URL: `https://tg.example.ru/mcp?token=<MCP_AUTH_TOKEN>` (авторизация «без авторизации»),
  или `https://tg.example.ru/mcp` + заголовок `Authorization: Bearer <MCP_AUTH_TOKEN>`.
  Работают также `X-API-Key: <токен>` и путь `/t/<токен>/mcp`.
- Вебхук: адрес приёма платформы → `WEBHOOK_URL`; если платформа требует свой токен —
  `WEBHOOK_HEADERS={"Authorization": "Bearer ..."}`.
- Когда всё проверено: `READ_ONLY=false` и `sudo systemctl restart telegram-mcp-worker`.

## Подключение через VPN или прокси (варианты B и C)

**Вариант B — VPN на уровне сервера.** Клиент настраивает VPN на VPS сам (своим провайдером или своим
сервером за рубежом). Коннектору ничего настраивать не нужно — достаточно, чтобы `manage.py diag` показывал OK.
Важно, чтобы VPN поднимался автоматически после перезагрузки сервера и не обрывал SSH.

**Вариант C — прокси только для Telegram** (`TG_PROXY` в `.env`):
- `socks5://user:pass@host:port` — SOCKS5-прокси. Это может быть прокси на другом сервере за рубежом или
  VPN-клиент на этом же VPS, который открывает локальный SOCKS5 на `127.0.0.1` (у Xray, sing-box и подобных
  это стандартная настройка — включайте авторизацию по логину и паролю).
- `mtproxy://<secret>@host:443` — MTProxy (поддерживаются secret с префиксом `dd`).

После изменения: `manage.py diag` → `sudo systemctl restart telegram-mcp-worker`.

Если VPN/прокси перестал работать, коннектор сам переподключится, когда связь вернётся;
`/health` в это время покажет `telegram_connected: false`.

## Формат вебхука

`POST WEBHOOK_URL`, заголовки `X-Event-Id`, `X-Telegram-MCP-Signature: sha256=<HMAC(WEBHOOK_SECRET, тело)>`:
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
Ответ 2xx — доставлено; иначе повтор с нарастающей паузой (до `WEBHOOK_MAX_ATTEMPTS`). При сетевых сбоях
событие может прийти повторно — отбрасывайте дубли по `event_id`. Если платформа не принимает вебхуки,
те же события доступны инструментом `get_events`.

## Безопасность
- `data/session.enc` + `SESSION_KEY` = полный доступ к аккаунту. Не публикуйте `.env` и `data/`.
- Начинайте с `READ_ONLY=true`. Лимиты отправки: `SEND_LIMIT_PER_MIN`, `SEND_LIMIT_PER_DAY`.
- `ALLOW_CHATS` / `DENY_CHATS` ограничивают, с какими чатами работает коннектор.
- Отправка по имени не выполняется, если найдено несколько людей — возвращается список кандидатов.
- Не делайте массовых рассылок: Telegram может ограничить аккаунт.
- Отозвать доступ: Telegram → Настройки → Устройства → завершить сеанс, или `manage.py logout`.

## Команды
| Команда | Что делает |
|---|---|
| `manage.py init-env` | создать `.env`, сгенерировать секреты |
| `manage.py diag` | проверить доступ к Telegram с сервера (напрямую или через `TG_PROXY`) |
| `manage.py login` | войти в аккаунт |
| `manage.py status` | состояние воркера и вебхука |
| `manage.py stop-worker` | остановить воркер (systemd поднимет его заново) |
| `manage.py logout` | выйти и удалить сессию |

## Локальный тест (без Telegram)
```bash
pip install -r requirements.txt
python tests/test_local.py .
```
