"""Find Lviv long-term rentals and send unseen matches to Telegram."""

import argparse
import fcntl
import hashlib
import json
import logging
import os
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from io import BytesIO
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, urljoin, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup
from PIL import Image, ImageStat


TZ = ZoneInfo("Europe/Kyiv")
SINCE = date(2026, 11, 1)
MAX_USD = 800
DISTRICTS = ("Галицький", "Залізничний", "Личаківський", "Сихівський", "Франківський", "Шевченківський")
DB = Path(__file__).with_name("seen.sqlite3")
LOCK = Path(__file__).with_name("seen.lock")
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; LvivRentWatcher/1.0)"}
OLX_URLS = (
    "https://www.olx.ua/uk/nedvizhimost/kvartiry/dolgosrochnaya-arenda-kvartir/1-kmnata/lvov/",
    "https://www.olx.ua/uk/nedvizhimost/kvartiry/dolgosrochnaya-arenda-kvartir/2-kmnati/lvov/",
)
FINDLY_URLS = (
    "https://findly.com.ua/lviv/flats-rent/1-room",
    "https://findly.com.ua/lviv/flats-rent/2-rooms",
)
DIM_RIA_URLS = (
    "https://dom.ria.com/uk/arenda-kvartir/lvov-1k/",
    "https://dom.ria.com/uk/arenda-kvartir/lvov-2k/",
)
MONTHS = {
    "січня": 1, "лютого": 2, "березня": 3, "квітня": 4,
    "травня": 5, "червня": 6, "липня": 7, "серпня": 8,
    "вересня": 9, "жовтня": 10, "листопада": 11, "грудня": 12,
}
MONTHS.update({name[:3]: number for name, number in MONTHS.items()})
PRICE_RE = re.compile(r"([\d\s\u00a0]+(?:[.,]\d{1,2})?)\s*(грн\.?|₴|\$|USD|€|EUR)", re.I)
OLX_ID_ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
FINDLY_ORIGINS = {"olx": "OLX", "dom_ria": "DIM.RIA"}
MAX_PHOTO_BYTES = 8 * 1024 * 1024


class DeliveryError(Exception):
    """A Telegram delivery failure, separate from a listing source failure."""

    def __init__(self, message, status_code=None):
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class Listing:
    source: str
    url: str
    title: str
    rooms: int
    amount: float
    currency: str
    published: date
    photo: Optional[str] = None
    district: Optional[str] = None
    origin: Optional[str] = None

    @property
    def key(self):
        if self.source == "DIM.RIA":
            match = re.search(r"-(\d+)\.html$", self.url)
            if match:
                return "DIM.RIA:" + match.group(1)
        return self.source + ":" + urlunsplit((*urlsplit(self.url)[:3], "", ""))


def get(session, url, **kwargs):
    response = session.get(url, timeout=20, **kwargs)
    response.raise_for_status()
    return response


def page_photo(soup, page_url):
    image = soup.select_one('meta[property="og:image"]')
    content = image.get("content") if image else None
    url = urljoin(page_url, content) if content else ""
    return url if url.startswith(("https://", "http://")) else None


def original_id(key):
    source, _, value = key.partition(":")
    if source == "OLX":
        slug = re.search(r"-ID([0-9A-Za-z]+)\.html/?$", urlsplit(value).path)
        if slug:
            number = 0
            for char in slug.group(1):
                number = number * 62 + OLX_ID_ALPHABET.index(char)
            return f"OLX:{number}"
    if source == "DIM.RIA" and value.isdecimal():
        return key
    return None


def findly_origin(soup):
    for link in soup.select('a[href^="https://t.me/findly_official_bot?"]'):
        start = parse_qs(urlsplit(link["href"]).query).get("start", [""])[0]
        match = re.fullmatch(r"w-([a-z_]+)-(\d+)", start)
        if match and match.group(1) in FINDLY_ORIGINS:
            return f"{FINDLY_ORIGINS[match.group(1)]}:{match.group(2)}"
    return None


def listing_photo(session, item):
    if item.photo:
        return item.photo
    try:
        return page_photo(BeautifulSoup(get(session, item.url).text, "html.parser"), item.url)
    except requests.RequestException:
        logging.warning("Could not fetch photo for %s", item.source)
        return None


