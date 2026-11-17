"""Операции с Telegram. Выполняются внутри воркера, у которого единственное соединение."""
import base64
import io
import random
import re
import time
from collections import deque
from datetime import datetime, timezone

import httpx
from telethon import TelegramClient, functions, types, utils
from telethon.errors import FloodWaitError, RPCError

import config


class OpError(Exception):
    """Ошибка, понятная пользователю/агенту."""

    def __init__(self, message: str, **extra):
        super().__init__(message)
        self.extra = extra


WRITE_METHODS = {
    "send_message", "send_file", "edit_message", "delete_messages", "forward_messages",
    "pin_message", "send_reaction", "join_chat", "leave_chat", "add_contact",
}


# ---------------- вспомогательное ----------------

def norm(s: str) -> str:
    s = (s or "").lower().replace("ё", "е")
    s = re.sub(r"[^\w\s@+]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def chat_type(entity) -> str:
    if isinstance(entity, types.User):
        return "bot" if entity.bot else "private"
    if isinstance(entity, types.Chat):
        return "group"
    if isinstance(entity, types.Channel):
        return "group" if entity.megagroup else "channel"
    return "unknown"


def entity_brief(entity) -> dict:
    d = {
        "id": utils.get_peer_id(entity),
        "type": chat_type(entity),
        "name": utils.get_display_name(entity),
        "username": getattr(entity, "username", None),
    }
    if isinstance(entity, types.User):
        d["phone"] = entity.phone
        d["is_contact"] = bool(entity.contact)
    return d


def iso(dt) -> str | None:
    return dt.astimezone(timezone.utc).isoformat() if dt else None


def media_info(msg) -> dict | None:
    if not msg.media:
        return None
    info = {"type": type(msg.media).__name__.replace("MessageMedia", "").lower()}
    f = msg.file
    if f:
        info.update({"file_name": f.name, "mime_type": f.mime_type, "size": f.size})
    if msg.photo:
        info["type"] = "photo"
    elif msg.voice:
        info["type"] = "voice"
    elif msg.video:
        info["type"] = "video"
    elif msg.sticker:
        info["type"] = "sticker"
    elif msg.document:
        info["type"] = "document"
    return info


def msg_to_dict(msg, chat=None) -> dict:
    sender = msg.sender
    d = {
        "id": msg.id,
        "chat_id": msg.chat_id,
        "date": iso(msg.date),
        "out": bool(msg.out),
        "text": msg.message or "",
        "sender_id": msg.sender_id,
        "sender_name": utils.get_display_name(sender) if sender else None,
        "sender_username": getattr(sender, "username", None) if sender else None,
        "reply_to_msg_id": msg.reply_to_msg_id,
        "media": media_info(msg),
    }
    if msg.edit_date:
        d["edited"] = iso(msg.edit_date)
    if msg.fwd_from:
        d["forwarded"] = True
    if chat is not None:
        d["chat_name"] = utils.get_display_name(chat)
    return d


class RateLimiter:
    def __init__(self, per_min: int, per_day: int):
        self.per_min, self.per_day = per_min, per_day
        self.minute: deque = deque()
        self.day: deque = deque()

    def check(self):
        now = time.time()
        while self.minute and now - self.minute[0] > 60:
            self.minute.popleft()
        while self.day and now - self.day[0] > 86400:
            self.day.popleft()
        if len(self.minute) >= self.per_min:
            raise OpError(f"Лимит отправки: не больше {self.per_min} в минуту. Подождите немного.")
        if len(self.day) >= self.per_day:
            raise OpError(f"Дневной лимит отправки ({self.per_day}) исчерпан.")
        self.minute.append(now)
        self.day.append(now)


# ---------------- основной класс ----------------

class TelegramOps:
    def __init__(self, client: TelegramClient, events_store=None):
        self.c = client
        self.events = events_store
        self.limiter = RateLimiter(config.SEND_LIMIT_PER_MIN, config.SEND_LIMIT_PER_DAY)
        self._dialogs_cache: list = []
        self._dialogs_ts = 0.0
        self._contacts_cache: list = []
        self._contacts_ts = 0.0
        self.me = None

    async def warmup(self):
        self.me = await self.c.get_me()
        await self._dialogs(force=True)
        await self._contacts(force=True)

    # ---- кэши для поиска по имени ----
    async def _dialogs(self, force=False):
        if force or time.time() - self._dialogs_ts > 300:
            self._dialogs_cache = await self.c.get_dialogs(limit=500)
            self._dialogs_ts = time.time()
        return self._dialogs_cache

    async def _contacts(self, force=False):
        if force or time.time() - self._contacts_ts > 300:
            res = await self.c(functions.contacts.GetContactsRequest(hash=0))
            self._contacts_cache = list(getattr(res, "users", []) or [])
            self._contacts_ts = time.time()
        return self._contacts_cache

    # ---- доступ к чатам ----
    def _check_access(self, entity):
        pid = str(utils.get_peer_id(entity))
        uname = (getattr(entity, "username", None) or "").lower()
        keys = {pid, uname} - {""}
        if config.DENY_CHATS and keys & set(config.DENY_CHATS):
            raise OpError("Доступ к этому чату запрещён настройками (DENY_CHATS).")
        if config.ALLOW_CHATS and not (keys & set(config.ALLOW_CHATS)):
            raise OpError("Чат не входит в разрешённый список (ALLOW_CHATS).")

    def _check_write(self, method: str):
        if config.READ_ONLY and method in WRITE_METHODS:
            raise OpError("Коннектор в режиме только чтения (READ_ONLY=true). Отправка и изменения отключены.")

    # ---- поиск получателя ----
    async def _candidates_by_name(self, query: str) -> tuple[list, list]:
        q = norm(query)
        q_tokens = q.split()
        exact, partial, seen = [], [], set()

        def consider(entity, extra_names=()):
            if entity is None:
                return
            pid = utils.get_peer_id(entity)
            if pid in seen:
                return
            names = [utils.get_display_name(entity), *extra_names]
            uname = getattr(entity, "username", None)
            hay_full = [norm(n) for n in names if n]
            tokens = set(" ".join(hay_full).split())
            if uname:
                tokens.add(uname.lower())
            # точное совпадение: полное имя в любом порядке слов
            if any(sorted(h.split()) == sorted(q_tokens) for h in hay_full):
                seen.add(pid)
                exact.append(entity)
                return
            if q_tokens and all(any(t.startswith(qt) for t in tokens) for qt in q_tokens):
                seen.add(pid)
                partial.append(entity)

        for u in await self._contacts():
            consider(u, [f"{u.last_name or ''} {u.first_name or ''}"])
        for d in await self._dialogs():
            consider(d.entity)
        return exact, partial

    async def resolve(self, query, allow_ambiguous=False):
        """Возвращает (entity, None) или (None, [кандидаты])."""
        if query is None or str(query).strip() == "":
            raise OpError("Не указан получатель/чат.")
        q = str(query).strip()
        if q.lower() in ("me", "self", "избранное", "saved"):
            return await self.c.get_me(), None

        # id чата
        if re.fullmatch(r"-?\d{5,20}", q):
            try:
                return await self.c.get_entity(int(q)), None
            except (ValueError, RPCError):
                await self._dialogs(force=True)
                try:
                    return await self.c.get_entity(int(q)), None
                except (ValueError, RPCError):
                    raise OpError(f"Чат с id {q} не найден среди диалогов аккаунта.")

        # ссылка t.me/...
        m = re.match(r"^(?:https?://)?t(?:elegram)?\.me/([A-Za-z0-9_]{4,})/?$", q)
        if m:
            q = "@" + m.group(1)

        # @username — только с явным @ или ссылкой, чтобы «Ivanov» не ушёл чужому публичному нику
        if q.startswith("@"):
            uname = q.lstrip("@")
            try:
                return await self.c.get_entity(uname), None
            except (ValueError, RPCError):
                raise OpError(f"Пользователь или чат @{uname} не найден.")

        # телефон
        phone = re.sub(r"[\s\-()]", "", q)
        if re.fullmatch(r"\+?\d{7,15}", phone):
            digits = phone.lstrip("+")
            if digits.startswith("8") and len(digits) == 11:
                digits = "7" + digits[1:]
            for u in await self._contacts():
                if u.phone and u.phone.lstrip("+") == digits:
                    return u, None
            try:
                return await self.c.get_entity("+" + digits), None
            except (ValueError, RPCError):
                raise OpError(f"Номер {q} не найден в контактах. Добавьте контакт через add_contact.")

        # по имени
        exact, partial = await self._candidates_by_name(q)
        if len(exact) == 1:
            return exact[0], None
        found = exact or partial
        if len(found) == 1:
            return found[0], None
        if not found:
            # обновим кэши и попробуем ещё раз
            await self._dialogs(force=True)
            await self._contacts(force=True)
            exact, partial = await self._candidates_by_name(q)
            found = exact if len(exact) == 1 else (exact or partial)
            if len(found) == 1:
                return found[0], None
            if not found:
                raise OpError(f"По запросу «{query}» никого не найдено ни в контактах, ни в диалогах.")
        cands = [entity_brief(e) for e in found[:15]]
        if allow_ambiguous:
            return None, cands
        raise OpError(
            f"По запросу «{query}» найдено несколько вариантов. Уточните и передайте id нужного.",
            candidates=cands,
        )

    async def _entity(self, query):
        entity, _ = await self.resolve(query)
        self._check_access(entity)
        return entity

    # ================= ИНСТРУМЕНТЫ =================

    async def get_me(self):
        me = await self.c.get_me()
        return {**entity_brief(me), "first_name": me.first_name, "last_name": me.last_name,
                "read_only": config.READ_ONLY, "webhook_url_set": bool(config.WEBHOOK_URL)}

    async def resolve_recipient(self, query: str):
        entity, cands = await self.resolve(query, allow_ambiguous=True)
        if entity is not None:
            self._check_access(entity)
            return {"status": "found", "match": entity_brief(entity)}
        return {"status": "ambiguous", "candidates": cands}

    async def list_dialogs(self, limit: int = 30, chat_type_filter: str = "", unread_only: bool = False,
                           query: str = ""):
        limit = max(1, min(int(limit or 30), 200))
        out = []
        dialogs = await self._dialogs(force=True)
        q = norm(query)
        for d in dialogs:
            t = chat_type(d.entity)
            if chat_type_filter and t != chat_type_filter:
                continue
            if unread_only and not d.unread_count:
                continue
            if q and q not in norm(d.name or ""):
                continue
            try:
                self._check_access(d.entity)
            except OpError:
                continue
            last = d.message
            out.append({
                **entity_brief(d.entity),
                "unread_count": d.unread_count,
                "pinned": d.pinned,
                "muted": bool(d.dialog.notify_settings and d.dialog.notify_settings.mute_until),
                "last_message": {
                    "id": last.id, "date": iso(last.date), "out": bool(last.out),
                    "text": (last.message or "")[:200],
                } if last else None,
            })
            if len(out) >= limit:
                break
        return {"count": len(out), "dialogs": out}

    async def read_messages(self, chat: str, limit: int = 20, offset_id: int = 0, min_id: int = 0,
                            since: str = "", from_user: str = ""):
        entity = await self._entity(chat)
        limit = max(1, min(int(limit or 20), 200))
        kwargs = {"limit": limit}
        if offset_id:
            kwargs["offset_id"] = int(offset_id)
        if min_id:
            kwargs["min_id"] = int(min_id)
        if from_user:
            kwargs["from_user"] = await self._entity(from_user)
        since_dt = None
        if since:
            since_dt = datetime.fromisoformat(since.replace("Z", "+00:00"))
            if since_dt.tzinfo is None:
                since_dt = since_dt.replace(tzinfo=timezone.utc)
        msgs = []
        async for m in self.c.iter_messages(entity, **kwargs):
            if since_dt and m.date < since_dt:
                break
            msgs.append(msg_to_dict(m))
        msgs.reverse()  # от старых к новым
        return {"chat": entity_brief(entity), "count": len(msgs), "messages": msgs}

    async def get_message(self, chat: str, message_id: int):
        entity = await self._entity(chat)
        m = await self.c.get_messages(entity, ids=int(message_id))
        if not m:
            raise OpError("Сообщение не найдено.")
        d = msg_to_dict(m)
        if m.reply_to_msg_id:
            r = await self.c.get_messages(entity, ids=m.reply_to_msg_id)
            if r:
                d["reply_to"] = msg_to_dict(r)
        return {"chat": entity_brief(entity), "message": d}

    async def get_unread(self, max_chats: int = 20, per_chat: int = 10, include_channels: bool = False,
                         include_muted: bool = False):
        max_chats = max(1, min(int(max_chats or 20), 100))
        per_chat = max(1, min(int(per_chat or 10), 50))
        result = []
        for d in await self._dialogs(force=True):
            if not d.unread_count:
                continue
            t = chat_type(d.entity)
            if t == "channel" and not include_channels:
                continue
            muted = bool(d.dialog.notify_settings and d.dialog.notify_settings.mute_until)
            if muted and not include_muted:
                continue
            try:
                self._check_access(d.entity)
            except OpError:
                continue
            msgs = [msg_to_dict(m) async for m in self.c.iter_messages(d.entity, limit=min(d.unread_count, per_chat))]
            msgs.reverse()
            result.append({"chat": entity_brief(d.entity), "unread_count": d.unread_count, "messages": msgs})
            if len(result) >= max_chats:
                break
        return {"chats_with_unread": len(result), "chats": result}

    async def search_messages(self, query: str, chat: str = "", limit: int = 20):
        limit = max(1, min(int(limit or 20), 100))
        entity = await self._entity(chat) if chat else None
        out = []
        async for m in self.c.iter_messages(entity, search=query, limit=limit):
            ch = await m.get_chat() if entity is None else entity
            if ch is not None:
                try:
                    self._check_access(ch)
                except OpError:
                    continue
            out.append(msg_to_dict(m, chat=ch))
        return {"count": len(out), "messages": out}

    async def mark_as_read(self, chat: str):
        entity = await self._entity(chat)
        await self.c.send_read_acknowledge(entity)
        return {"ok": True, "chat": entity_brief(entity)}

    # ---- контакты ----
    async def search_contacts(self, query: str, limit: int = 20):
        exact, partial = await self._candidates_by_name(query)
        found = (exact + partial)[: max(1, min(int(limit or 20), 50))]
        if not found:
            try:
                res = await self.c(functions.contacts.SearchRequest(q=query, limit=10))
                found = list(res.users) + list(res.chats)
            except RPCError:
                pass
        return {"count": len(found), "results": [entity_brief(e) for e in found]}

    async def list_contacts(self, limit: int = 200):
        users = await self._contacts(force=True)
        users = sorted(users, key=lambda u: norm(utils.get_display_name(u)))
        return {"count": len(users), "contacts": [entity_brief(u) for u in users[: int(limit or 200)]]}

    async def add_contact(self, phone: str, first_name: str, last_name: str = ""):
        self._check_write("add_contact")
        res = await self.c(functions.contacts.ImportContactsRequest([
            types.InputPhoneContact(client_id=random.randrange(1 << 62), phone=phone,
                                    first_name=first_name, last_name=last_name or "")
        ]))
        await self._contacts(force=True)
        if not res.users:
            raise OpError("Telegram не нашёл аккаунт с этим номером (или номер скрыт настройками приватности).")
        return {"ok": True, "contact": entity_brief(res.users[0])}

    async def get_user_info(self, user: str):
        entity = await self._entity(user)
        info = entity_brief(entity)
        if isinstance(entity, types.User):
            full = await self.c(functions.users.GetFullUserRequest(entity))
            info.update({
                "first_name": entity.first_name, "last_name": entity.last_name,
                "about": full.full_user.about, "bot": entity.bot,
                "status": type(entity.status).__name__.replace("UserStatus", "") if entity.status else None,
            })
        return info

    # ---- отправка ----
    async def send_message(self, to: str, text: str, reply_to: int = 0, parse_mode: str = "md",
                           silent: bool = False):
        self._check_write("send_message")
        if not text or not text.strip():
            raise OpError("Пустой текст сообщения.")
        entity = await self._entity(to)
        self.limiter.check()
        m = await self.c.send_message(entity, text, reply_to=int(reply_to) or None,
                                      parse_mode=None if parse_mode in ("", "none", "text") else parse_mode,
                                      silent=bool(silent), link_preview=True)
        return {"ok": True, "to": entity_brief(entity), "message": msg_to_dict(m)}

    async def send_file(self, to: str, file_url: str = "", file_base64: str = "", file_name: str = "",
                        caption: str = "", as_voice: bool = False, force_document: bool = False):
        self._check_write("send_file")
        entity = await self._entity(to)
        max_bytes = config.MAX_UPLOAD_MB * 1024 * 1024
        if file_base64:
            data = base64.b64decode(file_base64)
        elif file_url:
            async with httpx.AsyncClient(follow_redirects=True, timeout=60) as h:
                r = await h.get(file_url)
                r.raise_for_status()
                data = r.content
            if not file_name:
                file_name = file_url.split("?")[0].rstrip("/").split("/")[-1] or "file"
        else:
            raise OpError("Передайте file_url или file_base64.")
        if len(data) > max_bytes:
            raise OpError(f"Файл больше {config.MAX_UPLOAD_MB} МБ.")
        bio = io.BytesIO(data)
        bio.name = file_name or "file"
        self.limiter.check()
        m = await self.c.send_file(entity, bio, caption=caption or None, voice_note=bool(as_voice),
                                   force_document=bool(force_document))
        return {"ok": True, "to": entity_brief(entity), "message": msg_to_dict(m)}

    async def edit_message(self, chat: str, message_id: int, text: str):
        self._check_write("edit_message")
        entity = await self._entity(chat)
        m = await self.c.edit_message(entity, int(message_id), text)
        return {"ok": True, "message": msg_to_dict(m)}

    async def delete_messages(self, chat: str, message_ids: list[int], for_everyone: bool = True):
        self._check_write("delete_messages")
        entity = await self._entity(chat)
        ids = [int(i) for i in message_ids]
        res = await self.c.delete_messages(entity, ids, revoke=bool(for_everyone))
        return {"ok": True, "deleted": sum(getattr(r, "pts_count", 0) for r in res) or len(ids)}

    async def forward_messages(self, from_chat: str, message_ids: list[int], to: str):
        self._check_write("forward_messages")
        src = await self._entity(from_chat)
        dst = await self._entity(to)
        self.limiter.check()
        res = await self.c.forward_messages(dst, [int(i) for i in message_ids], src)
        res = res if isinstance(res, list) else [res]
        return {"ok": True, "to": entity_brief(dst), "messages": [msg_to_dict(m) for m in res if m]}

    async def pin_message(self, chat: str, message_id: int, unpin: bool = False):
        self._check_write("pin_message")
        entity = await self._entity(chat)
        if unpin:
            await self.c.unpin_message(entity, int(message_id))
        else:
            await self.c.pin_message(entity, int(message_id), notify=False)
        return {"ok": True}

    async def send_reaction(self, chat: str, message_id: int, emoji: str = "👍"):
        self._check_write("send_reaction")
        entity = await self._entity(chat)
        await self.c(functions.messages.SendReactionRequest(
            peer=entity, msg_id=int(message_id),
            reaction=[types.ReactionEmoji(emoticon=emoji)] if emoji else [],
        ))
        return {"ok": True}

    # ---- группы и каналы ----
    async def get_chat_info(self, chat: str):
        entity = await self._entity(chat)
        info = entity_brief(entity)
        try:
            if isinstance(entity, types.Channel):
                full = await self.c(functions.channels.GetFullChannelRequest(entity))
                info.update({"about": full.full_chat.about,
                             "participants_count": full.full_chat.participants_count})
            elif isinstance(entity, types.Chat):
                full = await self.c(functions.messages.GetFullChatRequest(entity.id))
                info.update({"about": full.full_chat.about,
                             "participants_count": getattr(entity, "participants_count", None)})
            elif isinstance(entity, types.User):
                return await self.get_user_info(chat)
        except RPCError as e:
            info["note"] = f"Расширенная информация недоступна: {e}"
        return info

    async def list_participants(self, chat: str, limit: int = 100, search: str = ""):
        entity = await self._entity(chat)
        if isinstance(entity, types.User):
            raise OpError("Это личный чат, а не группа.")
        users = await self.c.get_participants(entity, limit=max(1, min(int(limit or 100), 1000)),
                                              search=search or "")
        return {"count": len(users), "total": getattr(users, "total", None),
                "participants": [entity_brief(u) for u in users]}

    async def join_chat(self, link: str):
        self._check_write("join_chat")
        m = re.search(r"(?:joinchat/|\+)([A-Za-z0-9_\-]+)", link)
        if m:
            res = await self.c(functions.messages.ImportChatInviteRequest(m.group(1)))
            chat = res.chats[0] if res.chats else None
        else:
            entity = await self._entity(link)
            res = await self.c(functions.channels.JoinChannelRequest(entity))
            chat = res.chats[0] if res.chats else entity
        await self._dialogs(force=True)
        return {"ok": True, "chat": entity_brief(chat) if chat else None}

    async def leave_chat(self, chat: str):
        self._check_write("leave_chat")
        entity = await self._entity(chat)
        if isinstance(entity, types.User):
            raise OpError("Покинуть можно только группу или канал. Личные чаты этот инструмент не удаляет.")
        await self.c.delete_dialog(entity)
        await self._dialogs(force=True)
        return {"ok": True}

    # ---- медиа ----
    async def download_media(self, chat: str, message_id: int):
        entity = await self._entity(chat)
        m = await self.c.get_messages(entity, ids=int(message_id))
        if not m or not m.media:
            raise OpError("В сообщении нет файла.")
        size = m.file.size if m.file else 0
        if size and size > config.MAX_DOWNLOAD_MB * 1024 * 1024:
            raise OpError(f"Файл {size // 1024 // 1024} МБ больше лимита {config.MAX_DOWNLOAD_MB} МБ.")
        data = await self.c.download_media(m, file=bytes)
        name = (m.file.name if m.file else None) or f"file{m.file.ext if m.file and m.file.ext else ''}"
        return {"file_name": name, "mime_type": m.file.mime_type if m.file else None,
                "size": len(data), "base64": base64.b64encode(data).decode()}

    # ---- события и вебхук ----
    async def get_events(self, after_id: int = 0, limit: int = 50):
        if not self.events:
            raise OpError("Хранилище событий недоступно.")
        return self.events.list_events(int(after_id or 0), max(1, min(int(limit or 50), 200)))

    async def webhook_status(self):
        st = self.events.stats() if self.events else {}
        return {"webhook_url": config.WEBHOOK_URL or None, "chat_types": sorted(config.WEBHOOK_CHAT_TYPES),
                "include_outgoing": config.WEBHOOK_INCLUDE_OUTGOING, **st}

    async def test_webhook(self):
        if not self.events:
            raise OpError("Хранилище событий недоступно.")
        if not config.WEBHOOK_URL:
            raise OpError("WEBHOOK_URL не задан в .env.")
        payload = {"event": "test", "text": "Проверка вебхука Telegram MCP", "date": iso(datetime.now(timezone.utc))}
        eid = self.events.add_event(0, payload)
        return {"queued_event_id": eid, "note": "Событие поставлено в очередь, доставка в течение нескольких секунд. "
                                                "Результат — в webhook_status."}


async def call(ops: TelegramOps, method: str, params: dict):
    fn = getattr(ops, method, None)
    if method.startswith("_") or fn is None or not callable(fn) or method in ("warmup", "resolve"):
        raise OpError(f"Неизвестный метод: {method}")
    try:
        return await fn(**(params or {}))
    except FloodWaitError as e:
        raise OpError(f"Telegram просит подождать {e.seconds} с (FloodWait). Повторите позже.", retry_after=e.seconds)
