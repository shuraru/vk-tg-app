# -*- coding: utf-8 -*-
"""
VK -> Telegram мост с мини-приложением.
Одно приложение = бот (aiogram 3) + веб-сервер (aiohttp) на одном порту.
Конфиг берётся из .env и/или переменных окружения (окружение приоритетнее).
"""

import asyncio
import json
import logging
import os
import random
import time
from typing import Optional

import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher
from aiogram.filters import CommandStart
from aiogram.types import (
    Message,
    WebAppInfo,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)
from aiogram.enums import ParseMode

# ---------- Конфиг ----------

def load_dotenv(path: str = ".env") -> None:
    """Простейший чтетель .env: KEY=VALUE построчно, # — комментарии."""
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key, value = key.strip(), value.strip().strip("'\"")
            os.environ.setdefault(key, value)

load_dotenv()

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
WEB_URL = os.environ.get("WEB_URL", "").strip().rstrip("/")
PORT = int(os.environ.get("PORT", 8080))
DB_PATH = os.environ.get("DB_PATH", "users.json")

VK_APP_ID = 2685278  # Kate Mobile: публичное приложение, своё создавать не нужно
VK_API = "https://api.vk.com/method/"
VK_VER = "5.131"

VK_OAUTH_URL = (
    "https://oauth.vk.com/authorize"
    f"?client_id={VK_APP_ID}"
    "&display=page"
    "&redirect_uri=https://oauth.vk.com/blank.html"
    "&scope=messages,photos,video,docs,offline"
    "&response_type=token&v=" + VK_VER
)

logging.basicConfig(level=logging.INFO,
                    format="%(levelname)s:%(name)s:%(message)s")
log = logging.getLogger("vk-tg-app")

HTTP: Optional[aiohttp.ClientSession] = None
BOT: Optional[Bot] = None

DB: dict = {}          # {tg_id: {"token": ..., "vk_id": ...}}
LP_TASKS: dict = {}    # {tg_id: asyncio.Task}


def load_db() -> None:
    global DB
    if os.path.exists(DB_PATH):
        try:
            with open(DB_PATH, "r", encoding="utf-8") as f:
                DB = json.load(f)
        except Exception:
            DB = {}
            log.warning("Не удалось прочитать %s, начинаю с пустой базы", DB_PATH)


def save_db() -> None:
    with open(DB_PATH, "w", encoding="utf-8") as f:
        json.dump(DB, f, ensure_ascii=False, indent=1)


async def vk_call(token: str, method: str, params: dict) -> dict:
    """Вызов VK API от имени пользователя."""
    params = dict(params)
    params.update({"access_token": token, "v": VK_VER})
    assert HTTP is not None
    async with HTTP.post(VK_API + method, data=params) as r:
        data = await r.json(content_type=None)
    if data.get("error"):
        raise RuntimeError(
            f"[{data['error'].get('error_code')}] "
            f"{data['error'].get('error_msg', 'VK error')}"
        )
    return data.get("response", {})


def err_text(e: Exception) -> str:
    s = str(e)
    if "[6]" in s:
        return "Такого пользователя больше нет"
    if "[9]" in s or "[29]" in s:
        return "Рейтинг превышен, попробуйте позже"
    if "[15]" in s:
        return "Нет доступа к этому диалогу"
    if "[901]" in s:
        return "Пользователь запретил сообщения от сообщества"
    if "User authorization failed" in s:
        return "Токен недействителен — привяжите заново"
    return s[:200] or "Неизвестная ошибка"


def tg_user_id(request: web.Request) -> Optional[int]:
    """ID пользователя Telegram из X-Init-Data (без строгой проверки подписи)."""
    raw = request.headers.get("X-Init-Data", "")
    for pair in raw.split("&"):
        if pair.startswith("user="):
            try:
                u = json.loads(pair[5:].replace("%22", '"'))
                return int(u.get("id", 0)) or None
            except Exception:
                return None
    return None


async def peer_name(token: str, peer_id: int) -> str:
    try:
        if peer_id > 2_000_000_000:  # беседа (чат)
            cid = peer_id - 2_000_000_000
            r = await vk_call(token, "messages.getChat", {"chat_id": cid})
            return "👥 " + r.get("title", f"Беседа {cid}")
        r = await vk_call(token, "users.get", {"user_ids": peer_id})
        u = (r or [{}])[0]
        name = f"{u.get('first_name', '')} {u.get('last_name', '')}".strip()
        return name or "Неизвестный"
    except Exception:
        return "Неизвестный"