def photo_fingerprint(session, photo):
    if not photo:
        return None
    data = bytearray()
    try:
        with session.get(photo, timeout=(4, 8), stream=True) as response:
            response.raise_for_status()
            for chunk in response.iter_content(chunk_size=65536):
                data.extend(chunk)
                if len(data) > MAX_PHOTO_BYTES:
                    return None
        with Image.open(BytesIO(data)) as image:
            if min(image.size) < 32 or image.width * image.height > 20_000_000:
                return None
            small = image.convert("L").resize((9, 9), Image.Resampling.LANCZOS)
        if ImageStat.Stat(small).stddev[0] < 12:
            return None
        pixels = list(small.getdata())
        bits = 0
        for row in range(8):
            for col in range(8):
                i = row * 9 + col
                bits = (bits << 1) | (pixels[i] < pixels[i + 1])
                bits = (bits << 1) | (pixels[i] < pixels[i + 9])
        return bits
    except (requests.RequestException, OSError, ValueError, Image.DecompressionBombError):
        return None


def detect_district(text):
    matches = [name for name in DISTRICTS if re.search(rf"\b{name}\b", text, re.I)]
    return matches[0] if len(matches) == 1 else None


def favorite_id(key):
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:20]


def favorite_markup(button_id, saved=False):
    return {"inline_keyboard": [[{"text": "★ Збережено" if saved else "☆ В обране",
                                  "callback_data": ("fav:remove:" if saved else "fav:add:") + button_id}]]}


def parse_price(value):
    match = PRICE_RE.search(value.replace("\u202f", " "))
    if not match:
        return None
    number = float(match.group(1).replace(" ", "").replace("\u00a0", "").replace(",", "."))
    symbol = match.group(2).lower()
    currency = "USD" if symbol in ("$", "usd") else "EUR" if symbol in ("€", "eur") else "UAH"
    return number, currency


def parse_date(text, today):
    lower = text.lower()
    if "сьогодні" in lower:
        return today
    if "вчора" in lower:
        return today - timedelta(days=1)
    if re.search(r"\b\d+\s+годин[иу]?\s+тому", lower):
        return today
    days = re.search(r"\b(\d{1,2})\s+(?:день|дні|днів)\s+тому", lower)
    if days:
        return today - timedelta(days=int(days.group(1)))
    iso = re.search(r"(20\d{2})-(\d{2})-(\d{2})", lower)
    if iso:
        return date(*map(int, iso.groups()))
    local = re.search(r"(\d{1,2})\s+([а-яіїєґ]+)\.?(?:\s+(20\d{2}))?", lower)
    if local and local.group(2) in MONTHS:
        year = int(local.group(3)) if local.group(3) else today.year
        result = date(year, MONTHS[local.group(2)], int(local.group(1)))
        return result.replace(year=year - 1) if not local.group(3) and result > today else result
    return None


def nbu_rates(session):
    data = get(session, "https://bank.gov.ua/NBUStatService/v1/statdirectory/exchangeNew", params={"json": ""}).json()
    rates = {row["cc"]: float(row["rate"]) for row in data if row.get("cc") in ("USD", "EUR")}
    if len(rates) != 2 or min(rates.values()) <= 0:
        raise ValueError("NBU did not return USD and EUR rates")
    return rates


def usd_value(item, rates):
    return item.amount if item.currency == "USD" else item.amount * rates[item.currency] / rates["USD"] if item.currency == "EUR" else item.amount / rates["USD"]


def olx_detail(session, url, today):
    soup = BeautifulSoup(get(session, url).text, "html.parser")
    text = soup.get_text(" ", strip=True)
    rooms = re.search(r"Кількість кімнат\s*:\s*([1-9])\s*кімнат", text, re.I)
    posted = re.search(r"Опубліковано\s+(сьогодні|вчора|\d{1,2}\s+[а-яіїєґ]+\s+20\d{2})", text, re.I)
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    # The page title contains the original asking price, before OLX converts it to UAH.
    price = parse_price(title.split(" - Довгострокова", 1)[0].rsplit(":", 1)[-1])
    if not (rooms and posted and price):
        return None
    published = parse_date(posted.group(1), today)
    if not published:
        return None
    heading = soup.find("h1")
    name = heading.get_text(" ", strip=True) if heading else title.split(":", 1)[0]
    location = re.search(r"Місцезнаходження\s+Львів,\s*([А-ЯІЇЄҐа-яіїєґ]+)", text, re.I)
    district = detect_district(location.group(1)) if location else detect_district(text)
    return Listing("OLX", url, name, int(rooms.group(1)), *price, published,
                   page_photo(soup, url), district)


