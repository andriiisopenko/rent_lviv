"""Listen for an authorized Telegram /check command."""

import logging
import os
import sqlite3
import time

import requests

import bot


def handle_update(session, token, chat_id, update):
    message = update.get("message", {})
    chat = message.get("chat", {})
    if str(chat.get("id")) != chat_id:
        return
    command = message.get("text", "").strip().split(maxsplit=1)
    command = command[0].split("@", 1)[0].lower() if command else ""
    if command == "/start":
        bot.send_text(session, token, chat_id, "Надішли /check, щоб перевірити нові квартири зараз.")
    elif command == "/check":
        try:
            bot.send_text(session, token, chat_id, "Перевіряю оголошення…")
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