def extract_attachment(a: dict) -> Optional[dict]:
    t = a.get("type")
    if t == "photo":
        sizes = a.get("photo", {}).get("sizes", [])
        best = max(sizes, key=lambda s: s.get("width", 0) * s.get("height", 0)) if sizes else None
        if best:
            return {"type": "photo", "url": best["url"]}
    elif t == "doc":
        d = a.get("doc", {})
        url = d.get("url", "")
        if d.get("ext") in ("ogg", "opus"):
            return {"type": "voice", "url": url, "name": d.get("title", "Голосовое")}
        if url:
            return {"type": "doc", "url": url, "name": d.get("title", "Файл")}
    elif t == "audio":
        au = a.get("audio", {})
        if au.get("url"):
            return {"type": "doc", "url": au["url"],
                    "name": f"{au.get('artist', '')} — {au.get('title', 'Аудио')}"}
    return None


# ---------- VK longpoll -> Telegram ----------

def start_lp(tg_id: str) -> None:
    old = LP_TASKS.get(tg_id)
    if old and not old.done():
        return
    LP_TASKS[tg_id] = asyncio.create_task(vk_longpoll(tg_id))


async def vk_longpoll(tg_id: str) -> None:
    user = DB.get(tg_id)
    if not user:
        return
    token = user["token"]
    try:
        lp = await vk_call(token, "messages.getLongPollServer",
                           {"lp_version": 3, "need_pts": 0})
    except Exception as e:
        log.warning("LP start failed for %s: %s", tg_id, e)
        return
    ts = lp["ts"]
    log.info("VK longpoll запущен для tg=%s", tg_id)
    while True:
        try:
            assert HTTP is not None
            url = (f"https://{lp['server']}?act=a_check&key={lp['key']}"
                   f"&ts={ts}&wait=25&mode=2&version=3")
            async with HTTP.get(url, timeout=aiohttp.ClientTimeout(total=40)) as r:
                data = await r.json()
            ts = data["ts"]
            for upd in data.get("updates", []):
                # код 4 = новое сообщение: [4, msg_id, flags, peer_id, ts, text, attachments]
                if not (isinstance(upd, list) and upd and upd[0] == 4):
                    continue
                flags = upd[2]
                if flags & 2:  # исходящее — не уведомляем
                    continue
                peer_id, text, atts = upd[3], upd[5], (upd[6] if len(upd) > 6 else {})
                has_att = bool(atts) and any(
                    atts.get(k) for k in ("attach1", "attachments", "fwd")
                )
                label = " (вложение)" if has_att else ""
                name = await peer_name(token, peer_id)
                try:
                    assert BOT is not None
                    await BOT.send_message(
                        int(tg_id),
                        f"📩 <b>{name}</b>{label}\n{text or '(без текста)'}",
                        parse_mode=ParseMode.HTML,
                    )
                except Exception as e:
                    log.warning("send_message failed: %s", e)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("LP error for %s: %s — reconnect in 3s", tg_id, e)
            await asyncio.sleep(3)


# ---------- API ----------

async def error_mw(request, handler):
    try:
        return await handler(request)
    except Exception as e:
        log.exception("API error on %s", request.path)
        return web.json_response({"error": err_text(e)}, status=500)


async def api_me(request):
    tg_id = tg_user_id(request)
    user = DB.get(str(tg_id)) if tg_id else None
    return web.json_response({
        "linked": bool(user and user.get("token")),
        "oauth_url": VK_OAUTH_URL,
    })


async def api_auth(request):
    tg_id = tg_user_id(request)
    if not tg_id:
        return web.json_response({"error": "Открой приложение из Telegram"}, status=401)
    body = await request.json()
    token = (body.get("token") or "").strip()
    if not token:
        return web.json_response({"error": "Вставь токен"}, status=400)
    token = token.split("&expires_in")[0].replace("access_token=", "").strip()
    try:
        me = (await vk_call(token, "users.get"))[0]
    except Exception as e:
        return web.json_response(
            {"error": "Токен не рабочий: " + err_text(e)}, status=400)
    DB[str(tg_id)] = {"token": token, "vk_id": me["id"]}
    save_db()
    start_lp(str(tg_id))
    name = f"{me.get('first_name', '')} {me.get('last_name', '')}".strip()
    return web.json_response({"ok": True, "name": name})


async def api_unlink(request):
    tg_id = str(tg_user_id(request) or "")
    task = LP_TASKS.pop(tg_id, None)
    if task:
        task.cancel()
    if tg_id in DB:
        DB.pop(tg_id)
        save_db()
    return web.json_response({"ok": True})


async def api_dialogs(request):
    tg_id = tg_user_id(request)
    user = DB.get(str(tg_id or ""))
    if not user:
        return web.json_response({"error": "unauthorized"}, status=401)
    token = user["token"]
    resp = await vk_call(token, "messages.getConversations", {
        "count": 10, "extended": 0, "filter": "all",
    })
    dialogs = []
    for item in resp.get("items", []):
        conv = item.get("conversation", {})
        peer_id = conv.get("peer", {}).get("id")
        if not peer_id:
            continue
        cm = conv.get("last_message", {})
        dialogs.append({
            "peer": peer_id,
            "name": await peer_name(token, peer_id),
            "last": cm.get("text", "")[:80],
        })
    return web.json_response({"dialogs": dialogs})


