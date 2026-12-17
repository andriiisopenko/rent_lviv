"""Find Lviv long-term rentals and send unseen matches to Telegram."""

import argparse
import fcntl
import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import time
from contextlib import closing, contextmanager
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
DEFAULT_DISTRICTS = ("Галицький", "Залізничний", "Франківський")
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
PRICE_TOKEN = r"[+-]?\d+(?:[ .,\u00a0\u202f]+\d+)*"
PRICE_CURRENCY = r"(?:грн\.?|₴|UAH|\$|USD|€|EUR)"
PRICE_RE = re.compile(
    rf"(?<!\w)(?P<outer_sign>[+-]?)(?P<prefix_currency>{PRICE_CURRENCY})\s*(?P<prefix_number>{PRICE_TOKEN})(?![.,]\d)"
    rf"|(?<![\d.,])(?P<suffix_number>{PRICE_TOKEN})\s*(?P<suffix_currency>{PRICE_CURRENCY})(?!\w)",
    re.I,
)
OLX_ID_ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
FINDLY_ORIGINS = {"olx": "OLX", "dom_ria": "DIM.RIA"}
MAX_PHOTO_BYTES = 8 * 1024 * 1024
SOURCE_OK, SOURCE_DOWN, SOURCE_PARTIAL = 0, 1, 2
NO_RESULTS_RE = re.compile(
    r"^(?:(?:за вашим запитом )?(?:нічого|оголошень) не знайдено|немає (?:оголошень|результатів))[.!]?$", re.I,
)


class DeliveryError(Exception):
    """A Telegram delivery failure, separate from a listing source failure."""

    def __init__(self, message, status_code=None):
        super().__init__(message)
        self.status_code = status_code


class SourceCoverageError(ValueError):
    """A source omitted at least one catalog section or an entire set of new cards."""

    def __init__(self, message, partial=False):
        super().__init__(message)
        self.partial = partial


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
    address: Optional[str] = None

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


def photo_group(item):
    """Require an explicit apartment number, not just a shared building and photo."""
    if not item.district:
        return None
    candidate = item.address or item.title
    if not item.address:
        street = re.search(r"\b(?:вул\.?|вулиця|просп\.?|проспект)\s+([^;|\n]+)", candidate, re.I)
        if not street:
            return None
        candidate = street[1]
    unit_pattern = r"[, ]*\b(?:кв\.|квартира)\s*(?:№\s*)?([1-9]\d{0,4})([а-яіїєґ]?)\s*$"
    unit = re.search(unit_pattern, candidate, flags=re.I)
    if not unit:
        return None
    street = re.sub(r"^\s*(?:вул\.?|вулиця|просп\.?|проспект)\s+", "", candidate[:unit.start()], flags=re.I)
    match = re.fullmatch(
        r"([а-яіїєґ][а-яіїєґ .’'ʼ-]{2,60})[, ]+([1-9]\d{0,3})(?:[- ]?([а-яіїєґ]))?\s*", street, flags=re.I)
    if not match:
        return None
    name, number, suffix = match.groups()
    name = re.sub(r"[ .’'ʼ-]", "", name.casefold())
    return json.dumps([item.district, item.rooms, name, number, (suffix or "").casefold(),
                       "".join(unit.groups()).casefold(), item.currency, float(item.amount)], ensure_ascii=False)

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
    matches = [name for name in DISTRICTS
               if re.search(rf"\b{name[:-2]}(?:ий|ого|ому|ім|им)\b", text, re.I)]
    return matches[0] if len(matches) == 1 else None


def favorite_id(key):
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:20]


def favorite_markup(button_id, saved=False):
    return {"inline_keyboard": [[{"text": "★ Збережено" if saved else "☆ В обране",
                                  "callback_data": ("fav:remove:" if saved else "fav:add:") + button_id}]]}


