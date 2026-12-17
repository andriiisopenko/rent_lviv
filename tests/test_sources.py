import contextlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

import requests

import bot


TODAY = date(2026, 12, 18)
EMPTY = "<h2>За вашим запитом нічого не знайдено.</h2>"
FINDLY_HOME = "https://findly.com.ua/properties/12345"
OLX_HOME = "https://www.olx.ua/d/uk/obyavlenie/test-IDabc.html"


class FixtureClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(TODAY.year, TODAY.month, TODAY.day, 12, tzinfo=tz)


class FixtureSession:
    def __init__(self, pages):
        self.pages = pages
        self.calls = []
        self.headers = {}

    def get(self, url, **kwargs):
        page = (kwargs.get("params") or {}).get("page")
        key = (url, page) if page is not None else url
        self.calls.append(key)
        status, html = self.pages[key]
        response = requests.Response()
        response.url = url
        response.status_code = status
        response._content = html.encode()
        response.encoding = "utf-8"
        return response


def ld_json(data):
    return f'<script type="application/ld+json">{json.dumps(data)}</script>'


def findly_fixture(price=750):
    return ld_json({"@graph": [
        {"@type": "RealEstateListing", "datePosted": "2026-12-17T23:30:00Z"},
        {"@type": ["Apartment", "Place"], "numberOfRooms": "2",
         "address": {"addressLocality": "м. Львів", "streetAddress": "вул. Декарта"},
         "additionalProperty": {"propertyID": "district", "value": "Залізничного району"}},
        {"@type": "Offer", "availability": "https://schema.org/InStock", "price": price,
         "priceCurrency": "USD"},
    ]})


def ria_fixture(amount="$780", district="у Франківському районі", rooms=2, listing_id=1234):
    return f'''<section class="realty-item">
        <div class="tit"><a href="/uk/realty-test-{listing_id}.html?src=test">Test RIA</a></div>
        <div data-tm="realty-full-price">{amount}</div>
        <div class="realty-char first-char">{rooms} кімнати</div>
        <p>Опубліковано: <time>18 грудня 2026</time></p>
        <a data-level="area">{district}</a>
    </section>'''


