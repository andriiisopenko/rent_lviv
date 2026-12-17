"""Synthetic scan and chat flows backed by disposable SQLite."""
import os
import sqlite3
import tempfile
import unittest
from contextlib import ExitStack, closing
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import bot
import listener


class RentBotIntegrationTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.directory = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.db_path = self.directory / "seen.sqlite3"
        stack.enter_context(patch.object(bot, "DB", self.db_path))
        stack.enter_context(patch.object(bot, "LOCK", self.directory / "seen.lock"))
        stack.enter_context(patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "mock", "TELEGRAM_CHAT_ID": "1"}))
        stack.enter_context(patch("socket.socket.connect", side_effect=AssertionError("Network not allowed")))

    def listing(self, source, url, title, **kwargs):
        return bot.Listing(source, url, title, 2, 760, "USD", bot.SINCE,
                           district="Галицький", **kwargs)

    def test_exact_origin_and_confirmed_photo_match_but_different_buildings_stay_separate(self):
        olx = self.listing("OLX", "https://www.olx.ua/d/uk/example-IDz.html", "вул. Франка, 12, кв. 4")
        mirror = self.listing("Findly", "https://findly.com.ua/properties/1", "Oголошення", origin="OLX:35")
        same = self.listing("DIM.RIA", "https://dom.ria.com/uk/realty-rent-20.html", "вулиця Франка, 12, кв. 4")
        different = self.listing("DIM.RIA", "https://dom.ria.com/uk/realty-rent-21.html", "вулиця Франка, 14, кв. 4")
        unknown = self.listing("DIM.RIA", "https://dom.ria.com/uk/realty-rent-22.html", "Здається квартира")
        with (patch.object(bot, "nbu_rates", return_value={"USD": 40, "EUR": 45}),
              patch.object(bot, "olx", return_value=[olx]),
              patch.object(bot, "findly", return_value=[mirror]),
              patch.object(bot, "dim_ria", return_value=[same, different, unknown]),
              patch.object(bot, "listing_photo", return_value="fake-image") as photo,
              patch.object(bot, "photo_fingerprint", return_value=7),
              patch.object(bot, "send") as send):
            self.assertEqual(bot.run(), (3, 0))
            self.assertEqual([call.args[3].key for call in send.call_args_list],
                             [olx.key, different.key, unknown.key])
            self.assertNotIn(mirror.key, [call.args[1].key for call in photo.call_args_list])
            self.assertEqual(bot.run(), (0, 0))
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM sent_details").fetchone(), (3,))

    def test_shared_building_photo_does_not_hide_apartments_without_matching_unit_number(self):
        from dataclasses import replace

        first = self.listing("DIM.RIA", "https://dom.ria.com/uk/realty-rent-20.html",
                             "Другий поверх", address="вулиця Франка, 12")
        second = replace(first, title="П’ятий поверх")
        self.assertIsNone(bot.photo_group(first))
        self.assertIsNone(bot.photo_group(second))
        self.assertNotEqual(bot.photo_group(replace(first, address="вулиця Франка, 12, кв. 2")),
                            bot.photo_group(replace(second, address="вулиця Франка, 12, кв. 5")))

    def test_today_counts_delivered_rows_even_without_scan_summary_and_reports_partial(self):
        now = datetime.now(bot.TZ).isoformat()
        with closing(sqlite3.connect(self.db_path)) as db, db:
            bot.init_db(db)
            db.execute("INSERT INTO sent VALUES (?, ?)", ("a", now))
            db.execute("""INSERT INTO sent_details
                (key, source, url, title, rooms, amount, currency, district, button_id)
                VALUES ('a', 'OLX', 'https://www.olx.ua/example', 'Test apartment', 2, 760,
                        'USD', 'Галицький', 'test-btn')""")
            db.execute("INSERT INTO source_status VALUES ('OLX', ?)", (bot.SOURCE_PARTIAL,))
        with patch.object(bot, "send_text") as send:
            listener.send_today(None, "mock", "1")
            texts = [call.args[3] for call in send.call_args_list]
            self.assertIn("надіслано: 1", texts[0])
            self.assertIn("Галицький", texts[1])
            listener.send_status(None, "mock", "1")
            self.assertIn("перевірено частково", send.call_args.args[3])

    def test_legacy_database_and_favorites_survive_additive_migration(self):
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("CREATE TABLE listing_matches (key TEXT PRIMARY KEY, origin TEXT, "
                       "rooms INTEGER NOT NULL, district TEXT, photo_hash TEXT)")
            db.execute("INSERT INTO listing_matches VALUES ('old', 'OLX:7', 1, 'Галицький', 'ff')")
            db.execute("CREATE TABLE favorites (key TEXT PRIMARY KEY)")
            db.execute("INSERT INTO favorites VALUES ('old')")
            db.execute("CREATE TABLE settings (id INTEGER PRIMARY KEY, max_usd INTEGER NOT NULL, "
                       "rooms TEXT NOT NULL, districts TEXT NOT NULL)")
            db.execute("INSERT INTO settings VALUES (1, 725, '1', '')")
            bot.init_db(db)
            self.assertEqual(db.execute("SELECT origin,photo_group FROM listing_matches").fetchall(),
                             [("OLX:7", None)])
            self.assertEqual(db.execute("SELECT key FROM favorites").fetchall(), [("old",)])
            self.assertEqual(bot.read_settings(db), (725, {1}, set()))

    def test_preset_restores_requested_search_only_when_tapped(self):
        with closing(sqlite3.connect(self.db_path)) as db, db:
            bot.init_db(db)
            db.execute("UPDATE settings SET max_usd = 700, rooms = '1', districts = ''")
            bot.init_db(db)
            self.assertEqual(bot.read_settings(db), (700, {1}, set()))
        update = {"message": {"chat": {"id": 1}, "message_id": 123}, "from": {"id": 1},
                  "id": "cb", "data": "filter:preset"}
        with patch.object(bot, "telegram_post") as request:
            listener.handle_callback(None, "mock", "1", update)
            self.assertGreaterEqual(request.call_count, 2)
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(bot.read_settings(db), (800, {1, 2}, set(bot.DEFAULT_DISTRICTS)))


if __name__ == "__main__":
    unittest.main()