def parse_price(value):
    match = PRICE_RE.search(value)
    if not match:
        return None
    number = match["prefix_number"] or match["suffix_number"]
    if match["outer_sign"] == "-" or number.startswith("-"):
        return None
    number = number.lstrip("+")
    number = re.sub(r"[ \u00a0\u202f]+", " ", number)
    decimal = re.search(r"[.,](\d{1,2})$", number)
    whole = number[:decimal.start()] if decimal else number
    # Require complete groups of three, not the last fragment of a large amount.
    if not (whole.isdecimal() or re.fullmatch(r"\d{1,3}([ .,])\d{3}(?:\1\d{3})*", whole)):
        return None
    digits = re.sub(r"[ .,]", "", whole)
    amount = float(digits + ("." + decimal[1] if decimal else ""))
    symbol = (match["prefix_currency"] or match["suffix_currency"]).lower()
    currency = "USD" if symbol in ("$", "usd") else "EUR" if symbol in ("€", "eur") else "UAH"
    return amount, currency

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
        try:
            return date(*map(int, iso.groups()))
        except ValueError:
            return None
    local = re.search(r"(\d{1,2})\s+([а-яіїєґ]+)\.?(?:\s+(20\d{2}))?", lower)
    if local and local.group(2) in MONTHS:
        year = int(local.group(3)) if local.group(3) else today.year
        try:
            result = date(year, MONTHS[local.group(2)], int(local.group(1)))
            return result.replace(year=year - 1) if not local.group(3) and result > today else result
        except ValueError:
            return None
    return None


def nbu_rates(session):
    data = get(session, "https://bank.gov.ua/NBUStatService/v1/statdirectory/exchangeNew", params={"json": ""}).json()
    rates = {row["cc"]: float(row["rate"]) for row in data if row.get("cc") in ("USD", "EUR")}
    if len(rates) != 2 or min(rates.values()) <= 0:
        raise ValueError("NBU did not return USD and EUR rates")
    return rates


def usd_value(item, rates):
    return item.amount if item.currency == "USD" else item.amount * rates[item.currency] / rates["USD"] if item.currency == "EUR" else item.amount / rates["USD"]


def detail_soup(session, url):
    try:
        return BeautifulSoup(get(session, url).text, "html.parser")
    except requests.HTTPError as exc:
        if exc.response is not None and exc.response.status_code in (404, 410):
            return None  # The listing was removed after the search page was generated.
        raise


def scan_catalogs(pages, read_page):
    errors = []
    available = False
    for label, *args in pages:
        try:
            for item in read_page(*args):
                available = True
                yield item
        except (requests.RequestException, SourceCoverageError) as exc:
            available |= getattr(exc, "partial", False)
            errors.append(f"{label}: {exc}")
            response = getattr(exc, "response", None)
            if response is not None and response.status_code in (401, 403, 429):
                break  # Do not continue to request pages from a source that limits access.
        else:
            available = True
    if errors:
        raise SourceCoverageError("; ".join(errors), partial=available)


def scan_details(source, urls, already_seen, checked, read_detail):
    invalid = parsed = unknown_district = reviewed = 0
    for url in urls:
        if url in checked or f"{source}:{url}" in already_seen:
            reviewed += 1
            continue
        try:
            item = read_detail(url)
        except SourceCoverageError:
            invalid += 1
            continue
        checked.add(url)
        reviewed += 1
        if item is not None:
            parsed += 1
            unknown_district += item.district is None
            yield item
    logging.info("%s: %d links, %d parsed, %d unreadable, %d without district",
                 source, len(urls), parsed, invalid, unknown_district)
    if invalid:
        raise SourceCoverageError(f"{invalid} of {len(urls)} listing details unreadable", partial=bool(reviewed))


def empty_catalog(soup):
    return any(NO_RESULTS_RE.fullmatch(text) for text in soup.stripped_strings)


def olx_detail(session, url, today):
    soup = detail_soup(session, url)
    if soup is None:
        return None
    text = soup.get_text(" ", strip=True)
    rooms = re.search(r"Кількість кімнат\s*:\s*([1-9])\s*кімнат", text, re.I)
    posted = re.search(r"Опубліковано\s*:?\s+(сьогодні|вчора|\d{1,2}\s+[а-яіїєґ]+\.?(?:\s+20\d{2})?)", text, re.I)
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    # The page title contains the original asking price, before OLX converts it to UAH.
    price = parse_price(title.split(" - Довгострокова", 1)[0].rsplit(":", 1)[-1])
    if not (rooms and posted and price):
        raise SourceCoverageError("OLX listing has missing room, date or price data")
    published = parse_date(posted.group(1), today)
    if not published:
        raise SourceCoverageError("OLX listing has an unreadable publication date")
    heading = soup.find("h1")
    name = heading.get_text(" ", strip=True) if heading else title.split(":", 1)[0]
    location = re.search(r"Місцезнаходження\s*:?\s+Львів\s*,\s*([А-ЯІЇЄҐа-яіїєґ]+)", text, re.I)
    # An ad's description can name districts other than the apartment's actual location.
    district = detect_district(location.group(1)) if location else None
    return Listing("OLX", url, name, int(rooms.group(1)), *price, published,
                   page_photo(soup, url), district)