class SourceTests(unittest.TestCase):
    def test_bad_page_does_not_hide_other_room_category(self):
        one, two = bot.DIM_RIA_URLS
        session = FixtureSession({one: (200, "<p>Changed markup</p>"), two: (200, ria_fixture())})
        items = bot.dim_ria(session, TODAY)
        item = next(items)
        self.assertEqual((item.amount, item.currency, item.district, item.rooms), (780, "USD", "Франківський", 2))
        with self.assertRaises(bot.SourceCoverageError) as error:
            next(items)
        self.assertTrue(error.exception.partial)
        self.assertIn("1 rooms", str(error.exception))

    def test_cards_with_unreadable_price_do_not_count_as_healthy(self):
        one, two = bot.DIM_RIA_URLS
        session = FixtureSession({one: (200, ria_fixture("за домовленістю", rooms=1)), two: (200, EMPTY)})
        with self.assertRaises(bot.SourceCoverageError) as error:
            list(bot.dim_ria(session, TODAY))
        self.assertTrue(error.exception.partial)
        self.assertIn("none of 1 cards", str(error.exception))

    def test_findly_tolerates_unrelated_bad_json_and_empty_catalog(self):
        one, two = bot.FINDLY_URLS
        session = FixtureSession({
            one: (200, ld_json({"@type": "ItemList", "itemListElement": []})),
            two: (200, ld_json({"@type": "ItemList", "itemListElement": [{"item": {"@id": "/properties/12345"}}]})),
            FINDLY_HOME: (200, '<script type="application/ld+json">{</script>' + findly_fixture()),
        })
        item, = bot.findly(session, set())
        self.assertEqual((item.url, item.district, item.published), (FINDLY_HOME, "Залізничний", TODAY))

    def test_findly_rejects_nonfinite_price(self):
        session = FixtureSession({FINDLY_HOME: (200, findly_fixture("nan"))})
        with self.assertRaises(bot.SourceCoverageError):
            bot.findly_detail(session, FINDLY_HOME)

    def test_one_unreadable_detail_marks_source_partial_and_keeps_good_item(self):
        one, two = bot.FINDLY_URLS
        invalid_url = "https://findly.com.ua/properties/67890"
        session = FixtureSession({
            one: (200, EMPTY),
            two: (200, ld_json({"@type": "ItemList", "itemListElement": [
                {"item": FINDLY_HOME}, {"item": invalid_url},
            ]})),
            FINDLY_HOME: (200, findly_fixture()), invalid_url: (200, "<p>Unreadable detail</p>"),
        })
        result = bot.findly(session, set())
        self.assertEqual(next(result).url, FINDLY_HOME)
        with self.assertRaises(bot.SourceCoverageError) as error:
            next(result)
        self.assertTrue(error.exception.partial)
        self.assertIn("1 of 2 listing details unreadable", str(error.exception))

    def test_olx_gone_detail_is_not_a_source_failure(self):
        one, two = bot.OLX_URLS
        card = f'<div data-cy="l-card"><a data-testid="card-title-link" href="{OLX_HOME}">Test</a></div>'
        session = FixtureSession({(one, 1): (200, card), (one, 2): (200, EMPTY),
                                  (two, 1): (200, card), (two, 2): (200, EMPTY), OLX_HOME: (410, "")})
        self.assertEqual(list(bot.olx(session, TODAY, set())), [])
        self.assertEqual(session.calls.count(OLX_HOME), 1)

    def test_olx_requires_district_from_location_not_description(self):
        title = "<title>Квартира: $760 - Довгострокова оренда</title>"
        details = "<h1>Оренда</h1><p>Кількість кімнат: 2 кімнати</p><p>Опубліковано 17 грудня</p>"
        description = "<p>Поруч із Франківським районом</p>"
        location = "<p>Місцезнаходження: Львів, Залізничного району</p>"
        for field, expected in ((location, "Залізничний"), ("", None)):
            session = FixtureSession({OLX_HOME: (200, title + details + field + description)})
            item = bot.olx_detail(session, OLX_HOME, TODAY)
            self.assertEqual((item.amount, item.district), (760, expected))

    def test_access_limitation_stops_that_source(self):
        first = (bot.OLX_URLS[0], 1)
        session = FixtureSession({first: (429, "")})
        with self.assertRaises(bot.SourceCoverageError) as error:
            list(bot.olx(session, TODAY, set()))
        self.assertFalse(error.exception.partial)
        self.assertEqual(session.calls, [first])

    def test_price_district_and_date_inputs(self):
        for text, expected in {
            "1,200 $": (1200, "USD"), "1.200 $": (1200, "USD"), "1,450.00 USD": (1450, "USD"),
            "$760": (760, "USD"), "19\u202f500,25 грн": (19500.25, "UAH"), "1,20,000 $": None,
            "1  200 $": (1200, "USD"), "1, 200 $": None, "$1, 200": None, "1. 200 $": None,
        }.items():
            with self.subTest(text=text):
                self.assertEqual(bot.parse_price(text), expected)
        self.assertEqual(bot.detect_district("Залізничного району"), "Залізничний")
        self.assertIsNone(bot.detect_district("Франківський або Галицький"))
        self.assertIsNone(bot.parse_date("Опубліковано 31 листопада 2026", TODAY))

    def test_dry_run_filters_real_parsed_cards_and_uses_partial_source(self):
        one, two = bot.DIM_RIA_URLS
        pages = {
            **{(base, page): (200, EMPTY) for base in bot.OLX_URLS for page in (1, 2)},
            **{base: (200, EMPTY) for base in bot.FINDLY_URLS},
            one: (200, "<p>Changed markup</p>"),
            two: (200, ria_fixture() + ria_fixture("1,200 $", listing_id=1235)
                  + ria_fixture("$780", "район невідомий", listing_id=1236)),
        }
        session = FixtureSession(pages)
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as state:
            db_path = Path(state) / "seen.sqlite3"
            with contextlib.closing(sqlite3.connect(db_path)) as db, db:
                bot.init_db(db)
                db.execute("UPDATE settings SET districts = 'Франківський' WHERE id = 1")
            before = db_path.read_bytes()
            with (patch.object(bot.requests, "Session", return_value=session),
                  patch.object(bot, "datetime", FixtureClock),
                  patch.object(bot, "DB", db_path), patch.object(bot, "LOCK", Path(state) / "seen.lock"),
                  patch.object(bot, "nbu_rates", return_value={"USD": 40, "EUR": 45}),
                  patch.object(bot, "listing_photo", return_value=None),
                  patch.object(bot, "send") as send, contextlib.redirect_stdout(output), self.assertLogs(level="ERROR")):
                self.assertEqual(bot.run(dry_run=True), (1, 1))
                send.assert_not_called()
            self.assertEqual(before, db_path.read_bytes())
        self.assertIn("DIM.RIA: 780 USD", output.getvalue())
        self.assertNotIn("1200 USD", output.getvalue())

    def test_scan_records_distinct_statuses_without_repeated_alerts(self):
        ria_one, ria_two = bot.DIM_RIA_URLS
        session = FixtureSession({
            (bot.OLX_URLS[0], 1): (429, ""), **{base: (200, EMPTY) for base in bot.FINDLY_URLS},
            ria_one: (200, "<p>Changed markup</p>"), ria_two: (200, ria_fixture()),
        })
        with tempfile.TemporaryDirectory() as state:
            path = Path(state) / "seen.sqlite3"
            with (patch.object(bot.requests, "Session", return_value=session),
                  patch.object(bot, "datetime", FixtureClock), patch.object(bot, "DB", path),
                  patch.object(bot, "LOCK", Path(state) / "seen.lock"),
                  patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "fixture", "TELEGRAM_CHAT_ID": "fixture"}),
                  patch.object(bot, "nbu_rates", return_value={"USD": 40, "EUR": 45}),
                  patch.object(bot, "listing_photo", return_value=None), patch.object(bot, "send") as send,
                  patch.object(bot, "send_text") as send_status, self.assertLogs(level="ERROR")):
                self.assertEqual(bot.run(), (1, 2))
                self.assertEqual(bot.run(), (0, 2))
            with contextlib.closing(sqlite3.connect(path)) as db:
                self.assertEqual(dict(db.execute("SELECT name, failed FROM source_status")),
                                 {"OLX": bot.SOURCE_DOWN, "Findly": bot.SOURCE_OK, "DIM.RIA": bot.SOURCE_PARTIAL})
            send.assert_called_once()
            self.assertEqual(send_status.call_count, 2)


if __name__ == "__main__":
    unittest.main()
