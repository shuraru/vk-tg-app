# -*- coding: utf-8 -*-
"""ВК ↔ Telegram: уведомления + мини-приложение (aiogram 3 + aiohttp)."""
import asyncio, json, logging, os, random
from urllib.parse import parse_qsl

import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher
from aiogram.filters import CommandStart
from aiogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo
from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s:%(name)s: %(message)s")
log = logging.getLogger("bridge")

# --- Конфигурация (можно менять через .env или переменные окружения) ---
BOT_TOKEN = (os.environ.get("BOT_TOKEN") or "").strip()
WEB_URL = (os.environ.get("WEB_URL") or "").strip().rstrip("/")
PORT = int(os.environ.get("PORT") or 8080)


VK_APP_ID = 2274003  # Kate Mobile: публичное приложение, своё создавать не нужно
VK_API = "https://api.vk.com/method/"
VK_V = "5.131"
VK_OAUTH_URL = (
    "https://oauth.vk.com/authorize"
    f"?client_id={VK_APP_ID}"
    "&display=page"
    "&redirect_uri=https://oauth.vk.com/blank.html"
    "&scope=messages,photos,video,docs,offline"
    "&response_type=token&v=5.131"
)

DB_FILE = "users.json"
DB = {}

HTTP = None   # aiohttp-сессия, создаётся в main()
BOT = None    # aiogram Bot, создаётся в main()
LP_TASKS = {}         # tg_id -> asyncio.Task (VK longpoll)
NAME_CACHE = {}       # vk peer_id -> имя


# --- База пользователей ---
def load_db():
    global DB
    try:
        with open(DB_FILE, "r", encoding="utf-8") as f:
            DB = json.load(f)
    except Exception:
        DB = {}

def save_db():
    try:
        with open(DB_FILE, "w", encoding="utf-8") as f:
            json.dump(DB, f, ensure_ascii=False, indent=1)
    except Exception as e:
        log.warning("save_db failed: %s", e)


# --- VK API ---
async def vk_call(token: str, method: str, params: dict | None = None):
    params = dict(params or {})
    params.update({"access_token": token, "v": VK_V})
    assert HTTP is not None
    async with HTTP.get(VK_API + method, params=params) as r:
        data = await r.json()
    if "error" in data:
        err = data["error"]
        raise RuntimeError("%s: %s" % (err.get("error_code"), err.get("error_msg")))
    return data.get("response")

def error_text(e: Exception) -> str:
    return str(e) or "неизвестная ошибка"


# --- Идентификация пользователя Telegram по initData ---
def tg_user_id(request):
    raw = request.headers.get("X-Init-Data", "")
    if not raw:
        return None
    try:
        for k, v in parse_qsl(raw, keep_blank_values=True):
            if k == "user":
                return int(json.loads(v).get("id"))
    except Exception:
        return None
    return None


# --- Имена собеседников ---
async def peer_name(token: str, peer_id: int) -> str:
    if peer_id in NAME_CACHE:
        return NAME_CACHE[peer_id]
    name = ("id%s" % peer_id) if peer_id > 0 else "Сообщество"
    try:
        if peer_id > 0:
            r = await vk_call(token, "users.get", {"user_ids": peer_id})
            if r:
                name = ("%s %s" % (r[0].get("first_name", ""), r[0].get("last_name", ""))).strip() or name
        else:
            r = await vk_call(token, "groups.getById", {"group_id": -peer_id})
            groups = r.get("groups") if isinstance(r, dict) else r
            if groups:
                name = groups[0].get("name", name)
    except Exception:
        pass
    NAME_CACHE[peer_id] = name
    return name


# --- Вложения ---
def extract_attachment(a):
    if not isinstance(a, dict):
        return None
    ph = a.get("photo")
    if ph:
        sizes = ph.get("sizes") or []
        if sizes:
            best = max(sizes, key=lambda s: (s.get("width") or 0) * (s.get("height") or 0))
            return {"type": "photo", "url": best.get("url")}
    vo = a.get("audio_message")
    if vo:
        return {"type": "voice", "url": vo.get("link_ogg") or vo.get("link")}
    d = a.get("doc")
    if d:
        return {"type": "doc", "url": d.get("url"), "name": d.get("title", "файл")}
    st = a.get("sticker")
    if st:
        sizes = (st.get("photo") or {}).get("sizes") or []
        if sizes:
            return {"type": "photo", "url": sizes[-1].get("url")}
    return None


