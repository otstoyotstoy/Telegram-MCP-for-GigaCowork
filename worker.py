"""Фоновый процесс: держит ОДНО соединение с Telegram, принимает команды от MCP-сервера
через unix-сокет и отправляет новые входящие сообщения на вебхук.

Запуск: python worker.py   (повторный запуск безопасен — второй экземпляр сразу завершится)
"""
import asyncio
import fcntl
import json
import logging
import os
import sys
import time
from logging.handlers import RotatingFileHandler

import config

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[RotatingFileHandler(config.LOG_FILE, maxBytes=2_000_000, backupCount=3, encoding="utf-8"),
              logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("worker")


def acquire_lock():
    f = open(config.LOCK_FILE, "a+")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        f.close()
        return None
    f.seek(0)
    f.truncate()
    f.write(str(os.getpid()))
    f.flush()
    return f


async def handle_ipc(ops, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
    from ops import OpError, call

    try:
        while True:
            line = await reader.readline()
            if not line:
                break
            try:
                req = json.loads(line)
                result = await call(ops, req.get("method", ""), req.get("params") or {})
                resp = {"ok": True, "result": result}
            except OpError as e:
                resp = {"ok": False, "error": str(e), **e.extra}
            except TypeError as e:
                resp = {"ok": False, "error": f"Неверные параметры: {e}"}
            except Exception as e:  # noqa: BLE001
                log.exception("ошибка метода")
                resp = {"ok": False, "error": f"{type(e).__name__}: {e}"}
            writer.write((json.dumps(resp, ensure_ascii=False, default=str) + "\n").encode())
            await writer.drain()
    finally:
        writer.close()


async def serve_ipc(ops):
    if os.path.exists(config.SOCKET_PATH):
        os.unlink(config.SOCKET_PATH)
    server = await asyncio.start_unix_server(lambda r, w: handle_ipc(ops, r, w), path=config.SOCKET_PATH,
                                             limit=128 * 1024 * 1024)
    os.chmod(config.SOCKET_PATH, 0o600)
    log.info("IPC слушает %s", config.SOCKET_PATH)
    return server


async def heartbeat(client):
    while True:
        try:
            config.HEARTBEAT_FILE.write_text(json.dumps({
                "ts": time.time(), "pid": os.getpid(), "connected": client.is_connected(),
            }))
        except OSError:
            pass
        await asyncio.sleep(20)


def register_handlers(client, ops, store):
    from telethon import events, utils

    from ops import chat_type, entity_brief, msg_to_dict

    @client.on(events.NewMessage(incoming=not config.WEBHOOK_INCLUDE_OUTGOING))
    async def on_new_message(event):
        try:
            chat = await event.get_chat()
            if chat is None:
                return
            t = chat_type(chat)
            t_norm = "private" if t in ("private", "bot") else t
            if t_norm not in config.WEBHOOK_CHAT_TYPES:
                return
            try:
                ops._check_access(chat)
            except Exception:
                return
            if not config.WEBHOOK_INCLUDE_MUTED:
                try:
                    dlg = next((d for d in ops._dialogs_cache if d.id == event.chat_id), None)
                    if dlg and dlg.dialog.notify_settings and dlg.dialog.notify_settings.mute_until:
                        return
                except Exception:
                    pass
            await event.get_sender()
            payload = {
                "event": "new_message",
                "account_id": ops.me.id if ops.me else None,
                "chat": entity_brief(chat),
                "message": msg_to_dict(event.message),
                "mentioned": bool(event.mentioned),
            }
            eid = store.add_event(event.chat_id, payload)
            log.info("новое сообщение chat=%s (%s) event=%s", utils.get_display_name(chat), t, eid)
        except Exception:
            log.exception("ошибка обработки входящего")


async def main():
    lock = acquire_lock()
    if lock is None:
        print("Воркер уже запущен.")
        return

    from events_store import EventsStore, delivery_loop
    from ops import TelegramOps
    from session_store import load_session, make_client

    store = EventsStore()
    client = make_client(load_session())
    backoff = 5
    server = None
    while True:
        try:
            await client.connect()
            if not await client.is_user_authorized():
                log.error("Сессия недействительна (вышли из аккаунта?). Выполните: python manage.py login")
                return
            ops = TelegramOps(client, store)
            await ops.warmup()
            log.info("подключено как %s (id=%s)", ops.me.first_name, ops.me.id)
            register_handlers(client, ops, store)
            if server is None:
                server = await serve_ipc(ops)
            tasks = [asyncio.create_task(heartbeat(client)), asyncio.create_task(delivery_loop(store))]
            backoff = 5
            await client.run_until_disconnected()
            for t in tasks:
                t.cancel()
            log.warning("соединение с Telegram потеряно, переподключаюсь")
        except Exception:
            log.exception("ошибка соединения, повтор через %s с", backoff)
        if server is not None:
            server.close()
            server = None
        try:
            await client.disconnect()
        except Exception:
            pass
        client = make_client(load_session())  # новый клиент; обработчики регистрируются заново
        await asyncio.sleep(backoff)
        backoff = min(backoff * 2, 300)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
