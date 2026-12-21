"""MCP-сервер Telegram. Тонкий слой: каждый инструмент передаёт вызов воркеру через unix-сокет.

Эндпоинты:
  POST /mcp            — MCP (streamable-http, JSON), требует Authorization: Bearer <MCP_AUTH_TOKEN>
  GET  /health         — состояние сервера и воркера (без секретов)
  POST /webhook-test   — тестовый приёмник вебхука: пишет полученные события в data/webhook_test.log
  GET  /webhook-test?token=<MCP_AUTH_TOKEN> — последние полученные тестовые события
"""
import asyncio
import hmac
import json
import os
import subprocess
import sys
import time
from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import Field
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.routing import Mount, Route

import config
from events_store import sign

INSTRUCTIONS = """Коннектор к Telegram-аккаунту пользователя (полный клиент, не бот).
Как работать:
- Чтобы написать человеку, передайте в `to` @ник, телефон, id чата или имя/ФИО из контактов.
  Если по имени найдено несколько людей, отправка НЕ выполняется — вернётся список candidates;
  уточните у пользователя и повторите с id нужного кандидата.
- Перед отправкой по имени, если есть сомнения, вызовите resolve_recipient.
- Новые входящие сообщения: get_unread (по всем чатам) или get_events (лента событий с after_id).
- Не отправляйте массовые рассылки: у аккаунта есть лимиты, Telegram может его ограничить.
- Ошибки приходят обычным ответом {"ok": false, "error": "..."} — прочитайте и объясните пользователю."""

mcp = FastMCP(
    "telegram",
    instructions=INSTRUCTIONS,
    stateless_http=True,
    json_response=True,
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)

# ---------------- связь с воркером ----------------

_last_spawn = 0.0


def _spawn_worker():
    global _last_spawn
    if time.time() - _last_spawn < 30:
        return
    _last_spawn = time.time()
    py = config.WORKER_PYTHON or sys.executable
    subprocess.Popen(
        [py, str(config.BASE_DIR / "worker.py")],
        cwd=str(config.BASE_DIR),
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True, close_fds=True,
    )


async def _connect():
    return await asyncio.open_unix_connection(config.SOCKET_PATH, limit=128 * 1024 * 1024)


async def _worker_call(method: str, **params) -> Any:
    params = {k: v for k, v in params.items() if v is not None}
    try:
        reader, writer = await _connect()
    except (FileNotFoundError, ConnectionRefusedError):
        if not config.AUTO_SPAWN_WORKER:
            return {"ok": False, "error": "Воркер Telegram не запущен. Запустите: python worker.py",
                    "error_kind": "internal"}
        _spawn_worker()
        for _ in range(30):
            await asyncio.sleep(1)
            try:
                reader, writer = await _connect()
                break
            except (FileNotFoundError, ConnectionRefusedError):
                continue
        else:
            return {"ok": False, "error": "Воркер Telegram не запустился. Смотрите data/worker.log",
                    "error_kind": "internal"}
    try:
        writer.write((json.dumps({"method": method, "params": params}, ensure_ascii=False) + "\n").encode())
        await writer.drain()
        line = await asyncio.wait_for(reader.readline(), timeout=120)
    finally:
        writer.close()
    resp = json.loads(line)
    if resp.get("ok"):
        res = resp["result"]
        return {"ok": True, **res} if isinstance(res, dict) and "ok" not in res else res
    resp["ok"] = False
    resp.setdefault("error_kind", "input")
    return resp  # {"ok": false, "error": ..., "candidates": [...]?}


def _fit(result: Any, method: str) -> Any:
    """Ограничивает размер ответа: длинные списки укорачиваются, ответ остаётся корректным JSON."""
    if method == "download_media" or not isinstance(result, dict):
        return result
    if len(json.dumps(result, ensure_ascii=False, default=str)) <= config.MAX_RESPONSE_CHARS:
        return result
    for key in ("messages", "dialogs", "chats", "events", "contacts", "participants", "results"):
        items = result.get(key)
        if isinstance(items, list) and items:
            while items and len(json.dumps(result, ensure_ascii=False, default=str)) > config.MAX_RESPONSE_CHARS:
                items.pop(0 if key == "messages" else -1)
            result["truncated"] = True
            result["note"] = "Ответ укорочен по размеру — запросите меньше (limit) или по частям."
            break
    return result


