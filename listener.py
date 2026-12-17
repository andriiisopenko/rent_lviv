"""Handle rental bot commands and keyboard buttons."""

import logging
import os
import sqlite3
import time
from contextlib import closing
from datetime import datetime

import requests

import bot


SCAN_BUTTON = "🔎 Сканувати зараз"
TODAY_BUTTON = "📋 Сьогодні"
STATUS_BUTTON = "📡 Стан джерел"
FILTER_BUTTON = "⚙️ Фільтри"
FAVORITES_BUTTON = "⭐ Обране"
KEYBOARD = {"keyboard": [[SCAN_BUTTON, TODAY_BUTTON], [FILTER_BUTTON, FAVORITES_BUTTON], [STATUS_BUTTON]],
            "resize_keyboard": True, "is_persistent": True}


def filters_markup(max_usd, rooms, districts):
    rows = [[{"text": f"💵 До {max_usd} USD", "callback_data": "filter:price"}],
            [{"text": ("✅ " if room in rooms else "▫️ ") + f"{room} кімн.",
              "callback_data": f"filter:room:{room}"} for room in (1, 2)]]
    for start in range(0, len(bot.DISTRICTS), 2):
        rows.append([{"text": ("✅ " if name in districts else "▫️ ") + name,
                      "callback_data": f"filter:district:{index}"}
                     for index, name in list(enumerate(bot.DISTRICTS))[start:start + 2]])
    rows.append([{"text": "Мій пошук", "callback_data": "filter:preset"},
                 {"text": "Скинути фільтри", "callback_data": "filter:reset"}])
    return {"inline_keyboard": rows}


def filters_text(max_usd, rooms, districts):
    selected = ", ".join(name for name in bot.DISTRICTS if name in districts) if districts else "усі райони"
    return (f"Фільтри: до {max_usd} USD, кімнати {', '.join(map(str, sorted(rooms)))}, {selected}. "
            "Зміни зберігаються одразу. «Мій пошук» повертає 1–2 кімнати, до $800 і три твої райони. "
            "Якщо вибрано райони, оголошення без району не проходять фільтр.")


def send_filters(session, token, chat_id):
    with closing(sqlite3.connect(bot.DB)) as db, db:
        bot.init_db(db)
        max_usd, rooms, districts = bot.read_settings(db)
    bot.send_text(session, token, chat_id, filters_text(max_usd, rooms, districts),
                  filters_markup(max_usd, rooms, districts))


def send_favorites(session, token, chat_id):
    with closing(sqlite3.connect(bot.DB)) as db, db:
        bot.init_db(db)
        items = db.execute("""SELECT d.title, d.url, d.source, d.rooms, d.amount, d.currency, d.district, d.button_id
            FROM favorites f JOIN sent_details d ON d.key = f.key ORDER BY f.rowid DESC""").fetchall()
    bot.send_text(session, token, chat_id, f"В обраному: {len(items)}.", KEYBOARD)
    for title, url, source, rooms, amount, currency, district, button_id in items:
        bot.send_text(session, token, chat_id,
                      f"{source} · {rooms} кімн. · {amount:g} {currency} · {district or 'район не вказано'}\n"
                      f"{title[:150]}\n{url}",
                      bot.favorite_markup(button_id, True))


def answer_callback(session, token, callback_id, message=""):
    bot.telegram_post(session, token, "answerCallbackQuery",
                      {"callback_query_id": callback_id, "text": message})