def olx(session, today, already_seen):
    for base in OLX_URLS:
        for page in (1, 2):
            params = {"search[order]": "created_at:desc", "page": page}
            soup = BeautifulSoup(get(session, base, params=params).text, "html.parser")
            cards = soup.select('[data-cy="l-card"]')
            if not cards:
                raise ValueError("OLX listing cards were not found (layout or access changed)")
            for card in cards:
                anchor = card.select_one('[data-testid="card-title-link"]')
                if not anchor or not anchor.get("href"):
                    continue
                url = urljoin(base, anchor["href"]).split("?", 1)[0]
                key = "OLX:" + url
                if key in already_seen:
                    continue
                # OLX search results show promotion/update times; verify on the detail page.
                item = olx_detail(session, url, today)
                if item:
                    yield item


def findly_data(soup):
    graph = {}
    for script in soup.select('script[type="application/ld+json"]'):
        data = json.loads(script.get_text())
        if isinstance(data, dict):
            graph.update((node.get("@type"), node) for node in data.get("@graph", ()))
    return graph


def findly_detail(session, url):
    try:
        response = get(session, url)
    except requests.HTTPError as exc:
        if exc.response is not None and exc.response.status_code in (404, 410):
            return None
        raise

    soup = BeautifulSoup(response.text, "html.parser")
    graph = findly_data(soup)
    listing = graph.get("RealEstateListing", {})
    apartment = graph.get("Apartment", {})
    offer = graph.get("Offer", {})
    address = apartment.get("address", {})
    if address.get("addressLocality") != "Львів" or offer.get("availability") != "https://schema.org/InStock":
        return None
    rooms = apartment.get("numberOfRooms")
    currency = offer.get("priceCurrency")
    if rooms not in (1, 2) or currency not in ("UAH", "USD", "EUR"):
        return None
    try:
        amount = float(offer["price"])
        published = datetime.fromisoformat(listing["datePosted"].replace("Z", "+00:00")).astimezone(TZ).date()
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    district = next((prop.get("value") for prop in apartment.get("additionalProperty", ())
                     if prop.get("propertyID") == "district"), None)
    title = address.get("streetAddress") or listing.get("name") or "Квартира у Львові"
    return Listing("Findly", url, title, rooms, amount, currency, published,
                   page_photo(soup, url), detect_district(district or ""), findly_origin(soup))


def findly(session, already_seen):
    checked = set(already_seen)
    for base in FINDLY_URLS:
        soup = BeautifulSoup(get(session, base).text, "html.parser")
        catalog = findly_data(soup).get("ItemList")
        if catalog is None:
            raise ValueError("Findly listing data was not found (layout or access changed)")
        for entry in catalog.get("itemListElement", ()):
            url = entry.get("item", {}).get("url", "")
            if not re.fullmatch(r"https://findly\.com\.ua/properties/\d+", url):
                continue
            key = "Findly:" + url
            if key in checked:
                continue
            checked.add(key)
            item = findly_detail(session, url)
            if item:
                yield item


def dim_ria(session, today):
    for rooms, base in enumerate(DIM_RIA_URLS, start=1):
        soup = BeautifulSoup(get(session, base).text, "html.parser")
        cards = soup.select("section.realty-item")
        if not cards:
            raise ValueError("DIM.RIA listing cards were not found (layout or access changed)")
        for card in cards:
            anchor = card.select_one('.tit a[href*="/realty-"]')
            price_tag = card.select_one('[data-tm="realty-full-price"]')
            room_tag = card.select_one(".realty-char.first-char")
            if not anchor or not price_tag or not room_tag or not re.search(rf"\b{rooms}\s+кімнат", room_tag.get_text(" ", strip=True)):
                continue
            price = parse_price(price_tag.get_text(" ", strip=True))
            date_text = next((part for part in card.stripped_strings if part.lower().startswith(("опубліковано", "вчора", "сьогодні"))), "")
            published = parse_date(date_text, today)
            if not (price and published):
                continue
            title = anchor.get_text(" ", strip=True)
            url = urljoin(base, anchor["href"]).split("?", 1)[0]
            areas = " ".join(link.get_text(" ", strip=True) for link in card.select('a[data-level="area"]'))
            yield Listing("DIM.RIA", url, title, rooms, *price, published, district=detect_district(areas))