# --- API: /api/me ---
async def api_me(request):
    tg_id = tg_user_id(request)
    user = DB.get(str(tg_id)) if tg_id else None
    return web.json_response({
        "linked": bool(user and user.get("token")),
        "oauth_url": VK_OAUTH_URL,
    })


# --- API: /api/auth ---
async def api_auth(request):
    tg_id = tg_user_id(request)
    if not tg_id:
        return web.json_response({"error": "Открой приложение из Telegram"}, status=401)
    body = await request.json()
    token = (body.get("token") or "").strip()
    if not token:
        return web.json_response({"error": "Вставь токен"}, status=400)
    # токен может прийти вместе с частью URL: access_token=...&expires_in=...
    token = token.split("&expires_in")[0].replace("access_token=", "").strip()
    try:
        me = (await vk_call(token, "users.get"))[0]
    except Exception as e:
        return web.json_response({"error": "Токен не рабочий: " + error_text(e)}, status=400)
    DB[str(tg_id)] = {"token": token, "vk_id": me["id"]}
    save_db()
    start_lp(str(tg_id))
    return web.json_response({"ok": True, "name": ("%s %s" % (me.get("first_name", ""), me.get("last_name", ""))).strip()})


# --- API: /api/unlink ---
async def api_unlink(request):
    tg_id = str(tg_user_id(request) or "")
    task = LP_TASKS.pop(tg_id, None)
    if task:
        task.cancel()
    if tg_id in DB:
        DB.pop(tg_id)
        save_db()
    return web.json_response({"ok": True})


# --- API: /api/dialogs ---
async def api_dialogs(request):
    tg_id = tg_user_id(request)
    user = DB.get(str(tg_id or "")) if tg_id else None
    if not user:
        return web.json_response({"error": "unauthorized"}, status=401)
    token = user["token"]
    resp = await vk_call(token, "messages.getConversations", {
        "count": 10, "extended": 0, "filter": "all",
    })
    dialogs = []
    for item in resp.get("items", []):
        conv = item.get("conversation") or {}
        peer_id = (conv.get("peer") or {}).get("id")
        if not peer_id:
            continue
        last = conv.get("last_message") or {}
        dialogs.append({
            "peer": peer_id,
            "name": await peer_name(token, peer_id),
            "last": (last.get("text") or "")[:80],
        })
    return web.json_response({"dialogs": dialogs})


# --- API: /api/history ---
async def api_history(request):
    tg_id = tg_user_id(request)
    user = DB.get(str(tg_id or "")) if tg_id else None
    if not user:
        return web.json_response({"error": "unauthorized"}, status=401)
    token = user["token"]
    try:
        peer = int(request.query.get("peer", "0"))
    except ValueError:
        return web.json_response({"error": "bad peer"}, status=400)
    hist = await vk_call(token, "messages.getHistory", {"peer_id": peer, "count": 50, "rev": 1})
    out = []
    for m in hist.get("items", []):
        atts = []
        for a in (m.get("attachments") or []):
            e = extract_attachment(a)
            if e:
                atts.append(e)
        fwd = m.get("fwd_messages") or []
        out.append({
            "id": m.get("id"),
            "out": bool(m.get("out")),
            "name": "" if m.get("out") else await peer_name(token, m.get("from_id", peer)),
            "text": m.get("text", ""),
            "attachments": atts,
            "fwd": len(fwd),
        })
    return web.json_response({"messages": out})


# --- API: /api/send ---
async def api_send(request):
    tg_id = tg_user_id(request)
    user = DB.get(str(tg_id or "")) if tg_id else None
    if not user:
        return web.json_response({"error": "unauthorized"}, status=401)
    body = await request.json()
    peer = int(body.get("peer", 0))
    text = (body.get("text") or "").strip()
    if not peer or (not text and not body.get("fwd_ids")):
        return web.json_response({"error": "Пустое сообщение"}, status=400)
    try:
        params = {"peer_id": peer, "message": text, "random_id": random.randint(0, 2**31)}
        fwd_ids = body.get("fwd_ids") or []
        if fwd_ids:
            params["forward_messages"] = ",".join(str(i) for i in fwd_ids)
        await vk_call(user["token"], "messages.send", params)
    except Exception as e:
        return web.json_response({"error": error_text(e)}, status=400)
    return web.json_response({"ok": True})