def handle_callback(session, token, chat_id, query):
    message = query.get("message", {})
    if (str(message.get("chat", {}).get("id")) != chat_id or
            str(query.get("from", {}).get("id")) != chat_id):
        answer_callback(session, token, query["id"], "Недоступно")
        return
    action = query.get("data", "")
    if action.startswith(("fav:add:", "fav:remove:")):
        _, operation, button_id = action.split(":", 2)
        with closing(sqlite3.connect(bot.DB)) as db, db:
            bot.init_db(db)
            row = db.execute("SELECT key FROM sent_details WHERE button_id = ?", (button_id,)).fetchone()
            if not row:
                answer_callback(session, token, query["id"], "Оголошення не знайдено")
                return
            if operation == "remove":
                db.execute("DELETE FROM favorites WHERE key = ?", row)
            else:
                db.execute("INSERT OR IGNORE INTO favorites VALUES (?)", row)
            db.commit()
        answer_callback(session, token, query["id"], "Прибрано" if operation == "remove" else "Збережено")
        try:
            bot.telegram_post(session, token, "editMessageReplyMarkup",
                              {"chat_id": chat_id, "message_id": message["message_id"],
                               "reply_markup": bot.favorite_markup(button_id, operation == "add")})
        except bot.DeliveryError as exc:
            if exc.status_code != 400:
                raise
        return
    if not action.startswith("filter:"):
        answer_callback(session, token, query["id"])
        return
    with closing(sqlite3.connect(bot.DB)) as db, db:
        bot.init_db(db)
        max_usd, rooms, districts = bot.read_settings(db)
        if action == "filter:price":
            db.execute("CREATE TABLE IF NOT EXISTS bot_state (name TEXT PRIMARY KEY, value INTEGER NOT NULL)")
            db.execute("INSERT OR REPLACE INTO bot_state VALUES ('awaiting_price', 1)")
            db.commit()
            answer_callback(session, token, query["id"])
            bot.send_text(session, token, chat_id, "Напиши максимальну ціну в USD (100–5000) або /cancel.", KEYBOARD)
            return
        if action == "filter:reset":
            max_usd, rooms, districts = bot.MAX_USD, {1, 2}, set()
        elif action == "filter:preset":
            max_usd, rooms, districts = bot.MAX_USD, {1, 2}, set(bot.DEFAULT_DISTRICTS)
        elif action in ("filter:room:1", "filter:room:2"):
            room = int(action[-1])
            if room in rooms and len(rooms) == 1:
                answer_callback(session, token, query["id"], "Залиши хоча б одну кімнатність")
                return
            rooms.symmetric_difference_update({room})
        elif action.startswith("filter:district:") and action.rsplit(":", 1)[-1].isdigit():
            index = int(action.rsplit(":", 1)[-1])
            if index >= len(bot.DISTRICTS):
                answer_callback(session, token, query["id"], "Невідомий район")
                return
            name = bot.DISTRICTS[index]
            districts.symmetric_difference_update({name})
        else:
            answer_callback(session, token, query["id"], "Невідома дія")
            return
        db.execute("UPDATE settings SET max_usd = ?, rooms = ?, districts = ? WHERE id = 1",
                   (max_usd, ",".join(map(str, sorted(rooms))), ",".join(name for name in bot.DISTRICTS if name in districts)))
        db.commit()
    answer_callback(session, token, query["id"], "Фільтри оновлено")
    try:
        bot.telegram_post(session, token, "editMessageText",
                          {"chat_id": chat_id, "message_id": message["message_id"],
                           "text": filters_text(max_usd, rooms, districts),
                           "reply_markup": filters_markup(max_usd, rooms, districts)})
    except bot.DeliveryError as exc:
        if exc.status_code != 400:
            raise


def send_today(session, token, chat_id):
    now = datetime.now(bot.TZ)
    today = now.date().isoformat()
    with closing(sqlite3.connect(bot.DB)) as db, db:
        bot.init_db(db)
        runs, failures = db.execute(
            "SELECT COUNT(*), COALESCE(SUM(failures), 0) "
            "FROM scan_history WHERE substr(started_at, 1, 10) = ?", (today,)).fetchone()
        listings = db.execute(
            "SELECT d.source, d.title, d.url, d.rooms, d.amount, d.currency, d.district, s.sent_at "
            "FROM sent s JOIN sent_details d ON d.key = s.key "
            "WHERE substr(s.sent_at, 1, 10) = ? ORDER BY s.sent_at DESC, s.rowid DESC", (today,)).fetchall()
    summary = f"За сьогодні ({now:%d.%m.%Y}) надіслано: {len(listings)}. Завершених перевірок: {runs}."
    if failures:
        summary += " Щонайменше одна перевірка була неповною. Подивись «Стан джерел»."
    elif not runs:
        summary += " Сьогодні ще немає запису про завершену перевірку."
    elif not listings:
        summary += " Нових оголошень за твоїми фільтрами не надіслано."
    bot.send_text(session, token, chat_id, summary, KEYBOARD)
    lines = [f"{i}. {source} · {rooms} кімн. · {amount:g} {currency} · {district or 'район не вказано'}\n"
             f"{title[:120]} · надіслано {sent_at[11:16]}\n{url}"
             for i, (source, title, url, rooms, amount, currency, district, sent_at) in enumerate(listings, 1)]
    batch = []
    for line in lines:
        if batch and (len(batch) == 10 or len("\n\n".join(batch)) + len(line) + 2 > 3500):
            bot.send_text(session, token, chat_id, "\n\n".join(batch))
            batch = []
        batch.append(line)
    if batch:
        bot.send_text(session, token, chat_id, "\n\n".join(batch))


