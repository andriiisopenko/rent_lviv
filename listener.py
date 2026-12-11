"""Handle rental bot commands and keyboard buttons."""

import logging
import os
import sqlite3
import time
from datetime import datetime

import requests

import bot


SCAN_BUTTON = "🔎 Сканувати зараз"
TODAY_BUTTON = "📋 Сьогодні"
STATUS_BUTTON = "📡 Стан джерел"
KEYBOARD = {"keyboard": [[SCAN_BUTTON, TODAY_BUTTON], [STATUS_BUTTON]],
            "resize_keyboard": True, "is_persistent": True}


def send_today(session, token, chat_id):
    today = datetime.now(bot.TZ).date().isoformat()
    with sqlite3.connect(bot.DB) as db:
        bot.init_db(db)
        runs, found, failures = db.execute(
            "SELECT COUNT(*), COALESCE(SUM(sent_count), 0), COALESCE(SUM(failures), 0) "
            "FROM scan_history WHERE substr(started_at, 1, 10) = ?", (today,)).fetchone()
        listings = db.execute(
            "SELECT d.source, d.title, d.url, d.rooms, d.amount, d.currency "
            "FROM sent s JOIN sent_details d ON d.key = s.key "
            "WHERE substr(s.sent_at, 1, 10) = ? ORDER BY s.sent_at DESC", (today,)).fetchall()
        older = db.execute(
            "SELECT COUNT(*) FROM sent s LEFT JOIN sent_details d ON d.key = s.key "
            "WHERE substr(s.sent_at, 1, 10) = ? AND d.key IS NULL", (today,)).fetchone()[0]
    summary = (f"За сьогодні ({datetime.now(bot.TZ):%d.%m.%Y}): запусків {runs}, "
               f"нових квартир {found}, помилок джерел {failures}.")
    if older:
        summary += f" Раніше збережених записів без деталей: {older}."
    if not listings:
        summary += " Нових оголошень із деталями поки немає."
    bot.send_text(session, token, chat_id, summary, KEYBOARD)
    lines = [f"{i}. {source} · {rooms} кімн. · {amount:g} {currency}\n{title[:120]}\n{url}"
             for i, (source, title, url, rooms, amount, currency) in enumerate(listings, 1)]
    batch = []
    for line in lines:
        if batch and (len(batch) == 10 or len("\n\n".join(batch)) + len(line) + 2 > 3500):
            bot.send_text(session, token, chat_id, "\n\n".join(batch))
            batch = []
        batch.append(line)
    if batch:
        bot.send_text(session, token, chat_id, "\n\n".join(batch))


def send_status(session, token, chat_id):
    with sqlite3.connect(bot.DB) as db:
        bot.init_db(db)
        sources = db.execute("SELECT name, failed FROM source_status ORDER BY name").fetchall()
        last = db.execute("SELECT started_at FROM scan_history ORDER BY rowid DESC LIMIT 1").fetchone()
    lines = ["Стан джерел:"]
    lines += [f"{name}: {'помилка' if failed else 'працює'}" for name, failed in sources]
    if not sources:
        lines.append("Сканування ще не виконувалося.")
    if last:
        lines.append(f"Останній запуск: {datetime.fromisoformat(last[0]):%d.%m.%Y %H:%M}")
    bot.send_text(session, token, chat_id, "\n".join(lines), KEYBOARD)


def handle_update(session, token, chat_id, update):
    message = update.get("message", {})
    chat = message.get("chat", {})
    if str(chat.get("id")) != chat_id:
        return
    text = message.get("text", "").strip()
    command = text.split(maxsplit=1)[0].split("@", 1)[0].lower() if text else ""
    if command == "/start":
        bot.send_text(session, token, chat_id, "Обери дію кнопкою або надішли /check, /today чи /status.", KEYBOARD)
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
            message = f"Перевірку завершено. Нових квартир: {found}."
            if failures:
                message += f" Джерел із помилками: {failures}."
            bot.send_text(session, token, chat_id, message)


def listen():
    token, chat_id = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        raise ValueError("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env")
    session = requests.Session()
    with sqlite3.connect(bot.DB) as db:
        db.execute("CREATE TABLE IF NOT EXISTS bot_state (name TEXT PRIMARY KEY, value INTEGER NOT NULL)")
        row = db.execute("SELECT value FROM bot_state WHERE name = 'offset'").fetchone()
        offset = row[0] if row else 0
        while True:
            try:
                response = session.get(f"https://api.telegram.org/bot{token}/getUpdates",
                                       params={"offset": offset, "timeout": 25, "allowed_updates": '["message"]'},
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