# --- API: /api/send_photo ---
async def api_send_photo(request):
    tg_id = tg_user_id(request)
    user = DB.get(str(tg_id or "")) if tg_id else None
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
        assert HTTP is not None
        data = aiohttp.FormData()
        data.add_field("photo", f.file, filename=f.filename or "photo.jpg",
                       content_type=f.content_type or "image/jpeg")
        async with HTTP.post(up["upload_url"], data=data) as r:
            saved_in = await r.json()
        saved = (await vk_call(token, "photos.saveMessagesPhoto", {
            "server": saved_in["server"], "photo": saved_in["photo"], "hash": saved_in["hash"],
        }))[0]
        await vk_call(token, "messages.send", {
            "peer_id": peer,
            "attachment": "photo%s_%s" % (saved["owner_id"], saved["id"]),
            "random_id": random.randint(0, 2**31),
        })
    except Exception as e:
        return web.json_response({"error": error_text(e)}, status=400)
    return web.json_response({"ok": True})


# --- VK longpoll -> уведомление в Telegram ---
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
        lp = await vk_call(token, "messages.getLongPollServer", {"lp_version": 3, "need_pts": 0})
    except Exception as e:
        log.warning("LP start failed for %s: %s", tg_id, e)
        return
    ts = lp["ts"]
    log.info("VK longpoll запущен для tg=%s", tg_id)
    assert BOT is not None
    assert HTTP is not None
    while True:
        try:
            url = ("https://%s?act=a_check&key=%s&ts=%s&wait=25&mode=2&version=3"
                   % (lp["server"], lp["key"], ts))
            async with HTTP.get(url, timeout=aiohttp.ClientTimeout(total=40)) as r:
                data = await r.json()
            ts = data["ts"]
            for upd in data.get("updates", []):
                # 4 = новое сообщение: [4, msg_id, flags, peer_id, ts, text, attachments, ...]
                if not (isinstance(upd, list) and upd and upd[0] == 4):
                    continue
                flags = upd[2]
                if flags & 2:  # исходящее — не уведомляем
                    continue
                peer_id, text, att = upd[3], upd[5], (upd[6] if len(upd) > 6 else {})
                has_att = bool(att) and any(att.get(k) for k in ("attachments", "att1", "fwd"))
                label = " (вложение)" if has_att else ""
                name = await peer_name(token, peer_id)
                try:
                    await BOT.send_message(
                        int(tg_id),
                        "💬 <b>%s</b>%s\n%s" % (name, label, text or "(без текста)"),
                        parse_mode="HTML",
                    )
                except Exception as e:
                    log.warning("send_message failed: %s", e)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("LP error for %s: %s — reconnect in 3s", tg_id, e)
            await asyncio.sleep(3)


# --- Bot: /start ---
async def cmd_start(message: Message) -> None:
    if WEB_URL:
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="💬 Открыть приложение", web_app=WebAppInfo(url=WEB_URL)),
        ]])
        await message.answer(
            "Мост ВК ↔ Telegram.\nНажми кнопку, привяжи токен ВК и общайся прямо из приложения.",
            reply_markup=kb,
        )
    else:
        await message.answer("WEB_URL не задан — установи переменную окружения.")


# --- Web app ---
@web.middleware
async def error_mw(request, handler):
    try:
        return await handler(request)
    except web.HTTPException:
        raise
    except Exception as e:
        log.exception("API error on %s", request.path)
        return web.json_response({"error": error_text(e)}, status=500)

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


# --- main ---
async def main() -> None:
    global HTTP, BOT
    load_db()

    log.info("BOT_TOKEN длина=%s, начало=%r",
             len(BOT_TOKEN), BOT_TOKEN[:6] if BOT_TOKEN else "")
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN пустой — проверь .env или переменные окружения")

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