async def worker_call(method: str, **params) -> Any:
    """Вызов воркера. Любая ошибка возвращается обычным ответом ok=false, а не ошибкой протокола MCP."""
    try:
        return _fit(await _worker_call(method, **params), method)
    except asyncio.TimeoutError:
        return {"ok": False, "error": "Telegram не ответил за 120 с. Повторите позже.", "error_kind": "telegram"}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"Внутренняя ошибка: {type(e).__name__}: {e}", "error_kind": "internal"}


# ---------------- инструменты ----------------

Chat = Annotated[str, Field(description="Чат: @ник, телефон, id чата, ссылка t.me или имя/название")]


@mcp.tool()
async def get_me() -> dict:
    """Какой Telegram-аккаунт подключён, режим только чтения, настроен ли вебхук."""
    return await worker_call("get_me")


@mcp.tool()
async def resolve_recipient(query: Annotated[str, Field(description="@ник, телефон, id или имя/ФИО")]) -> dict:
    """Найти человека или чат без отправки. status=found → match; status=ambiguous → candidates (уточните у пользователя)."""
    return await worker_call("resolve_recipient", query=query)


@mcp.tool()
async def list_dialogs(
    limit: int = 30,
    chat_type: Annotated[str, Field(description="Фильтр: private, group, channel, bot или пусто")] = "",
    unread_only: bool = False,
    query: Annotated[str, Field(description="Фильтр по названию чата")] = "",
) -> dict:
    """Список чатов (как в приложении): название, тип, непрочитанные, последнее сообщение."""
    return await worker_call("list_dialogs", limit=limit, chat_type_filter=chat_type,
                             unread_only=unread_only, query=query)


@mcp.tool()
async def read_messages(
    chat: Chat,
    limit: int = 20,
    offset_id: Annotated[int, Field(description="Читать сообщения старше этого id (листание назад)")] = 0,
    min_id: Annotated[int, Field(description="Только сообщения новее этого id")] = 0,
    since: Annotated[str, Field(description="Только начиная с даты ISO, напр. 2026-11-17T00:00:00")] = "",
    from_user: Annotated[str, Field(description="Только от этого участника (для групп)")] = "",
) -> dict:
    """История сообщений чата, от старых к новым."""
    return await worker_call("read_messages", chat=chat, limit=limit, offset_id=offset_id, min_id=min_id,
                             since=since, from_user=from_user)


@mcp.tool()
async def get_message(chat: Chat, message_id: int) -> dict:
    """Одно сообщение целиком (и сообщение, на которое оно отвечает)."""
    return await worker_call("get_message", chat=chat, message_id=message_id)


@mcp.tool()
async def get_unread(max_chats: int = 20, per_chat: int = 10, include_channels: bool = False,
                     include_muted: bool = False) -> dict:
    """Все непрочитанные сообщения по всем чатам одним вызовом. Не помечает их прочитанными."""
    return await worker_call("get_unread", max_chats=max_chats, per_chat=per_chat,
                             include_channels=include_channels, include_muted=include_muted)


@mcp.tool()
async def search_messages(query: str, chat: Annotated[str, Field(description="Чат; пусто — по всем чатам")] = "",
                          limit: int = 20) -> dict:
    """Поиск сообщений по тексту — в одном чате или по всему аккаунту."""
    return await worker_call("search_messages", query=query, chat=chat, limit=limit)


@mcp.tool()
async def mark_as_read(chat: Chat) -> dict:
    """Пометить все сообщения в чате прочитанными."""
    return await worker_call("mark_as_read", chat=chat)


@mcp.tool()
async def search_contacts(query: Annotated[str, Field(description="Имя, фамилия, ФИО или ник")], limit: int = 20) -> dict:
    """Поиск по контактам и диалогам (имя, ФИО, ник)."""
    return await worker_call("search_contacts", query=query, limit=limit)


@mcp.tool()
async def list_contacts(limit: int = 200) -> dict:
    """Список контактов аккаунта."""
    return await worker_call("list_contacts", limit=limit)


@mcp.tool()
async def add_contact(phone: Annotated[str, Field(description="Телефон в международном формате, напр. +79991234567")],
                      first_name: str, last_name: str = "") -> dict:
    """Добавить контакт по номеру телефона."""
    return await worker_call("add_contact", phone=phone, first_name=first_name, last_name=last_name)


@mcp.tool()
async def get_user_info(user: Chat) -> dict:
    """Информация о пользователе: имя, ник, телефон (если виден), «о себе», статус."""
    return await worker_call("get_user_info", user=user)


