"""Зашифрованное хранение строки сессии Telegram и создание клиента."""
import os
from urllib.parse import urlparse

from cryptography.fernet import Fernet, InvalidToken
from telethon import TelegramClient
from telethon.sessions import StringSession

import config


def _fernet() -> Fernet:
    if not config.SESSION_KEY:
        raise RuntimeError("SESSION_KEY не задан в .env (выполните: python manage.py init-env)")
    return Fernet(config.SESSION_KEY.encode())


def save_session(session_string: str) -> None:
    data = _fernet().encrypt(session_string.encode())
    tmp = config.SESSION_FILE.with_suffix(".tmp")
    tmp.write_bytes(data)
    os.chmod(tmp, 0o600)
    tmp.replace(config.SESSION_FILE)


def load_session() -> str:
    if not config.SESSION_FILE.exists():
        raise RuntimeError("Сессия не найдена. Выполните вход: python manage.py login")
    try:
        return _fernet().decrypt(config.SESSION_FILE.read_bytes()).decode()
    except InvalidToken as e:
        raise RuntimeError("Не удалось расшифровать сессию: SESSION_KEY не совпадает") from e


def delete_session() -> None:
    if config.SESSION_FILE.exists():
        config.SESSION_FILE.unlink()


def _proxy_kwargs() -> dict:
    if not config.TG_PROXY:
        return {}
    u = urlparse(config.TG_PROXY)
    if u.scheme in ("socks5", "socks4", "http"):
        proxy = {"proxy_type": u.scheme, "addr": u.hostname, "port": u.port, "rdns": True}
        if u.username:
            proxy["username"] = u.username
            proxy["password"] = u.password or ""
        return {"proxy": proxy}
    if u.scheme == "mtproxy":
        from telethon.network.connection import ConnectionTcpMTProxyRandomizedIntermediate

        return {
            "connection": ConnectionTcpMTProxyRandomizedIntermediate,
            "proxy": (u.hostname, u.port, u.username),
        }
    raise RuntimeError(f"Неизвестный тип TG_PROXY: {u.scheme}")


def make_client(session_string: str = "") -> TelegramClient:
    if not config.TG_API_ID or not config.TG_API_HASH:
        raise RuntimeError("TG_API_ID и TG_API_HASH не заданы в .env")
    return TelegramClient(
        StringSession(session_string),
        config.TG_API_ID,
        config.TG_API_HASH,
        device_model=config.TG_DEVICE_MODEL,
        system_version="Linux",
        app_version="1.0",
        lang_code="ru",
        system_lang_code="ru",
        connection_retries=5,
        retry_delay=3,
        auto_reconnect=True,
        **_proxy_kwargs(),
    )