def telegram_post(session, token, method, payload):
    for attempt in range(3):
        try:
            response = session.post(f"https://api.telegram.org/bot{token}/{method}", json=payload, timeout=20)
        except requests.RequestException:
            if attempt == 2:
                raise DeliveryError("Telegram request failed after 3 attempts") from None
            time.sleep(2 ** attempt)
            continue

        try:
            data = response.json()
        except ValueError:
            data = {}
        if response.status_code == 200 and data.get("ok"):
            return
        if response.status_code == 429 and attempt < 2:
            delay = data.get("parameters", {}).get("retry_after")
            if isinstance(delay, int) and 0 < delay <= 60:
                time.sleep(delay)
                continue
        elif response.status_code >= 500 and attempt < 2:
            time.sleep(2 ** attempt)
            continue
        raise DeliveryError(f"Telegram rejected the message (HTTP {response.status_code})", response.status_code)


def send_text(session, token, chat_id, message, reply_markup=None):
    payload = {"chat_id": chat_id, "text": message, "disable_web_page_preview": True}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    telegram_post(session, token, "sendMessage", payload)


def send(session, token, chat_id, item, approximate_usd, photo):
    message = (f"{item.source} · {item.rooms} кімн. · {item.amount:g} {item.currency} "
               f"(≈ {approximate_usd:.0f} USD)\n{item.title}\n"
               f"{item.district or 'Район не вказано'} · {item.published:%d.%m.%Y}\n{item.url}")
    markup = favorite_markup(favorite_id(item.key))
    if photo and len(message) <= 1024:
        try:
            telegram_post(session, token, "sendPhoto", {"chat_id": chat_id, "photo": photo,
                                                        "caption": message, "reply_markup": markup})
            return
        except DeliveryError as exc:
            if exc.status_code != 400:
                raise
            logging.warning("Telegram could not use the photo for %s; sending text", item.source)
    send_text(session, token, chat_id, message, markup)


def run(dry_run=False, seed=False):
    # The timer and the command listener may request a scan at the same time.
    with LOCK.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return scan(dry_run, seed)


def init_db(db):
    db.execute("CREATE TABLE IF NOT EXISTS sent (key TEXT PRIMARY KEY, sent_at TEXT NOT NULL)")
    db.execute("""CREATE TABLE IF NOT EXISTS listing_matches (
        key TEXT PRIMARY KEY, origin TEXT, rooms INTEGER NOT NULL, district TEXT, photo_hash TEXT)""")
    db.execute("CREATE TABLE IF NOT EXISTS source_status (name TEXT PRIMARY KEY, failed INTEGER NOT NULL)")
    db.execute("""CREATE TABLE IF NOT EXISTS sent_details (
        key TEXT PRIMARY KEY, source TEXT NOT NULL, url TEXT NOT NULL,
        title TEXT NOT NULL, rooms INTEGER NOT NULL, amount REAL NOT NULL,
        currency TEXT NOT NULL)""")
    columns = {row[1] for row in db.execute("PRAGMA table_info(sent_details)")}
    if "district" not in columns:
        db.execute("ALTER TABLE sent_details ADD COLUMN district TEXT")
    if "button_id" not in columns:
        db.execute("ALTER TABLE sent_details ADD COLUMN button_id TEXT")
    db.execute("CREATE TABLE IF NOT EXISTS favorites (key TEXT PRIMARY KEY)")
    db.execute("""CREATE TABLE IF NOT EXISTS settings (
        id INTEGER PRIMARY KEY CHECK (id = 1), max_usd INTEGER NOT NULL,
        rooms TEXT NOT NULL, districts TEXT NOT NULL)""")
    db.execute("INSERT OR IGNORE INTO settings VALUES (1, ?, '1,2', '')", (MAX_USD,))
    db.execute("""CREATE TABLE IF NOT EXISTS scan_history (
        started_at TEXT NOT NULL, sent_count INTEGER NOT NULL, failures INTEGER NOT NULL)""")


def read_settings(db):
    max_usd, rooms, districts = db.execute(
        "SELECT max_usd, rooms, districts FROM settings WHERE id = 1").fetchone()
    return max_usd, {int(value) for value in rooms.split(",") if value}, set(filter(None, districts.split(",")))