@mcp.tool()
async def send_message(
    to: Annotated[str, Field(description="Получатель: @ник, телефон, id чата или имя/ФИО из контактов")],
    text: Annotated[str, Field(description="Текст. Поддерживается Markdown: **жирный**, __курсив__, `код`, [ссылка](url)")],
    reply_to: Annotated[int, Field(description="id сообщения, на которое ответить")] = 0,
    parse_mode: Annotated[str, Field(description="md, html или text")] = "md",
    silent: Annotated[bool, Field(description="Отправить без звука уведомления")] = False,
) -> dict:
    """Отправить сообщение. Если по имени найдено несколько людей — НЕ отправляет и возвращает candidates."""
    return await worker_call("send_message", to=to, text=text, reply_to=reply_to, parse_mode=parse_mode,
                             silent=silent)


@mcp.tool()
async def send_file(
    to: Annotated[str, Field(description="Получатель: @ник, телефон, id чата или имя")],
    file_url: Annotated[str, Field(description="Ссылка на файл (скачивается сервером)")] = "",
    file_base64: Annotated[str, Field(description="Или содержимое файла в base64")] = "",
    file_name: str = "",
    caption: str = "",
    as_voice: bool = False,
    force_document: Annotated[bool, Field(description="Отправить фото/видео как файл, без сжатия")] = False,
) -> dict:
    """Отправить файл, фото или документ."""
    return await worker_call("send_file", to=to, file_url=file_url, file_base64=file_base64, file_name=file_name,
                             caption=caption, as_voice=as_voice, force_document=force_document)


@mcp.tool()
async def edit_message(chat: Chat, message_id: int, text: str) -> dict:
    """Изменить текст своего сообщения."""
    return await worker_call("edit_message", chat=chat, message_id=message_id, text=text)


@mcp.tool()
async def delete_messages(chat: Chat, message_ids: list[int], for_everyone: bool = True) -> dict:
    """Удалить сообщения (по умолчанию — у всех участников)."""
    return await worker_call("delete_messages", chat=chat, message_ids=message_ids, for_everyone=for_everyone)


@mcp.tool()
async def forward_messages(from_chat: Chat, message_ids: list[int],
                           to: Annotated[str, Field(description="Куда переслать")]) -> dict:
    """Переслать сообщения в другой чат."""
    return await worker_call("forward_messages", from_chat=from_chat, message_ids=message_ids, to=to)


@mcp.tool()
async def pin_message(chat: Chat, message_id: int, unpin: bool = False) -> dict:
    """Закрепить (или открепить) сообщение."""
    return await worker_call("pin_message", chat=chat, message_id=message_id, unpin=unpin)


@mcp.tool()
async def send_reaction(chat: Chat, message_id: int, emoji: str = "👍") -> dict:
    """Поставить реакцию на сообщение (пустой emoji — убрать)."""
    return await worker_call("send_reaction", chat=chat, message_id=message_id, emoji=emoji)


@mcp.tool()
async def get_chat_info(chat: Chat) -> dict:
    """Информация о чате, группе или канале: название, описание, число участников."""
    return await worker_call("get_chat_info", chat=chat)


@mcp.tool()
async def list_participants(chat: Chat, limit: int = 100, search: str = "") -> dict:
    """Участники группы или канала (если есть права их видеть)."""
    return await worker_call("list_participants", chat=chat, limit=limit, search=search)


@mcp.tool()
async def join_chat(link: Annotated[str, Field(description="Ссылка-приглашение t.me/+... или @публичный_чат")]) -> dict:
    """Вступить в группу или подписаться на канал."""
    return await worker_call("join_chat", link=link)


@mcp.tool()
async def leave_chat(chat: Chat) -> dict:
    """Покинуть группу или канал (личные чаты не трогает)."""
    return await worker_call("leave_chat", chat=chat)


@mcp.tool()
async def download_media(chat: Chat, message_id: int) -> dict:
    """Скачать файл из сообщения. Возвращает base64 (лимит размера — MAX_DOWNLOAD_MB)."""
    return await worker_call("download_media", chat=chat, message_id=message_id)


@mcp.tool()
async def get_events(after_id: Annotated[int, Field(description="Вернуть события новее этого event_id")] = 0,
                     limit: int = 50) -> dict:
    """Лента новых входящих сообщений, накопленных воркером (то же, что уходит на вебхук).
    Сохраните last_event_id и передайте его в следующий раз как after_id."""
    return await worker_call("get_events", after_id=after_id, limit=limit)


@mcp.tool()
async def webhook_status() -> dict:
    """Состояние вебхука: адрес, сколько событий доставлено, в очереди, с ошибкой."""
    return await worker_call("webhook_status")


