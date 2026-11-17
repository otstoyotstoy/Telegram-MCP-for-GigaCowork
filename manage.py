"""Служебные команды.

  python manage.py init-env     — создать .env из примера и сгенерировать секреты
  python manage.py diag         — проверить доступ к Telegram и фоновые процессы
  python manage.py login        — войти в Telegram-аккаунт (код из Telegram + пароль 2FA)
  python manage.py status       — состояние воркера и вебхука
  python manage.py stop-worker  — остановить воркер (перезапустится сам при следующем запросе/cron)
  python manage.py logout       — выйти из аккаунта и удалить сессию
"""
import asyncio
import json
import os
import secrets
import shutil
import signal
import socket
import sys
import time
from getpass import getpass
from pathlib import Path

BASE = Path(__file__).resolve().parent
ENV = BASE / ".env"

TG_DCS = {
    "DC1": "149.154.175.53", "DC2": "149.154.167.51", "DC3": "149.154.175.100",
    "DC4": "149.154.167.91", "DC5": "91.108.56.130",
}


def init_env():
    from cryptography.fernet import Fernet

    if not ENV.exists():
        shutil.copy(BASE / ".env.example", ENV)
    text = ENV.read_text(encoding="utf-8")
    gen = {
        "MCP_AUTH_TOKEN": secrets.token_urlsafe(32),
        "SESSION_KEY": Fernet.generate_key().decode(),
        "WEBHOOK_SECRET": secrets.token_urlsafe(24),
    }
    lines = []
    for line in text.splitlines():
        key = line.split("=", 1)[0].strip()
        if key in gen and line.strip() == f"{key}=":
            line = f"{key}={gen[key]}"
            print(f"  {key} сгенерирован")
        lines.append(line)
    ENV.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(ENV, 0o600)
    print(f"Готово: {ENV}\nТеперь впишите TG_API_ID и TG_API_HASH.")


def diag():
    print("1) TCP до дата-центров Telegram (порт 443):")
    ok_count = 0
    for name, ip in TG_DCS.items():
        t = time.time()
        try:
            with socket.create_connection((ip, 443), timeout=5):
                ok_count += 1
                print(f"   {name} {ip}: OK ({(time.time() - t) * 1000:.0f} мс)")
        except OSError as e:
            print(f"   {name} {ip}: FAIL ({e})")
    print("2) Настоящее MTProto-соединение (нужны TG_API_ID/HASH):")
    try:
        import config
        from session_store import make_client

        async def probe():
            c = make_client("")
            t = time.time()
            await asyncio.wait_for(c.connect(), timeout=25)
            cfg = await c(__import__("telethon").functions.help.GetNearestDcRequest())
            await c.disconnect()
            return time.time() - t, cfg

        if config.TG_API_ID:
            dt, nearest = asyncio.run(probe())
            print(f"   OK за {dt:.1f} с, страна по мнению Telegram: {nearest.country}, ближайший DC: {nearest.nearest_dc}")
        else:
            print("   пропущено: TG_API_ID не задан")
    except Exception as e:  # noqa: BLE001
        print(f"   FAIL: {type(e).__name__}: {e}")
    print("\nИтог:", "доступ к Telegram есть" if ok_count else "Telegram недоступен с этого сервера — нужен прокси (TG_PROXY) или другой сервер")


def login():
    import config
    from session_store import make_client, save_session

    if not config.SESSION_KEY:
        sys.exit("Сначала: python manage.py init-env")

    async def run():
        client = make_client("")
        await client.connect()
        phone = input("Телефон аккаунта (+7...): ").strip()
        await client.send_code_request(phone)
        code = input("Код из Telegram (придёт в приложение): ").strip()
        from telethon.errors import SessionPasswordNeededError

        try:
            await client.sign_in(phone=phone, code=code)
        except SessionPasswordNeededError:
            await client.sign_in(password=getpass("Пароль двухэтапной проверки (2FA): "))
        me = await client.get_me()
        save_session(client.session.save())
        await client.disconnect()
        print(f"Вход выполнен: {me.first_name} {me.last_name or ''} (@{me.username}). Сессия зашифрована в {config.SESSION_FILE}")

    asyncio.run(run())
    stop_worker(quiet=True)


def _worker_pid():
    import config

    try:
        return int(config.LOCK_FILE.read_text().strip() or 0)
    except (OSError, ValueError):
        return 0


def stop_worker(quiet=False):
    pid = _worker_pid()
    if pid:
        try:
            os.kill(pid, signal.SIGTERM)
            if not quiet:
                print(f"Воркер {pid} остановлен.")
            return
        except ProcessLookupError:
            pass
    if not quiet:
        print("Воркер не запущен.")


def status():
    import config

    try:
        hb = json.loads(config.HEARTBEAT_FILE.read_text())
        age = time.time() - hb["ts"]
        print(f"Воркер: pid={hb['pid']}, последний сигнал {age:.0f} с назад, Telegram connected={hb['connected']}")
        if age > 90:
            print("  ВНИМАНИЕ: воркер давно не отвечал — вероятно, процесс был остановлен хостингом")
    except (OSError, ValueError, KeyError):
        print("Воркер: нет данных (ещё не запускался)")
    print("Сессия:", "есть" if config.SESSION_FILE.exists() else "НЕТ — выполните login")
    print("READ_ONLY:", config.READ_ONLY, "| WEBHOOK_URL:", config.WEBHOOK_URL or "(не задан)")
    if config.DB_FILE.exists():
        from events_store import EventsStore

        print("Вебхук:", json.dumps(EventsStore().stats(), ensure_ascii=False))


def logout():
    import config
    from session_store import delete_session, load_session, make_client

    if input("Выйти из аккаунта и удалить сессию? (да/нет): ").strip().lower() not in ("да", "yes", "y"):
        return
    stop_worker(quiet=True)

    async def run():
        c = make_client(load_session())
        await c.connect()
        await c.log_out()

    try:
        asyncio.run(run())
    except Exception as e:  # noqa: BLE001
        print(f"Выход на стороне Telegram не удался ({e}); сессия всё равно будет удалена.")
    delete_session()
    print("Сессия удалена. Также проверьте Telegram → Настройки → Устройства.")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    {"init-env": init_env, "diag": diag, "login": login, "status": status,
     "stop-worker": stop_worker, "logout": logout}.get(cmd, lambda: print(__doc__))()
