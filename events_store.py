"""Очередь входящих событий (SQLite) и доставка на вебхук с повторами."""
import asyncio
import hashlib
import hmac
import json
import logging
import sqlite3
import time

import httpx

import config

log = logging.getLogger("events")


class EventsStore:
    def __init__(self, path=config.DB_FILE):
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("""
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created REAL NOT NULL,
                chat_id INTEGER,
                payload TEXT NOT NULL,
                delivered INTEGER DEFAULT 0,
                attempts INTEGER DEFAULT 0,
                next_try REAL DEFAULT 0,
                last_error TEXT,
                last_status INTEGER
            )""")
        self.db.commit()

    def add_event(self, chat_id: int, payload: dict) -> int:
        cur = self.db.execute(
            "INSERT INTO events(created, chat_id, payload, delivered) VALUES (?,?,?,?)",
            (time.time(), chat_id, json.dumps(payload, ensure_ascii=False), 0 if config.WEBHOOK_URL else -1),
        )
        self.db.commit()
        return cur.lastrowid

    def list_events(self, after_id: int, limit: int) -> dict:
        rows = self.db.execute(
            "SELECT id, created, payload, delivered FROM events WHERE id > ? ORDER BY id LIMIT ?",
            (after_id, limit),
        ).fetchall()
        events = []
        for rid, created, payload, delivered in rows:
            p = json.loads(payload)
            p["event_id"] = rid
            p["webhook_delivered"] = delivered == 1
            events.append(p)
        return {"count": len(events), "last_event_id": events[-1]["event_id"] if events else after_id,
                "events": events}

    def stats(self) -> dict:
        q = lambda sql: self.db.execute(sql).fetchone()[0]
        last_err = self.db.execute(
            "SELECT id, last_status, last_error FROM events WHERE last_error IS NOT NULL ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return {
            "events_total": q("SELECT COUNT(*) FROM events"),
            "delivered": q("SELECT COUNT(*) FROM events WHERE delivered=1"),
            "pending": q(f"SELECT COUNT(*) FROM events WHERE delivered=0 AND attempts<{config.WEBHOOK_MAX_ATTEMPTS}"),
            "failed": q(f"SELECT COUNT(*) FROM events WHERE delivered=0 AND attempts>={config.WEBHOOK_MAX_ATTEMPTS}"),
            "last_error": {"event_id": last_err[0], "http_status": last_err[1], "error": last_err[2]} if last_err else None,
        }

    def cleanup(self):
        self.db.execute("DELETE FROM events WHERE created < ?", (time.time() - config.EVENTS_RETENTION_DAYS * 86400,))
        self.db.commit()

    def _due(self, limit=20):
        return self.db.execute(
            "SELECT id, payload, attempts FROM events WHERE delivered=0 AND attempts<? AND next_try<=? ORDER BY id LIMIT ?",
            (config.WEBHOOK_MAX_ATTEMPTS, time.time(), limit),
        ).fetchall()

    def _mark(self, eid, ok, attempts, status=None, error=None):
        if ok:
            self.db.execute("UPDATE events SET delivered=1, attempts=?, last_status=?, last_error=NULL WHERE id=?",
                            (attempts, status, eid))
        else:
            backoff = min(600, 5 * (2 ** (attempts - 1)))
            self.db.execute("UPDATE events SET attempts=?, next_try=?, last_status=?, last_error=? WHERE id=?",
                            (attempts, time.time() + backoff, status, (error or "")[:500], eid))
        self.db.commit()


def sign(body: bytes) -> str:
    return "sha256=" + hmac.new(config.WEBHOOK_SECRET.encode(), body, hashlib.sha256).hexdigest()


async def delivery_loop(store: EventsStore):
    if not config.WEBHOOK_URL:
        log.info("WEBHOOK_URL не задан — события только сохраняются (инструмент get_events)")
        return
    headers_base = {"Content-Type": "application/json", "User-Agent": "telegram-mcp-webhook/1.0",
                    **config.WEBHOOK_HEADERS}
    last_cleanup = 0.0
    async with httpx.AsyncClient(timeout=15) as http:
        while True:
            try:
                for eid, payload, attempts in store._due():
                    p = json.loads(payload)
                    p["event_id"] = eid
                    body = json.dumps(p, ensure_ascii=False).encode()
                    headers = dict(headers_base)
                    headers["X-Event-Id"] = str(eid)
                    if config.WEBHOOK_SECRET:
                        headers["X-Telegram-MCP-Signature"] = sign(body)
                    try:
                        r = await http.post(config.WEBHOOK_URL, content=body, headers=headers)
                        ok = 200 <= r.status_code < 300
                        store._mark(eid, ok, attempts + 1, r.status_code, None if ok else r.text[:300])
                        log.info("webhook event=%s status=%s", eid, r.status_code)
                    except httpx.HTTPError as e:
                        store._mark(eid, False, attempts + 1, None, repr(e))
                        log.warning("webhook event=%s error=%r", eid, e)
                if time.time() - last_cleanup > 3600:
                    store.cleanup()
                    last_cleanup = time.time()
            except Exception:
                log.exception("ошибка в цикле доставки")
            await asyncio.sleep(3)