def olx(session, today, already_seen):
    checked = set()

    def read_page(base, page):
        params = {"search[order]": "created_at:desc", "page": page}
        soup = BeautifulSoup(get(session, base, params=params).text, "html.parser")
        cards = soup.select('[data-cy="l-card"] [data-testid="card-title-link"][href]')
        urls = [urljoin(base, card["href"]).split("?", 1)[0] for card in cards]
        urls = list(dict.fromkeys(url for url in urls if urlsplit(url).netloc in ("www.olx.ua", "olx.ua")))
        if not urls and not empty_catalog(soup):
            raise SourceCoverageError("listing links not found (layout or access changed)")
        # Search results show promotion/update times; verify the date on the detail page.
        yield from scan_details("OLX", urls, already_seen, checked, lambda url: olx_detail(session, url, today))

    pages = [(f"{rooms} rooms, page {page}", base, page)
             for rooms, base in enumerate(OLX_URLS, 1) for page in (1, 2)]
    yield from scan_catalogs(pages, read_page)


def findly_data(soup):
    graph = {}
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(script.get_text())
        except (TypeError, ValueError):
            continue  # An unrelated script must not hide a usable structured record.
        nodes = data if isinstance(data, list) else [data]
        for node in nodes[:]:
            if isinstance(node, dict) and isinstance(node.get("@graph"), list):
                nodes.extend(node["@graph"])
        for node in nodes:
            if isinstance(node, dict):
                kind = node.get("@type")
                for value in kind if isinstance(kind, list) else [kind]:
                    if isinstance(value, str):
                        graph[value] = node
    return graph


def findly_detail(session, url):
    soup = detail_soup(session, url)
    if soup is None:
        return None
    graph = findly_data(soup)
    listing = graph.get("RealEstateListing", {})
    apartment = graph.get("Apartment", {})
    offer = graph.get("Offer", {})
    address = apartment.get("address", {})
    if not isinstance(address, dict) or not address.get("addressLocality") or not offer.get("availability"):
        raise SourceCoverageError("Findly listing has missing locality or availability data")
    if str(address["addressLocality"]).strip().casefold() not in ("львів", "м. львів"):
        return None
    availability = str(offer["availability"]).rsplit("/", 1)[-1]
    if availability in ("OutOfStock", "SoldOut", "Discontinued"):
        return None
    if availability != "InStock":
        raise SourceCoverageError("Findly listing has an unknown availability value")
    rooms = str(apartment.get("numberOfRooms", ""))
    if rooms.isdecimal() and rooms not in ("1", "2"):
        return None
    currency = offer.get("priceCurrency")
    if rooms not in ("1", "2") or currency not in ("UAH", "USD", "EUR"):
        raise SourceCoverageError("Findly listing has invalid room or currency data")
    try:
        amount = float(str(offer["price"]))
        published = datetime.fromisoformat(listing["datePosted"].replace("Z", "+00:00"))
    except (KeyError, TypeError, ValueError, AttributeError):
        raise SourceCoverageError("Findly listing has invalid price or date data") from None
    if not math.isfinite(amount) or amount <= 0:
        raise SourceCoverageError("Findly listing has invalid price data")
    published = (published.astimezone(TZ) if published.tzinfo else published).date()
    properties = apartment.get("additionalProperty")
    properties = properties if isinstance(properties, list) else [properties]
    district = " ".join(str(prop.get("value") or "") for prop in properties
                        if isinstance(prop, dict) and prop.get("propertyID") == "district")
    title = address.get("streetAddress") or listing.get("name") or "Квартира у Львові"
    return Listing("Findly", url, str(title), int(rooms), amount, currency, published,
                   page_photo(soup, url), detect_district(district), findly_origin(soup),
                   address=address.get("streetAddress") if isinstance(address.get("streetAddress"), str) else None)


