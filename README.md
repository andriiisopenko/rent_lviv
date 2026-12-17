# Lviv rent alerts

Checks long-term one- and two-room apartment rentals in Lviv at **09:00, 12:00, 16:00 and 22:00 Europe/Kyiv**, or immediately when the authorized chat sends `/check` or taps **Scan now**. Sends listings dated **November 1, 2026 or later** and priced at **no more than USD 800 per month by default** to a private Telegram chat. A new database starts with Halytskyi, Zaliznychnyi and Frankivskyi districts. Existing filter settings are not reset by an update. The maximum price, room count and districts can be changed in the bot. Each new listing is sent with its main photo and the listing link when the photo is available; otherwise it is sent as text. UAH/EUR prices are converted with the current NBU rate. Previously sent listing URLs, listing details, scan summaries, source failure status, filters, favorites, and the last processed Telegram update are saved in `seen.sqlite3` beside `bot.py`. Photo files are not saved there.

The bot reads public search pages from OLX, Findly and DIM.RIA. Findly publication dates come from the listing detail pages. The code skips entries whose price, room count or date cannot be determined. A current listing page does not guarantee that the apartment remains available: confirm with the advertiser.

The bot checks the first two search result pages per room count on OLX and the first page per room count on Findly and DIM.RIA. It skips previously seen URLs and matches Findly cards to original OLX and DIM.RIA listings using their listing IDs. Exact ID matches are skipped before requesting photos. Similar photos are only used when the district, room count, explicit street, building and apartment number, and asking price also match. Old bare photo hashes no longer suppress matches, but existing listing IDs are preserved. Cross-posts without strong matching evidence can still appear separately.

## Local verification

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m unittest discover -s tests
```

The tests use synthetic listings and temporary SQLite databases, not a real Telegram chat.

## EC2 setup (Amazon Linux 2023)

```bash
sudo dnf install -y python3 python3-pip git
git clone https://github.com/andriiisopenko/rent_lviv.git
cd rent_lviv
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
chmod 600 .env
nano .env
```

Set `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` in `.env`. Open your bot in Telegram and send it `/start`. To find your numeric chat ID without putting the token in your shell history:

```bash
.venv/bin/python - <<'PY'
from pathlib import Path
import requests
token = next(line.split('=', 1)[1].strip() for line in Path('.env').read_text().splitlines() if line.startswith('TELEGRAM_BOT_TOKEN='))
data = requests.get(f'https://api.telegram.org/bot{token}/getUpdates', timeout=20).json()
for update in data['result']:
    print(update['message']['chat']['id'])
PY
```

Preview matches, then optionally mark the current matches as seen without sending them:

```bash
set -a; . ./.env; set +a
.venv/bin/python bot.py --dry-run
.venv/bin/python bot.py --seed
.venv/bin/python bot.py
```

Run `--seed` once before enabling the timer if you only want alerts for listings found later. It saves currently matching listings to `seen.sqlite3` without sending them. Skip `--seed` if you want the first real run to send all matching listings on the monitored result pages, including those dated from November 1. `--dry-run` prints matches against a read-only copy of the existing database. It will not create or migrate the on-disk database, send alerts, or mark any listing as seen. Keep `seen.sqlite3` on the EC2 instance across deployments; use `--seed` again after adding a new source if you want to skip that source's current listings.

On normal runs, each source is recorded as healthy, partially checked, or unavailable. A broken search segment does not discard matches found in other readable segments. The bot sends a notice when a source changes state, not on every repeated failure. Parser coverage details and Telegram delivery errors appear in the service logs. A failed Telegram delivery stops the run so that unsent listings can be retried on the next run. Telegram rate limits are retried using `retry_after` when the wait is at most 60 seconds; temporary server and connection errors are retried up to three times. These alerts detect request or page parsing failures; they cannot guarantee that every search result was captured.

Install the timer and the command listener from the cloned repository directory:

```bash
sed -e "s|REPLACE_WITH_EC2_USER|$USER|g" -e "s|REPLACE_WITH_ABSOLUTE_REPO_PATH|$PWD|g" rent-bot.service | sudo tee /etc/systemd/system/rent-bot.service >/dev/null
sed -e "s|REPLACE_WITH_EC2_USER|$USER|g" -e "s|REPLACE_WITH_ABSOLUTE_REPO_PATH|$PWD|g" rent-bot-listener.service | sudo tee /etc/systemd/system/rent-bot-listener.service >/dev/null
sudo cp rent-bot.timer /etc/systemd/system/rent-bot.timer
sudo systemctl daemon-reload
sudo systemctl enable --now rent-bot.timer
sudo systemctl enable --now rent-bot-listener.service
systemctl list-timers rent-bot.timer
systemctl status rent-bot-listener.service
```

Send `/start` to the bot to display the persistent keyboard. **Scan now** (`/check`) sends new listings and a count. **Today** (`/today`) shows the actual number of listings sent today in Europe/Kyiv, newest first, with links, districts and send times in batches of ten. It distinguishes no completed scan from a day with incomplete coverage. **Source status** (`/status`) shows the last recorded health of each source and the time of the last scan. **Filters** (`/filters`) lets you change the maximum price (100–5000 USD), choose one or both room counts and select districts; no selected districts means all of Lviv. When districts are selected, listings whose district cannot be determined are excluded. Changes save immediately and apply to the next scan. **Мій пошук** restores the preset of USD 800, one or two rooms, and the three default districts. **Favorites** (`/favorites`) shows saved apartments; tap the button below a new listing to save or remove it. Existing records from before these updates have no saved titles or favorite buttons and are reported separately; new scans save listing details. Other chats are ignored. The listener uses Telegram long polling: keep only one instance running for this bot token, and do not set a webhook for the same bot. Scheduled and manual scans share a file lock, so they cannot send the same listing concurrently. `Persistent=true` can trigger a catch-up run when the timer starts after a missed scheduled time. For logs and manual execution:

```bash
sudo journalctl -u rent-bot.service -n 100 --no-pager
sudo journalctl -u rent-bot-listener.service -n 100 --no-pager
sudo systemctl start rent-bot.service
```

Keep `.env`, `seen.sqlite3`, `seen.lock`, `.venv/` and logs out of the public repository. They are covered by `.gitignore`; never commit a token or API key. If a secret was committed before `.gitignore` was added, rotate it: ignoring the file does not remove it from Git history.
