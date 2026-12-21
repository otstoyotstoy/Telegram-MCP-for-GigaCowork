"""Локальная проверка без настоящего Telegram: IPC, MCP через a2wsgi (как в Passenger), авторизация,
поиск по ФИО, READ_ONLY, вебхук с подписью."""
import asyncio
import json
import os
import sys
import tempfile
import threading
import time
from wsgiref.simple_server import WSGIRequestHandler, make_server

from cryptography.fernet import Fernet

tmp = tempfile.mkdtemp()
os.environ.update({
    "DATA_DIR": tmp, "MCP_AUTH_TOKEN": "tok123", "SESSION_KEY": Fernet.generate_key().decode(),
    "WEBHOOK_URL": "http://127.0.0.1:8765/webhook-test", "WEBHOOK_SECRET": "sec",
    "READ_ONLY": "true", "AUTO_SPAWN_WORKER": "false", "TG_API_ID": "1", "TG_API_HASH": "x",
})
sys.path.insert(0, sys.argv[1])

from telethon import types  # noqa: E402

import config  # noqa: E402
import worker  # noqa: E402
from events_store import EventsStore, delivery_loop  # noqa: E402
from ops import TelegramOps  # noqa: E402


def U(i, first, last="", username=None, phone=None, contact=True):
    return types.User(id=i, first_name=first, last_name=last, username=username, phone=phone,
                      contact=contact, access_hash=1)


USERS = [
    U(101, "Иван", "Петров", "ivanp", "79991112233"),
    U(102, "Иван", "Сидоров", None, "79994445566"),
    U(103, "Алёна", "Смирнова", "alena_s"),
    U(104, "Пётр", "Иванов"),
]


class FakeDialog:
    def __init__(self, e):
        self.entity, self.id, self.name = e, e.id, f"{e.first_name} {e.last_name}"


class FakeClient:
    async def get_me(self):
        return U(1, "Тест", "Аккаунт", "me_test", contact=False)

    async def get_entity(self, x):
        for u in USERS:
            if x in (u.id, u.username):
                return u
        raise ValueError("not found")


class FakeOps(TelegramOps):
    async def _contacts(self, force=False):
        return USERS

    async def _dialogs(self, force=False):
        return [FakeDialog(u) for u in USERS]


def run_wsgi():
    from wsgi import application

    class Quiet(WSGIRequestHandler):
        def log_message(self, *a):
            pass

    make_server("127.0.0.1", 8765, application, handler_class=Quiet).serve_forever()


async def main():
    store = EventsStore()
    ops = FakeOps(FakeClient(), store)
    await worker.serve_ipc(ops)
    asyncio.create_task(delivery_loop(store))
    threading.Thread(target=run_wsgi, daemon=True).start()
    await asyncio.sleep(1)

    import httpx
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    url = "http://127.0.0.1:8765/mcp"
    # 1. без токена → 401
    async with httpx.AsyncClient() as h:
        r = await h.post(url, json={})
        print("без токена:", r.status_code)
        assert r.status_code == 401
        assert (await h.post(url + "?token=wrong", json={})).status_code == 401
        print("health:", (await h.get("http://127.0.0.1:8765/health")).json())

    results = {}

    async def mcp_calls():
        async with streamablehttp_client(url, headers={"Authorization": "Bearer tok123"}) as (r, w, _):
            async with ClientSession(r, w) as s:
                await s.initialize()
                tools = await s.list_tools()
                results["tools"] = [t.name for t in tools.tools]

                async def call(name, **kw):
                    res = await s.call_tool(name, kw)
                    return json.loads(res.content[0].text)

                results["get_me"] = await call("get_me")
                results["ivan"] = await call("resolve_recipient", query="Иван")
                results["ivan_petrov"] = await call("resolve_recipient", query="петров иван")
                results["alena_yo"] = await call("resolve_recipient", query="Алена Смирнова")
                results["phone8"] = await call("resolve_recipient", query="8 (999) 111-22-33")
                results["at"] = await call("resolve_recipient", query="@alena_s")
                results["latin_noat"] = await call("resolve_recipient", query="ivanp")
                results["nobody"] = await call("resolve_recipient", query="Василий")
                results["send_ro"] = await call("send_message", to="@ivanp", text="hi")
                config.READ_ONLY = False
                results["send_ambig"] = await call("send_message", to="Иван", text="hi")
                results["test_webhook"] = await call("test_webhook")

    async def alt_auth():
        n = 0
        for u, hd in ((url + "?token=tok123", {}), ("http://127.0.0.1:8765/t/tok123/mcp", {}),
                      (url, {"X-API-Key": "tok123"})):
            async with streamablehttp_client(u, headers=hd) as (r, w, _):
                async with ClientSession(r, w) as s:
                    await s.initialize()
                    n += 1
        results["alt_auth"] = n

    await asyncio.to_thread(lambda: asyncio.run(alt_auth()))
    assert results["alt_auth"] == 3

    # клиент MCP в отдельном потоке/цикле, чтобы не блокировать IPC-воркер
    await asyncio.to_thread(lambda: asyncio.run(mcp_calls()))

    print("инструментов:", len(results["tools"]), results["tools"])
    for k, v in results.items():
        if k != "tools":
            print(f"{k}: {json.dumps(v, ensure_ascii=False)[:300]}")

    assert results["ivan"]["status"] == "ambiguous" and len(results["ivan"]["candidates"]) >= 2
    assert results["ivan_petrov"]["match"]["id"] == 101
    assert results["alena_yo"]["match"]["id"] == 103
    assert results["phone8"]["match"]["id"] == 101
    assert results["at"]["match"]["id"] == 103
    assert "error" in results["nobody"]
    assert "READ_ONLY" in results["send_ro"]["error"] and results["send_ro"]["ok"] is False
    assert results["ivan_petrov"]["ok"] is True
    assert "candidates" in results["send_ambig"]

    await asyncio.sleep(5)
    async with httpx.AsyncClient() as h:
        got = (await h.get("http://127.0.0.1:8765/webhook-test?token=tok123")).json()
    print("вебхук получил:", json.dumps(got, ensure_ascii=False)[:300])
    assert got and got[-1]["signature_ok"] is True and got[-1]["payload"]["event"] == "test"
    print("webhook_status:", store.stats())
    print("\nВСЕ ПРОВЕРКИ ПРОЙДЕНЫ")


asyncio.run(main())