def findly(session, already_seen):
    checked = set()

    def read_page(base):
        soup = BeautifulSoup(get(session, base).text, "html.parser")
        entries = findly_data(soup).get("ItemList", {}).get("itemListElement")
        if not isinstance(entries, list):
            if empty_catalog(soup):
                return
            raise SourceCoverageError("listing data not found (layout or access changed)")
        urls = []
        for entry in entries:
            item = entry.get("item", {}) if isinstance(entry, dict) else None
            href = (item.get("url") or item.get("@id")) if isinstance(item, dict) else item
            if isinstance(href, str):
                url = urljoin(base, href).split("?", 1)[0].rstrip("/")
                if re.fullmatch(r"https://findly\.com\.ua/properties/\d+", url):
                    urls.append(url)
        if entries and not urls:
            raise SourceCoverageError("catalog includes entries, but no listing links could be read")
        yield from scan_details("Findly", list(dict.fromkeys(urls)), already_seen, checked,
                                lambda url: findly_detail(session, url))

    yield from scan_catalogs([(f"{rooms} rooms", base) for rooms, base in enumerate(FINDLY_URLS, 1)], read_page)


def dim_ria(session, today):
    def read_page(rooms, base):
        soup = BeautifulSoup(get(session, base).text, "html.parser")
        cards = soup.select("section.realty-item")
        if not cards and not empty_catalog(soup):
            raise SourceCoverageError("listing cards not found (layout or access changed)")
        parsed = invalid = unknown_district = 0
        for card in cards:
            anchor = card.select_one('.tit a[href*="/realty-"]')
            price_tag = card.select_one('[data-tm="realty-full-price"]')
            room_tag = card.select_one(".realty-char.first-char")
            room = re.search(r"\b([1-9])\s*кімн", room_tag.get_text(" ", strip=True), re.I) if room_tag else None
            if room and int(room.group(1)) != rooms:
                continue  # Promoted cards can be outside the requested room category.
            if not (anchor and price_tag and room):
                invalid += 1
                continue
            price = parse_price(price_tag.get_text(" ", strip=True))
            parts = list(card.stripped_strings)
            date_text = ""
            for index, part in enumerate(parts):
                if part.lower().startswith(("опубліковано", "вчора", "сьогодні")):
                    date_text = " ".join(parts[index:index + 2]) if part.lower().rstrip(":") == "опубліковано" else part
                    break
            published = parse_date(date_text, today)
            title = anchor.get_text(" ", strip=True)
            url = urljoin(base, anchor["href"]).split("?", 1)[0]
            if not (price and published and urlsplit(url).netloc == "dom.ria.com"):
                invalid += 1
                continue
            areas = " ".join(link.get_text(" ", strip=True) for link in card.select('a[data-level="area"], a[data-level="district"]'))
            district = detect_district(areas)
            parsed += 1
            unknown_district += district is None
            yield Listing("DIM.RIA", url, title, rooms, *price, published, district=district)
        logging.info("DIM.RIA (%d rooms): %d cards, %d parsed, %d unreadable, %d without district",
                     rooms, len(cards), parsed, invalid, unknown_district)
        if cards and not parsed:
            raise SourceCoverageError(f"none of {len(cards)} cards was a readable {rooms}-room listing")
        if invalid:
            raise SourceCoverageError(f"{invalid} of {len(cards)} cards unreadable", partial=True)

    pages = [(f"{rooms} rooms", rooms, base) for rooms, base in enumerate(DIM_RIA_URLS, 1)]
    yield from scan_catalogs(pages, read_page)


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
    match_columns = {row[1] for row in db.execute("PRAGMA table_info(listing_matches)")}
    if "photo_group" not in match_columns:
        db.execute("ALTER TABLE listing_matches ADD COLUMN photo_group TEXT")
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
    db.execute("INSERT OR IGNORE INTO settings VALUES (1, ?, '1,2', ?)",
               (MAX_USD, ",".join(DEFAULT_DISTRICTS)))
    db.execute("""CREATE TABLE IF NOT EXISTS scan_history (
        started_at TEXT NOT NULL, sent_count INTEGER NOT NULL, failures INTEGER NOT NULL)""")