@mcp.tool()
async def test_webhook() -> dict:
    """Отправить тестовое событие на вебхук."""
    return await worker_call("test_webhook")


# ---------------- HTTP-приложение ----------------

def _token_ok(value: str) -> bool:
    return bool(config.MCP_AUTH_TOKEN) and hmac.compare_digest(value or "", config.MCP_AUTH_TOKEN)


async def health(request: Request):
    hb = {}
    try:
        hb = json.loads(config.HEARTBEAT_FILE.read_text())
    except (OSError, ValueError):
        pass
    alive = bool(hb) and time.time() - hb.get("ts", 0) < 90
    return JSONResponse({
        "server": "ok",
        "worker_alive": alive,
        "telegram_connected": hb.get("connected") if alive else None,
        "session_present": config.SESSION_FILE.exists(),
        "read_only": config.READ_ONLY,
    })


async def webhook_test(request: Request):
    if request.method == "GET":
        if not _token_ok(request.query_params.get("token", "")):
            return PlainTextResponse("unauthorized", status_code=401)
        try:
            lines = config.WEBHOOK_TEST_LOG.read_text(encoding="utf-8").splitlines()[-20:]
        except OSError:
            lines = []
        return JSONResponse([json.loads(x) for x in lines])
    body = await request.body()
    sig_ok = None
    if config.WEBHOOK_SECRET:
        sig_ok = hmac.compare_digest(request.headers.get("x-telegram-mcp-signature", ""), sign(body))
        if not sig_ok:
            return PlainTextResponse("bad signature", status_code=401)
    try:
        payload = json.loads(body)
    except ValueError:
        return PlainTextResponse("bad json", status_code=400)
    with open(config.WEBHOOK_TEST_LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps({"received": time.time(), "signature_ok": sig_ok, "payload": payload},
                           ensure_ascii=False) + "\n")
    return JSONResponse({"ok": True})


class BearerAuth:
    """Пропускает /mcp с токеном: Bearer, X-API-Key, ?token= или путь /t/<токен>/mcp."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            path = scope["path"]
            if path.startswith("/t/"):
                parts = path.split("/", 3)  # ['', 't', token, rest]
                if not _token_ok(parts[2] if len(parts) > 2 else ""):
                    return await self._deny(scope, receive, send)
                scope = dict(scope, path="/" + (parts[3] if len(parts) > 3 else "mcp"))
                scope["raw_path"] = scope["path"].encode()
                return await self.app(scope, receive, send)
            if path.startswith("/mcp"):
                headers = dict(scope.get("headers") or [])
                auth = headers.get(b"authorization", b"").decode()
                token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
                token = token or headers.get(b"x-api-key", b"").decode().strip()
                if not token:
                    from urllib.parse import parse_qs
                    token = (parse_qs(scope.get("query_string", b"").decode()).get("token") or [""])[0]
                if not _token_ok(token):
                    return await self._deny(scope, receive, send)
        await self.app(scope, receive, send)

    @staticmethod
    async def _deny(scope, receive, send):
        resp = JSONResponse({"error": "unauthorized"}, status_code=401, headers={"WWW-Authenticate": "Bearer"})
        await resp(scope, receive, send)


class LazySessionManager:
    """a2wsgi/Passenger не присылают lifespan, поэтому менеджер MCP-сессий запускаем при первом запросе."""

    def __init__(self, app):
        self.app = app
        self._ready = None
        self._lock = None

    async def _ensure(self):
        if self._ready is not None and self._ready.is_set():
            return
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            if self._ready is not None and self._ready.is_set():
                return
            self._ready = asyncio.Event()
            ready = self._ready

            async def runner():
                async with mcp.session_manager.run():
                    ready.set()
                    await asyncio.Event().wait()

            asyncio.get_running_loop().create_task(runner())
            await ready.wait()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            # обычный ASGI-сервер (uvicorn): отвечаем на lifespan сами, менеджер стартует лениво
            while True:
                msg = await receive()
                if msg["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif msg["type"] == "lifespan.shutdown":
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        await self._ensure()
        await self.app(scope, receive, send)


_mcp_app = mcp.streamable_http_app()
_inner = Starlette(routes=[
    Route("/health", health),
    Route("/webhook-test", webhook_test, methods=["GET", "POST"]),
    Mount("/", app=_mcp_app),
])
app = LazySessionManager(BearerAuth(_inner))


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host=os.getenv("HOST", "127.0.0.1"), port=int(os.getenv("PORT", "8010")))