async def api_history(request):
    tg_id = tg_user_id(request)
    user = DB.get(str(tg_id or ""))
    if not user:
        return web.json_response({"error": "unauthorized"}, status=401)
    token = user["token"]
    try:
        peer = int(request.query.get("peer", "0"))
    except ValueError:
        return web.json_response({"error": "bad peer"}, status=400)
    hist = await vk_call(token, "messages.getHistory",
                         {"peer_id": peer, "count": 50, "rev": 1})
    out = []
    for m in hist.get("items", []):
        atts = []
        for a in m.get("attachments", []) or []:
            e = extract_attachment(a)
            if e:
                atts.append(e)
        out.append({
            "id": m.get("id"),
            "out": bool(m.get("out")),
            "name": "" if m.get("out") else await peer_name(token, m.get("from_id", peer)),
            "text": m.get("text", ""),
            "attachments": atts,
        })
    return web.json_response({"messages": out})


async def api_send(request):
    tg_id = tg_user_id(request)
    user = DB.get(str(tg_id or ""))
    if not user:
        return web.json_response({"error": "unauthorized"}, status=401)
    body = await request.json()
    peer = int(body.get("peer", 0))
    text = (body.get("text") or "").strip()
    if not peer or not text:
        return web.json_response({"error": "Пустое сообщение"}, status=400)
    try:
        await vk_call(user["token"], "messages.send", {
            "peer_id": peer,
            "message": text,
            "random_id": random.randint(0, 2**31),
        })
    except Exception as e:
        return web.json_response({"error": err_text(e)}, status=400)
    return web.json_response({"ok": True})


async def api_send_photo(request):
    tg_id = tg_user_id(request)
    user = DB.get(str(tg_id or ""))
    if not user:
        return web.json_response({"error": "unauthorized"}, status=401)
    token = user["token"]
    post = await request.post()
    peer = int(post.get("peer", "0"))
    f = post.get("photo")
    if not peer or not f:
        return web.json_response({"error": "Нет файла"}, status=400)
    try:
        up = await vk_call(token, "photos.getMessagesUploadServer", {"peer_id": peer})
        data = aiohttp.FormData()
        data.add_field("photo", f.file, filename=f.filename or "photo.jpg",
                       content_type=f.content_type or "image/jpeg")
        assert HTTP is not None
        async with HTTP.post(up["upload_url"], data=data) as r:
            saved_in = await r.json(content_type=None)
        saved = (await vk_call(token, "photos.saveMessagesPhoto", {
            "server": saved_in["server"], "photo": saved_in["photo"],
            "hash": saved_in["hash"],
        }))[0]
        await vk_call(token, "messages.send", {
            "peer_id": peer,
            "attachment": f"photo{saved['owner_id']}_{saved['id']}",
            "random_id": random.randint(0, 2**31),
        })
    except Exception as e:
        return web.json_response({"error": err_text(e)}, status=400)
    return web.json_response({"ok": True})


# ---------- Бот ----------

async def cmd_start(message: Message) -> None:
    if WEB_URL:
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="📲 Открыть приложение",
                                 web_app=WebAppInfo(url=WEB_URL)),
        ]])
        await message.answer(
            "Мост ВК ↔ Telegram.\nНажми кнопку, привяжи ВК и общайся отсюда.",
            reply_markup=kb,
        )
    else:
        await message.answer("WEB_URL не задан — установи его в настройках.")


# ---------- Веб-приложение ----------

def build_web_app() -> web.Application:
    app = web.Application(middlewares=[error_mw])
    app.router.add_get("/api/me", api_me)
    app.router.add_post("/api/auth", api_auth)
    app.router.add_post("/api/unlink", api_unlink)
    app.router.add_get("/api/dialogs", api_dialogs)
    app.router.add_get("/api/history", api_history)
    app.router.add_post("/api/send", api_send)
    app.router.add_post("/api/send_photo", api_send_photo)

    async def index(request):
        return web.FileResponse(os.path.join("static", "index.html"))

    app.router.add_get("/", index)
    app.router.add_static("/static/", "static")
    return app


# ---------- main ----------

async def main() -> None:
    global HTTP, BOT
    load_db()
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN не задан — заполни файл .env")
    if not WEB_URL:
        log.warning("WEB_URL не задан — кнопка «Открыть приложение» работать не будет")

    BOT = Bot(token=BOT_TOKEN)
    dp = Dispatcher()
    dp.message.register(cmd_start, CommandStart())

    HTTP = aiohttp.ClientSession()
    app = build_web_app()
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    log.info("Веб-сервер: http://0.0.0.0:%d", PORT)

    for tg_id in list(DB):
        start_lp(tg_id)

    try:
        await dp.start_polling(BOT)
    finally:
        await HTTP.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass
