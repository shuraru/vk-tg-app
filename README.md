# VK ↔ Telegram мост с мини-приложением

## Файлы
- `main.py` — бот (aiogram 3) + веб-сервер (aiohttp) в одном процессе
- `static/` — мини-приложение (index.html, app.js, style.css)
- `.env` — настройки: BOT_TOKEN, WEB_URL, PORT
- `users.json` — создаётся автоматически, хранит привязанные токены ВК

## Запуск
1. Открой `.env` и впиши:
   - `BOT_TOKEN` — токен от @BotFather;
   - `WEB_URL` — адрес мини-приложения (домен хостинга, без слэша в конце).
2. `pip install -r requirements.txt`
3. `python main.py`
4. В BotFather: /setmenubutton → адрес из WEB_URL.

Внимание: один токен бота = один запущенный экземпляр. Не запускай бот
одновременно на ноутбуке и на сервере — будет Conflict (getUpdates).