def scan(dry_run=False, seed=False):
    token, chat_id = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not (dry_run or seed) and (not token or not chat_id):
        raise ValueError("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env")
    today = datetime.now(TZ).date()
    started_at = datetime.now(TZ).isoformat()
    session = requests.Session()
    session.headers.update(HEADERS)
    rates = nbu_rates(session)
    with sqlite3.connect(DB) as db:
        init_db(db)
        max_usd, selected_rooms, selected_districts = read_settings(db)
        seen = {row[0] for row in db.execute("SELECT key FROM sent")}
        origins = {origin for key in seen if (origin := original_id(key))}
        photos = {1: [], 2: []}
        for key, origin, rooms, district, photo_hash in db.execute(
                "SELECT key, origin, rooms, district, photo_hash FROM listing_matches"):
            seen.add(key)
            if origin:
                origins.add(origin)
            if photo_hash:
                photos[rooms].append((district, int(photo_hash, 16)))
        found = 0
        duplicates = 0
        sources = [("OLX", lambda: olx(session, today, seen)),
                   ("Findly", lambda: findly(session, seen)),
                   ("DIM.RIA", lambda: dim_ria(session, today))]
        failures = 0
        for name, fetch in sources:
            try:
                count = 0
                for item in fetch():
                    count += 1
                    if item.key in seen or item.rooms not in selected_rooms or not SINCE <= item.published <= today:
                        continue
                    usd = usd_value(item, rates)
                    if not 0 < usd <= max_usd or (selected_districts and item.district not in selected_districts):
                        continue
                    origin = item.origin or original_id(item.key)
                    photo = listing_photo(session, item)
                    photo_hash = photo_fingerprint(session, photo)
                    same_photo = photo_hash is not None and any(
                        (not district or not item.district or district == item.district)
                        and bin(photo_hash ^ previous_hash).count("1") <= 4
                        for district, previous_hash in photos[item.rooms])
                    duplicate = origin in origins or same_photo
                    if duplicate:
                        duplicates += 1
                    else:
                        found += 1
                        if dry_run:
                            print(f"{item.source}: {item.amount:g} {item.currency} | {item.title} | {item.url}")
                        else:
                            if not seed:
                                send(session, token, chat_id, item, usd, photo)
                                db.execute("""INSERT INTO sent_details
                                    (key, source, url, title, rooms, amount, currency, district, button_id)
                                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                                           (item.key, item.source, item.url, item.title,
                                            item.rooms, item.amount, item.currency, item.district, favorite_id(item.key)))
                            db.execute("INSERT INTO sent VALUES (?, ?)", (item.key, datetime.now(TZ).isoformat()))

                    # Keep alternate IDs, but avoid chaining approximate photo matches.
                    if same_photo:
                        photo_hash = None
                    if not dry_run:
                        db.execute("INSERT INTO listing_matches VALUES (?, ?, ?, ?, ?)",
                                   (item.key, origin, item.rooms, item.district,
                                    f"{photo_hash:032x}" if photo_hash is not None else None))
                        db.commit()
                    seen.add(item.key)
                    if origin:
                        origins.add(origin)
                    if photo_hash is not None:
                        photos[item.rooms].append((item.district, photo_hash))
                logging.info("%s: examined %d cards", name, count)
            except DeliveryError:
                raise
            except (requests.RequestException, ValueError) as exc:
                failures += 1
                logging.error("%s: %s", name, exc)
                failed = True
            else:
                failed = False
            if not (dry_run or seed):
                previous = db.execute("SELECT failed FROM source_status WHERE name = ?", (name,)).fetchone()
                if (previous is None and failed) or (previous is not None and bool(previous[0]) != failed):
                    state = "unavailable" if failed else "recovered"
                    try:
                        send_text(session, token, chat_id, f"Rental source {name}: {state}. Check the service logs.")
                    except DeliveryError as exc:
                        logging.error("Could not report %s status: %s", name, exc)
                        continue
                db.execute("INSERT OR REPLACE INTO source_status VALUES (?, ?)", (name, int(failed)))
                db.commit()
        result = "found" if dry_run else "seeded" if seed else "sent"
        logging.info("%d duplicate listings skipped", duplicates)
        logging.info("%d matching listings %s", found, result)
        if not (dry_run or seed):
            db.execute("INSERT INTO scan_history VALUES (?, ?, ?)", (started_at, found, failures))
            db.commit()
        if failures == len(sources):
            raise RuntimeError("All listing sources failed; inspect the source errors above")
        return found, failures


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Print matches without sending or marking them sent")
    mode.add_argument("--seed", action="store_true", help="Mark current matches as seen without sending them")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    run(args.dry_run, args.seed)