def send_status(session, token, chat_id):
    with closing(sqlite3.connect(bot.DB)) as db, db:
        bot.init_db(db)
        sources = db.execute(
            "SELECT name, failed FROM source_status WHERE name != 'RIELTOR.UA' ORDER BY name").fetchall()
        last = db.execute("SELECT started_at FROM scan_history ORDER BY rowid DESC LIMIT 1").fetchone()
    lines = ["Стан джерел:"]
    labels = {bot.SOURCE_OK: "перевірено", bot.SOURCE_DOWN: "недоступне", bot.SOURCE_PARTIAL: "перевірено частково"}
    lines += [f"{name}: {labels.get(state, 'невідомо')}" for name, state in sources]
    if not sources:
        lines.append("Сканування ще не виконувалося.")
    if last:
        lines.append(f"Останній запуск: {datetime.fromisoformat(last[0]):%d.%m.%Y %H:%M}")
    bot.send_text(session, token, chat_id, "\n".join(lines), KEYBOARD)


def handle_update(session, token, chat_id, update):
    if "callback_query" in update:
        handle_callback(session, token, chat_id, update["callback_query"])
        return
    message = update.get("message", {})
    chat = message.get("chat", {})
    if str(chat.get("id")) != chat_id:
        return
    text = message.get("text", "").strip()
    command = text.split(maxsplit=1)[0].split("@", 1)[0].lower() if text else ""
    if command == "/start":
        bot.send_text(session, token, chat_id, "Обери дію кнопкою.", KEYBOARD)
    elif command == "/filters" or text == FILTER_BUTTON:
        send_filters(session, token, chat_id)
    elif command == "/favorites" or text == FAVORITES_BUTTON:
        send_favorites(session, token, chat_id)
    elif command == "/today" or text == TODAY_BUTTON:
        send_today(session, token, chat_id)
    elif command == "/status" or text == STATUS_BUTTON:
        send_status(session, token, chat_id)
    elif command == "/check" or text == SCAN_BUTTON:
        try:
            bot.send_text(session, token, chat_id, "Перевіряю оголошення…", KEYBOARD)
        except bot.DeliveryError:
            logging.error("Could not acknowledge /check; starting the scan anyway")
        try:
            found, failures = bot.run()
        except (bot.DeliveryError, RuntimeError, requests.RequestException, ValueError):
            logging.exception("Manual scan failed")
            bot.send_text(session, token, chat_id, "Перевірка не завершилася. Подивись журнал сервісу.")
        else:
            message = f"Надіслано нових оголошень: {found}."
            if failures:
                message += f" Не вдалося повністю перевірити джерел: {failures}. Подивись «Стан джерел»."
            else:
                message = "Перевірку завершено. " + message
            bot.send_text(session, token, chat_id, message)
    elif command == "/cancel":
        with closing(sqlite3.connect(bot.DB)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS bot_state (name TEXT PRIMARY KEY, value INTEGER NOT NULL)")
            db.execute("DELETE FROM bot_state WHERE name = 'awaiting_price'")
            db.commit()
        bot.send_text(session, token, chat_id, "Введення ціни скасовано.", KEYBOARD)
    else:
        with closing(sqlite3.connect(bot.DB)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS bot_state (name TEXT PRIMARY KEY, value INTEGER NOT NULL)")
            pending = db.execute("SELECT value FROM bot_state WHERE name = 'awaiting_price'").fetchone()
            if not pending:
                return
            if not text.isascii() or not text.isdecimal() or not 100 <= int(text) <= 5000:
                bot.send_text(session, token, chat_id, "Введи ціле число від 100 до 5000 або /cancel.")
                return
            bot.init_db(db)
            db.execute("UPDATE settings SET max_usd = ? WHERE id = 1", (int(text),))
            db.execute("DELETE FROM bot_state WHERE name = 'awaiting_price'")
            db.commit()
        send_filters(session, token, chat_id)


def listen():
    token, chat_id = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        raise ValueError("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env")
    session = requests.Session()
    with closing(sqlite3.connect(bot.DB)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS bot_state (name TEXT PRIMARY KEY, value INTEGER NOT NULL)")
        row = db.execute("SELECT value FROM bot_state WHERE name = 'offset'").fetchone()
        offset = row[0] if row else 0
        while True:
            try:
                response = session.get(f"https://api.telegram.org/bot{token}/getUpdates",
                                       params={"offset": offset, "timeout": 25,
                                               "allowed_updates": '["message","callback_query"]'},
                                       timeout=35)
                data = response.json()
                if response.status_code != 200 or not data.get("ok"):
                    logging.error("Telegram getUpdates failed (HTTP %s)", response.status_code)
                    time.sleep(5)
                    continue
            except (requests.RequestException, ValueError):
                logging.error("Telegram getUpdates request failed")
                time.sleep(5)
                continue
            for update in data.get("result", []):
                update_id = update.get("update_id")
                if not isinstance(update_id, int) or update_id < offset:
                    continue
                try:
                    handle_update(session, token, chat_id, update)
                except bot.DeliveryError:
                    logging.error("Could not reply to a Telegram command")
                finally:
                    offset = update_id + 1
                    db.execute("INSERT OR REPLACE INTO bot_state VALUES ('offset', ?)", (offset,))
                    db.commit()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    listen()
