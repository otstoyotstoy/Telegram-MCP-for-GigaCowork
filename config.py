"""Настройки коннектора: читаются из .env рядом с кодом."""
import json
import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")


def _bool(name: str, default: bool = False) -> bool:
    v = os.getenv(name)
    if v is None or v == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on", "да")


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "") or default)
    except ValueError:
        return default


def _list(name: str) -> list[str]:
    raw = os.getenv(name, "") or ""
    return [x.strip().lower().lstrip("@") for x in raw.split(",") if x.strip()]


# --- Telegram ---
TG_API_ID = _int("TG_API_ID", 0)
TG_API_HASH = os.getenv("TG_API_HASH", "")
TG_PROXY = os.getenv("TG_PROXY", "")  # socks5://user:pass@host:port или mtproxy://secret@host:port
TG_DEVICE_MODEL = os.getenv("TG_DEVICE_MODEL", "Telegram MCP Connector")

# --- Хранилище ---
DATA_DIR = Path(os.getenv("DATA_DIR", str(BASE_DIR / "data"))).resolve()
DATA_DIR.mkdir(parents=True, exist_ok=True)
SESSION_FILE = DATA_DIR / "session.enc"
SOCKET_PATH = str(DATA_DIR / "worker.sock")
LOCK_FILE = DATA_DIR / "worker.lock"
HEARTBEAT_FILE = DATA_DIR / "worker.heartbeat"
DB_FILE = DATA_DIR / "events.sqlite3"
LOG_FILE = DATA_DIR / "worker.log"
WEBHOOK_TEST_LOG = DATA_DIR / "webhook_test.log"

# --- Секреты ---
SESSION_KEY = os.getenv("SESSION_KEY", "")  # Fernet-ключ для шифрования сессии
MCP_AUTH_TOKEN = os.getenv("MCP_AUTH_TOKEN", "")

# --- Безопасность ---
READ_ONLY = _bool("READ_ONLY", True)
SEND_LIMIT_PER_MIN = _int("SEND_LIMIT_PER_MIN", 20)
SEND_LIMIT_PER_DAY = _int("SEND_LIMIT_PER_DAY", 300)
ALLOW_CHATS = _list("ALLOW_CHATS")  # если задано — работаем только с этими чатами (id или username)
DENY_CHATS = _list("DENY_CHATS")
MAX_DOWNLOAD_MB = _int("MAX_DOWNLOAD_MB", 10)
MAX_UPLOAD_MB = _int("MAX_UPLOAD_MB", 50)

# --- Вебхук ---
WEBHOOK_URL = os.getenv("WEBHOOK_URL", "")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "")
# Типы чатов, о новых сообщениях в которых сообщаем: private, group, channel
WEBHOOK_CHAT_TYPES = set(_list("WEBHOOK_CHAT_TYPES") or ["private", "group"])
WEBHOOK_INCLUDE_OUTGOING = _bool("WEBHOOK_INCLUDE_OUTGOING", False)
WEBHOOK_INCLUDE_MUTED = _bool("WEBHOOK_INCLUDE_MUTED", False)
try:
    WEBHOOK_HEADERS: dict = json.loads(os.getenv("WEBHOOK_HEADERS", "") or "{}")
except json.JSONDecodeError:
    WEBHOOK_HEADERS = {}
WEBHOOK_MAX_ATTEMPTS = _int("WEBHOOK_MAX_ATTEMPTS", 8)
EVENTS_RETENTION_DAYS = _int("EVENTS_RETENTION_DAYS", 7)

# --- Ответы инструментов ---
MAX_RESPONSE_CHARS = _int("MCP_MAX_RESPONSE_CHARS", 120000)

# --- Запуск воркера ---
WORKER_PYTHON = os.getenv("WORKER_PYTHON", "")
AUTO_SPAWN_WORKER = _bool("AUTO_SPAWN_WORKER", True)