def read_settings(db):
    max_usd, rooms, districts = db.execute(
        "SELECT max_usd, rooms, districts FROM settings WHERE id = 1").fetchone()
    return max_usd, {int(value) for value in rooms.split(",") if value}, set(filter(None, districts.split(",")))


@contextmanager
def scan_db(path, dry_run):
    """A preview can read existing history, but cannot change the on-disk DB."""
    if not dry_run:
        with closing(sqlite3.connect(path)) as db, db:
            yield db
        return
    with closing(sqlite3.connect(":memory:")) as db:
        path = Path(path)
        if path.is_file():
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as stored:
                stored.backup(db)
        yield db


def scan(dry_run=False, seed=False):
    token, chat_id = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not (dry_run or seed) and (not token or not chat_id):
        raise ValueError("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env")
    today = datetime.now(TZ).date()
    started_at = datetime.now(TZ).isoformat()
    session = requests.Session()
    session.headers.update(HEADERS)
    rates = nbu_rates(session)
    with scan_db(DB, dry_run) as db:
        init_db(db)
        db.commit()  # Do not hold an initialization write lock while fetching listings.
        max_usd, selected_rooms, selected_districts = read_settings(db)
        seen = {row[0] for row in db.execute("SELECT key FROM sent")}
        origins = {origin for key in seen if (origin := original_id(key))}
        photos = {}
        for key, origin, group, photo_hash in db.execute(
                "SELECT key, origin, photo_group, photo_hash FROM listing_matches"):
            seen.add(key)
            if origin:
                origins.add(origin)
            if group and photo_hash:
                photos.setdefault(group, []).append(int(photo_hash, 16))
        found = 0
        duplicates = 0
        sources = [("OLX", lambda: olx(session, today, seen)),
                   ("Findly", lambda: findly(session, seen)),
                   ("DIM.RIA", lambda: dim_ria(session, today))]
        failures = unavailable = 0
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
                    same_origin = bool(origin and origin in origins)
                    group = photo_group(item) if not same_origin else None
                    photo = listing_photo(session, item) if not same_origin else None
                    photo_hash = photo_fingerprint(session, photo) if group else None
                    same_photo = photo_hash is not None and any(
                        bin(photo_hash ^ previous_hash).count("1") <= 4
                        for previous_hash in photos.get(group, ()))
                    duplicate = same_origin or same_photo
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
                        db.execute("""INSERT INTO listing_matches
                            (key, origin, rooms, district, photo_hash, photo_group) VALUES (?, ?, ?, ?, ?, ?)""",
                                   (item.key, origin, item.rooms, item.district,
                                    f"{photo_hash:032x}" if photo_hash is not None else None, group))
                        db.commit()
                    seen.add(item.key)
                    if origin:
                        origins.add(origin)
                    if photo_hash is not None:
                        photos.setdefault(group, []).append(photo_hash)
                logging.info("%s: examined %d cards", name, count)
            except DeliveryError:
                raise
            except (requests.RequestException, ValueError) as exc:
                failures += 1
                partial = isinstance(exc, SourceCoverageError) and exc.partial
                unavailable += not partial
                status = SOURCE_PARTIAL if partial else SOURCE_DOWN
                logging.error("%s (%s): %s", name, "partial" if partial else "unavailable", exc)
            else:
                status = SOURCE_OK
            if not (dry_run or seed):
                previous = db.execute("SELECT failed FROM source_status WHERE name = ?", (name,)).fetchone()
                if (previous[0] if previous else SOURCE_OK) != status:
                    state = {SOURCE_OK: "перевірку відновлено", SOURCE_DOWN: "джерело недоступне",
                             SOURCE_PARTIAL: "частину оголошень не вдалося перевірити"}[status]
                    try:
                        send_text(session, token, chat_id, f"{name}: {state}. Деталі в журналі сервісу.")
                    except DeliveryError as exc:
                        logging.error("Could not report %s status: %s", name, exc)
                db.execute("INSERT OR REPLACE INTO source_status VALUES (?, ?)", (name, status))
                db.commit()
        result = "found" if dry_run else "seeded" if seed else "sent"
        logging.info("%d duplicate listings skipped", duplicates)
        logging.info("%d matching listings %s", found, result)
        if not (dry_run or seed):
            db.execute("INSERT INTO scan_history VALUES (?, ?, ?)", (started_at, found, failures))
            db.commit()
        if unavailable == len(sources):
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
