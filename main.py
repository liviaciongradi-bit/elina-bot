#!/usr/bin/env python3
"""
eBay -> Telegram alert bot for Barbie dolls.

Required environment variables (same as before):
    EBAY_CLIENT_ID, EBAY_CLIENT_SECRET, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID

Optional environment variables:
    EBAY_MARKETPLACE   eBay site to search (default EBAY_US)
    SHIP_TO_COUNTRY    e.g. RO -> shipping costs estimated for that country
    DATA_DIR           folder for seen_items_v2.json (default: Railway volume if
                       attached, otherwise the script folder)
    TIMEZONE           for auction end times (default Europe/Bucharest)
    DAILY_CALL_BUDGET  eBay Browse API calls per day to use (default 4500 of 5000)
    MAX_PHOTOS         photos per alert, 1-10 (default 4)
"""

import html
import json
import os
import re
import signal
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

# =========================================================
# SECRETS (from Railway variables, never written in code)
# =========================================================
EBAY_CLIENT_ID = os.environ.get("EBAY_CLIENT_ID", "")
EBAY_CLIENT_SECRET = os.environ.get("EBAY_CLIENT_SECRET", "")
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

# =========================================================
# SETTINGS
# =========================================================
EBAY_MARKETPLACE = os.environ.get("EBAY_MARKETPLACE", "EBAY_US").strip() or "EBAY_US"
SHIP_TO_COUNTRY = os.environ.get("SHIP_TO_COUNTRY", "").strip().upper()
DAILY_CALL_BUDGET = int(os.environ.get("DAILY_CALL_BUDGET", "4500"))  # eBay limit is 5000/day
MAX_PHOTOS = max(1, min(10, int(os.environ.get("MAX_PHOTOS", "4"))))
MIN_CYCLE_SECONDS = 15
RESULTS_PER_CHECK = 50            # newest 50 listings per check
SWEEP_EVERY_SECONDS = 600         # every 10 min: look for relisted items
SWEEP_LOOKBACK_HOURS = 3
WARMUP_ALERT_MINUTES = 15         # on a fresh start, alert only listings newer than this
REQUEST_TIMEOUT = 25
DEFAULT_RATE_LIMIT_SLEEP = 900    # 15 min if eBay answers 429 without Retry-After
MAX_SEND_FAILURES = 3

EBAY_TOKEN_URL = "https://api.ebay.com/identity/v1/oauth2/token"
EBAY_SEARCH_URL = "https://api.ebay.com/buy/browse/v1/item_summary/search"

# One combined eBay search (OR syntax) = 1 API call per check for all dolls.
# eBay limit for q is 100 characters.
COMBINED_QUERY = "barbie (nutcracker, clara, sugarplum, fallon, delia, ashlyn, edeline, dancing, flex, rain)"

try:
    from zoneinfo import ZoneInfo
    LOCAL_TZ = ZoneInfo(os.environ.get("TIMEZONE", "Europe/Bucharest"))
except Exception:  # tzdata missing -> UTC
    LOCAL_TZ = timezone.utc

# =========================================================
# WHAT TO LOOK FOR
# All words are matched on whole words, case-insensitive, punctuation ignored
# ("Dance 'n Flex" == "dance n flex", "Rain & Sun" == "rain sun").
# =========================================================
WATCHES = [
    {
        "key": "clara",
        "emoji": "🩰",
        "label": "Clara – Barbie in the Nutcracker 2001",
        # alert if any of these is in the title
        "targets": ["clara", "sugarplum", "sugar plum", "sugarplum princess", "50792", "50791"],
        # these alone are enough too, unless the title names only another character
        "context": ["nutcracker"],
        "other_names": ["prince eric", "eric", "ken", "mouse king", "drosselmeyer",
                        "major mint", "captain candy", "marie", "kelly", "tommy"],
        # newer dolls / other lines
        "exclude": ["25th", "anniversary", "jjy15", "jlw51", "jlw52", "jlw53", "creations",
                    "signature", "classic ballet", "fantasy tales", "fantasy tale", "netflix",
                    "jlw54", "jlw55", "chelsea", "mini kingdom", "5in", "5 inch", "mini doll", "daisy", "2 pack", "two pack", "flower ballerina",
                    "transforming tutu", "ballerina accessories", "land of sweets", "friendship necklace",
                    "rainbow", "candy cane", "articulated", "sugar plum doll",
                    # 2003 Sugarplum Princess & Marzipan, 2004 Tea Party Clara (other dolls)
                    "b5824", "marzipan", "tea party", "g6279",
                    # 2018 Disney Nutcracker and the Four Realms
                    "four realms", "disney", "frn75", "frn76"],
        "years": [2000, 2001, 2002],   # any other year in the title -> skipped (2003, 2026...)
        # "nutcracker" without Clara/Sugarplum alerts only with 2000-2002 in the title
        "context_needs_year": True,
        # product numbers: alert even if the seller wrote a wrong year
        "strong": ["50792", "50791"],
        "new_in_box_only": False,
        "fallback_queries": ["barbie nutcracker", "barbie clara"],
    },
    {
        "key": "12dp",
        "emoji": "👑",
        "label": "12 Dancing Princesses – Fallon, Delia, Ashlyn, pachetul de 3",
        "targets": ["fallon", "delia", "ashlyn", "edeline", "j8901", "j8902", "j8905", "j8906", "j8907"],
        "context": ["12 dancing", "twelve dancing", "dancing princess", "dancing princesses", "12dp", "12 dp"],
        "other_names": ["genevieve", "blair", "courtney", "hadley", "isla", "janessa", "kathleen",
                        "lacey", "derek", "twyla", "rowena"],
        "exclude": [],
        "years": [2005, 2006, 2007, 2008],
        "strong": ["j8902", "j8905", "j8906", "j8907"],
        "new_in_box_only": False,
        "fallback_queries": ["barbie dancing princesses", "barbie fallon", "barbie delia",
                             "barbie ashlyn", "barbie edeline"],
    },
    {
        "key": "dancenflex",
        "emoji": "💃",
        "label": "Dance 'n Flex Barbie (nouă în cutie)",
        "targets": ["dance n flex", "dance flex", "dance and flex", "dancenflex", "57405"],
        "context": [],
        "other_names": [],
        "exclude": ["christie", "teresa", "kayla", "57406", "57407"],
        "years": [2002, 2003, 2004],
        "strong": ["57405"],
        "new_in_box_only": True,
        "fallback_queries": ["barbie dance flex"],
    },
    {
        "key": "rainorsun",
        "emoji": "🌦",
        "label": "Rain or Sun Barbie (nouă în cutie)",
        "targets": ["rain or sun", "rain n sun", "rain sun", "rain and sun", "rain or shine", "29179"],
        "context": [],
        "other_names": [],
        "exclude": ["color reveal", "colour reveal", "hdn71", "skipper", "sprinkles", "1916"],
        "years": [2000, 2001, 2002],
        "strong": ["29179"],
        "new_in_box_only": True,
        "fallback_queries": ["barbie rain sun"],
    },
]

# never alert (non-doll items)
HARD_EXCLUDE = ["ornament", "ornaments", "keepsake", "hallmark", "snow globe", "snowglobe",
                "happy meal", "mcdonald", "mcdonalds", "mc donalds", "figurine", "tree topper",
                "cake topper", "box only", "empty box", "no doll", "outfit only", "dress only",
                "shoes only", "clothes only", "crown only", "tiara only", "accessories only",
                "accessory only", "reproduction", "repro", "replica", "sewing pattern",
                "keychain", "key chain", "magnet", "enamel pin"]
# skipped unless the title also says doll / NRFB / NIB ... (so "doll + DVD" lots still pass)
SOFT_EXCLUDE = ["dvd", "vhs", "blu ray", "bluray", "cd", "book", "books", "storybook", "game",
                "pc", "video game", "dance mat", "castle", "playset", "vanity", "plush", "puzzle",
                "poster", "sticker", "stickers", "costume", "pajama", "pajamas", "coloring",
                "colouring", "lunch box", "lunchbox", "backpack", "cup", "plate", "party",
                "invitations", "trading card", "cards"]
DOLL_WORDS = ["doll", "dolls", "nrfb", "nib", "mib", "nrfp", "in box", "boxed"]
LOT_WORDS = ["lot", "bundle", "collection", "set of", "job lot"]
PACK_WORDS = ["3 pack", "three pack", "3pk", "3 pk", "set of 3", "trio", "3 dolls",
              "princess edition", "gift set", "giftset", "ballet"]
STRONG_NIB = ["nrfb", "nrfp", "misb", "never removed", "sealed"]
NIB_WORDS = ["nib", "mib", "new in box", "new in package", "unopened", "in original box",
             "in box", "boxed", "mint in box", "brand new", "new"]
NOT_NIB = ["no box", "without box", "loose", "deboxed", "de boxed", "out of box", "oob",
           "nude", "played with", "no packaging", "opened", "box damaged no"]
NEW_CONDITION_IDS = {"1000", "1500", "1750"}

# =========================================================
# STATE
# =========================================================
SESSION = requests.Session()
EBAY_TOKEN = None
EBAY_TOKEN_EXPIRES = 0.0
LAST_ERRORS = {}
SEND_FAILURES = {}
SWEEP_ENABLED = True
LAST_SWEEP = 0.0

SCRIPT_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("DATA_DIR") or os.environ.get("RAILWAY_VOLUME_MOUNT_PATH") or SCRIPT_DIR)
SEEN_FILE = DATA_DIR / "seen_items_v2.json"
OLD_SEEN_FILE = DATA_DIR / "seen_items.json"


class EbayRateLimited(Exception):
    def __init__(self, retry_after):
        super().__init__(f"eBay rate limit (429), retry after {retry_after}s")
        self.retry_after = retry_after


class EbayError(Exception):
    def __init__(self, msg, status=None):
        super().__init__(msg)
        self.status = status


class TelegramError(Exception):
    pass


# =========================================================
# HELPERS
# =========================================================
def log(msg):
    print(f"[{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')} UTC] {mask(str(msg))}", flush=True)


def mask(text):
    for secret in (TELEGRAM_BOT_TOKEN, EBAY_CLIENT_SECRET):
        if secret:
            text = text.replace(secret, "***")
    return text


def norm(text):
    text = (text or "").lower()
    text = re.sub(r"[’'`´]", "", text)          # dance'n -> dancen ; "dance 'n" -> "dance n"
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return f" {text.strip()} "


def has(ntext, phrase):
    return norm(phrase) in ntext


def found(ntext, phrases):
    return [p for p in phrases if has(ntext, p)]


def esc(text):
    return html.escape(str(text or ""), quote=False)


def parse_time(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def money(obj):
    if not obj or obj.get("value") in (None, ""):
        return None
    try:
        value = float(obj["value"])
    except (TypeError, ValueError):
        return None
    text = f"{value:.2f} {obj.get('currency', '')}".strip()
    orig_v, orig_c = obj.get("convertedFromValue"), obj.get("convertedFromCurrency")
    if orig_v and orig_c and orig_c != obj.get("currency"):
        try:
            text = f"{float(orig_v):.2f} {orig_c} (~{text})"
        except (TypeError, ValueError):
            pass
    return text


def human_delta(seconds):
    seconds = int(max(0, seconds))
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        return f"{days}z {hours}h"
    if hours:
        return f"{hours}h {minutes}min"
    return f"{minutes} min"


RO_DAYS = ["lun", "mar", "mie", "joi", "vin", "sâm", "dum"]
RO_MONTHS = ["ian", "feb", "mar", "apr", "mai", "iun", "iul", "aug", "sep", "oct", "nov", "dec"]


def local_time(dt):
    d = dt.astimezone(LOCAL_TZ)
    return f"{RO_DAYS[d.weekday()]} {d.day} {RO_MONTHS[d.month - 1]}, {d:%H:%M}"


def item_key(item):
    legacy = item.get("legacyItemId")
    if legacy:
        return str(legacy)
    item_id = item.get("itemId") or ""
    parts = item_id.split("|")
    return parts[1] if len(parts) >= 2 else item_id


# =========================================================
# SEEN STORAGE
# =========================================================
class SeenStore:
    MAX_ITEMS = 30000
    MAX_AGE_DAYS = 120

    def __init__(self, path):
        self.path = path
        self.items = {}
        self.fresh = True
        self.load()

    def load(self):
        try:
            if self.path.exists():
                data = json.loads(self.path.read_text(encoding="utf-8"))
                self.items = {str(k): float(v) for k, v in data.items()}
                self.fresh = False
            elif OLD_SEEN_FILE.exists():
                old = json.loads(OLD_SEEN_FILE.read_text(encoding="utf-8"))
                now_ts = time.time()
                for raw in old:
                    parts = str(raw).split("|")
                    self.items[parts[1] if len(parts) >= 2 else str(raw)] = now_ts
                self.fresh = False
                log(f"Imported {len(self.items)} ids from old seen_items.json")
        except Exception as e:
            log(f"Could not read seen file ({e}), starting fresh")
            self.items = {}
            self.fresh = True

    def __contains__(self, key):
        return key in self.items

    def add(self, key):
        self.items[key] = time.time()

    def save(self):
        cutoff = time.time() - self.MAX_AGE_DAYS * 86400
        self.items = {k: v for k, v in self.items.items() if v >= cutoff}
        if len(self.items) > self.MAX_ITEMS:
            newest = sorted(self.items.items(), key=lambda kv: kv[1], reverse=True)[: self.MAX_ITEMS]
            self.items = dict(newest)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.items), encoding="utf-8")
            os.replace(tmp, self.path)
        except Exception as e:
            log(f"Could not save seen file: {e}")


# =========================================================
# TELEGRAM
# =========================================================
def tg(method, data=None, files=None):
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{method}"
    last = ""
    for attempt in range(4):
        try:
            r = SESSION.post(url, data=data, files=files, timeout=REQUEST_TIMEOUT + 15)
        except requests.RequestException as e:
            last = mask(str(e))
            time.sleep(3 * (attempt + 1))
            continue
        try:
            body = r.json()
        except ValueError:
            body = {}
        if r.status_code == 200 and body.get("ok"):
            return body
        desc = body.get("description") or r.text[:200]
        if r.status_code == 429:
            wait = int((body.get("parameters") or {}).get("retry_after", 5))
            log(f"Telegram 429, waiting {wait}s")
            time.sleep(wait + 1)
            continue
        if r.status_code >= 500:
            last = f"{r.status_code} {desc}"
            time.sleep(3 * (attempt + 1))
            continue
        raise TelegramError(f"{method} {r.status_code}: {desc}")
    raise TelegramError(f"{method} failed: {last}")


def send_text(text, html_mode=True, preview=False):
    data = {"chat_id": TELEGRAM_CHAT_ID, "text": text[:4096],
            "disable_web_page_preview": "false" if preview else "true"}
    if html_mode:
        data["parse_mode"] = "HTML"
    try:
        return tg("sendMessage", data)
    except TelegramError as e:
        if html_mode and "parse" in str(e).lower():
            return send_text(re.sub(r"<[^>]+>", "", text), html_mode=False, preview=preview)
        raise


def notify_error(key, text, every_seconds=1800):
    now_ts = time.time()
    if now_ts - LAST_ERRORS.get(key, 0) < every_seconds:
        return
    LAST_ERRORS[key] = now_ts
    try:
        send_text(f"⚠️ <b>Eroare bot</b>\n{esc(mask(text))[:900]}")
    except Exception as e:
        log(f"Could not send error message: {e}")


def photo_urls(item):
    urls = []
    main = (item.get("image") or {}).get("imageUrl")
    if main:
        urls.append(main)
    for img in item.get("additionalImages") or []:
        if img.get("imageUrl"):
            urls.append(img["imageUrl"])
    if not urls:
        for img in item.get("thumbnailImages") or []:
            if img.get("imageUrl"):
                urls.append(img["imageUrl"])
    out = []
    for u in urls:
        u = re.sub(r"/s-l\d+\.(jpg|jpeg|png|webp)", r"/s-l1600.\1", u, flags=re.I)
        if u not in out:
            out.append(u)
    return out


def send_alert(caption, photos):
    """Photo album -> single photo -> uploaded photo -> text. Never relies on link previews."""
    base = {"chat_id": TELEGRAM_CHAT_ID}
    if len(photos) >= 2 and MAX_PHOTOS >= 2:
        media = [{"type": "photo", "media": u} for u in photos[:MAX_PHOTOS]]
        media[0].update({"caption": caption, "parse_mode": "HTML"})
        try:
            return tg("sendMediaGroup", {**base, "media": json.dumps(media)})
        except TelegramError as e:
            log(f"Album failed ({e}), trying single photo")
    if photos:
        try:
            return tg("sendPhoto", {**base, "photo": photos[0], "caption": caption, "parse_mode": "HTML"})
        except TelegramError as e:
            log(f"Photo by URL failed ({e}), uploading it")
        try:
            r = SESSION.get(photos[0], timeout=REQUEST_TIMEOUT)
            if r.status_code == 200 and r.content:
                return tg("sendPhoto", {**base, "caption": caption, "parse_mode": "HTML"},
                          files={"photo": ("photo.jpg", r.content)})
        except (requests.RequestException, TelegramError) as e:
            log(f"Photo upload failed ({e}), sending text")
    return send_text(caption, preview=True)


# =========================================================
# EBAY
# =========================================================
def get_ebay_token(force=False):
    global EBAY_TOKEN, EBAY_TOKEN_EXPIRES
    if EBAY_TOKEN and not force and time.time() < EBAY_TOKEN_EXPIRES:
        return EBAY_TOKEN
    r = SESSION.post(
        EBAY_TOKEN_URL,
        data={"grant_type": "client_credentials", "scope": "https://api.ebay.com/oauth/api_scope"},
        auth=(EBAY_CLIENT_ID, EBAY_CLIENT_SECRET),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        timeout=REQUEST_TIMEOUT,
    )
    if r.status_code != 200:
        raise EbayError(f"eBay token error {r.status_code}: {r.text[:300]}", r.status_code)
    data = r.json()
    EBAY_TOKEN = data["access_token"]
    EBAY_TOKEN_EXPIRES = time.time() + int(data.get("expires_in", 7200)) - 300
    log("New eBay token")
    return EBAY_TOKEN


def search_ebay(query, limit=RESULTS_PER_CHECK, extra_filter=None):
    """Returns (items, total). Raises EbayRateLimited / EbayError."""
    filters = ["buyingOptions:{AUCTION|FIXED_PRICE}"]
    if extra_filter:
        filters.append(extra_filter)
    params = {"q": query, "limit": str(limit), "sort": "newlyListed", "filter": ",".join(filters)}
    for attempt in range(2):
        headers = {"Authorization": f"Bearer {get_ebay_token(force=attempt > 0)}",
                   "X-EBAY-C-MARKETPLACE-ID": EBAY_MARKETPLACE}
        if SHIP_TO_COUNTRY:
            headers["X-EBAY-C-ENDUSERCTX"] = f"contextualLocation=country%3D{SHIP_TO_COUNTRY}"
        r = SESSION.get(EBAY_SEARCH_URL, headers=headers, params=params, timeout=REQUEST_TIMEOUT)
        if r.status_code == 401 and attempt == 0:
            log("eBay 401 -> refreshing token")
            continue
        if r.status_code == 429:
            try:
                retry = int(r.headers.get("Retry-After", DEFAULT_RATE_LIMIT_SLEEP))
            except ValueError:
                retry = DEFAULT_RATE_LIMIT_SLEEP
            raise EbayRateLimited(max(60, retry))
        if r.status_code != 200:
            raise EbayError(f"eBay search error {r.status_code} for '{query}': {r.text[:300]}", r.status_code)
        data = r.json()
        return data.get("itemSummaries") or [], int(data.get("total") or 0)
    raise EbayError("eBay search failed after token refresh")


EBAY_ITEM_URL = "https://api.ebay.com/buy/browse/v1/item/"


def get_item_aspects(item):
    """Item specifics (e.g. Doll Eye Color, Country of Origin). 1 extra API call, only for Clara alerts."""
    item_id = item.get("itemId")
    if not item_id:
        return {}
    headers = {"Authorization": f"Bearer {get_ebay_token()}", "X-EBAY-C-MARKETPLACE-ID": EBAY_MARKETPLACE}
    r = SESSION.get(EBAY_ITEM_URL + requests.utils.quote(item_id, safe=""), headers=headers, timeout=REQUEST_TIMEOUT)
    if r.status_code != 200:
        log(f"getItem {r.status_code} for {item_id}")
        return {}
    out = {}
    for a in r.json().get("localizedAspects") or []:
        if a.get("name") and a.get("value"):
            out[a["name"].strip().lower()] = str(a["value"]).strip()
    return out


def cached_aspects(item):
    if "_aspects" not in item:
        try:
            item["_aspects"] = get_item_aspects(item)
        except Exception as e:
            log(f"getItem failed: {e}")
            item["_aspects"] = {}
    return item["_aspects"]


# Clara: proof that it is the 2001 doll (not Four Realms 2018 / Netflix 2026 / cheap new ones)
CLARA_PROOF = ["50792", "50791", "52690", "sugarplum princess", "sugar plum princess", "vintage",
               "blue eyes", "blue eyed", "blue eye", "blueeyed", "green eyes", "green eyed"]
CLARA_MIN_PRICE_NO_PROOF = float(os.environ.get("CLARA_MIN_PRICE_NO_PROOF", "0"))
YEAR_ASPECTS = ["release year", "year manufactured", "year of manufacture", "year", "time period manufactured"]


def item_price_value(item):
    for k in ("currentBidPrice", "price"):
        try:
            return float((item.get(k) or {}).get("value"))
        except (TypeError, ValueError):
            continue
    return None


def clara_gate(item, t, watch):
    """Returns (ok, reason). Uses item specifics (year) + title proof + price for unproven listings."""
    years_ok = set(watch["years"])
    title_years = {int(y) for y in re.findall(r"\b(19\d{2}|20\d{2})\b", t)}
    aspects = cached_aspects(item)
    asp_years = set()
    for k in YEAR_ASPECTS:
        asp_years |= {int(y) for y in re.findall(r"\b(19\d{2}|20\d{2})\b", aspects.get(k, ""))}
    codes = found(t, ["50792", "50791", "52690"])
    if asp_years and not asp_years & years_ok and not codes:
        return False, f"eBay specifics year {sorted(asp_years)}"
    if not codes and not title_years & years_ok:
        # new dolls (2026 JLW51 Clara Ballerina, 2025 JJY15, 2018 FRN7x): codes / UPC / articulated
        all_values = " ".join(aspects.values()).lower()
        if re.search(r"\b(j[a-z]{2}\d{2}|frn\d{2}|h[a-z]{2}\d{2})\b", all_values):
            return False, "eBay specifics: new model number"
        upc = re.sub(r"\D", "", aspects.get("upc", "") + " " + aspects.get("ean", ""))
        if upc.startswith(("194735", "0194735", "887961", "0887961")):
            return False, "eBay specifics: new UPC"
        if "articulated" in aspects.get("features", "").lower():
            return False, "eBay specifics: articulated (new doll)"
        if aspects.get("vintage", "").lower() == "no":
            return False, "eBay specifics: Vintage = No"
        size = re.search(r"(\d+(?:\.\d+)?)", aspects.get("doll size", ""))
        if size and float(size.group(1)) < 10:
            return False, "eBay specifics: small doll"
        new_words = found(t, ["clara ballerina", "ballerina doll", "surprise tutu", "tutu transformation",
                              "transformation", "posable", "articulated"])
        if new_words:
            return False, f"new-line words ({new_words[0]})"
    if title_years & years_ok or asp_years & years_ok or found(t, CLARA_PROOF):
        item["_clara_proof"] = True
        return True, "proof"
    price = item_price_value(item)
    if price is not None and price < CLARA_MIN_PRICE_NO_PROOF:
        return False, f"no year/proof and price {price:.0f} < {CLARA_MIN_PRICE_NO_PROOF:.0f}"
    return True, "no proof, price ok"


BLUE_EYE_WORDS = ["blue eyes", "blue eyed", "blue eye", "blueeyed", "ojos azules", "blaue augen", "yeux bleus"]


def clara_eyes(item, t):
    """Returns (is_blue_in_title, lines)."""
    lines = []
    blue_title = bool(found(t, BLUE_EYE_WORDS))
    if blue_title:
        lines.append("💙 <b>CLARA CU OCHI ALBAȘTRI</b> – scrie în titlu")
    elif found(t, ["green eyes", "green eyed"]):
        lines.append("💚 Titlul spune ochi verzi")
    aspects = cached_aspects(item)
    eye = aspects.get("doll eye color") or aspects.get("eye color")
    origin = aspects.get("country/region of manufacture") or aspects.get("country of origin") or ""
    if (found(t, ["indonesia"]) or "indonesia" in origin.lower()) and item.get("_clara_proof"):
        lines.append("🇮🇩 Made in Indonesia – la Clara 2001, singura țară cu varianta cu ochi albaștri")
    elif origin:
        lines.append(f"🏭 Fabricată în: {esc(origin)}")
    if eye and not blue_title:
        lines.append(f"👁 La detalii eBay: ochi {esc(eye)} (des completat automat, verifică în poze)")
    if not blue_title:
        lines.append("👀 Verifică ochii în poze (albaștri = varianta rară)")
    return blue_title, lines


# =========================================================
# MATCHING
# =========================================================
def is_new_in_box(item, t):
    if found(t, STRONG_NIB):
        return True
    if found(t, NOT_NIB):
        return False
    if str(item.get("conditionId", "")) in NEW_CONDITION_IDS:
        return True
    return bool(found(t, NIB_WORDS))


def classify(item):
    """Returns (watch, details) to alert, or (None, reason) to skip."""
    title = item.get("title", "")
    t = norm(title)

    if found(t, HARD_EXCLUDE):
        return None, f"non-doll ({found(t, HARD_EXCLUDE)[0]})"
    soft = found(t, SOFT_EXCLUDE)
    if soft and not found(t, DOLL_WORDS):
        return None, f"non-doll ({soft[0]})"

    years_in_title = {int(y) for y in re.findall(r"\b(19\d{2}|20[0-4]\d)\b", t)}

    for w in WATCHES:
        targets = found(t, w["targets"])
        context = found(t, w["context"])
        if not targets and not context:
            continue
        bad = found(t, w["exclude"])
        if bad:
            return None, f"{w['key']}: excluded ({bad[0]})"
        if not targets and found(t, w["other_names"]) and not found(t, LOT_WORDS):
            return None, f"{w['key']}: other character ({found(t, w['other_names'])[0]})"
        if not targets and w.get("context_needs_year") and not years_in_title & set(w["years"]):
            return None, f"{w['key']}: only '{context[0]}' and no {w['years'][0]}-{w['years'][-1]} year"
        if years_in_title and not years_in_title & set(w["years"]) and not found(t, w.get("strong", [])):
            return None, f"{w['key']}: other year {sorted(years_in_title)}"
        if w["new_in_box_only"] and not is_new_in_box(item, t):
            return None, f"{w['key']}: not new in box"
        return w, {"targets": targets}
    return None, "no doll matched"


def extra_lines(watch, details, t):
    lines = []
    if watch["key"] == "12dp":
        names = sorted({n.capitalize() for n in details["targets"] if not n.startswith("j")})
        if names:
            lines.append(f"🔎 Găsit: {', '.join(names)}")
        trio = {"delia", "fallon", "edeline"} & {n.lower() for n in names}
        if len(trio) >= 2 or (found(t, PACK_WORDS) and trio):
            lines.append("📦 <b>Posibil PACHETUL DE 3 (Delia, Edeline, Fallon)</b> – verifică coroanele în poze")
        if "Ashlyn" in names:
            lines.append("👀 Ashlyn: verifică în poze dacă e varianta cu ten deschis")
        if not names:
            lines.append("🔎 Anunț 12DP fără nume – verifică pozele")
    return lines


def build_caption(item, watch, details):
    t = norm(item.get("title", ""))
    options = item.get("buyingOptions") or []
    now_dt = datetime.now(timezone.utc)
    lines = [f"{watch['emoji']} <b>{esc(watch['label'])}</b>"]

    if "AUCTION" in options:
        bid = money(item.get("currentBidPrice")) or money(item.get("price")) or "?"
        bids = item.get("bidCount", 0) or 0
        line = f"🔨 <b>LICITAȚIE (BID)</b> · {esc(bid)} · {bids} oferte"
        end = parse_time(item.get("itemEndDate"))
        if end:
            line += f"\n⏳ Se termină în {human_delta((end - now_dt).total_seconds())} ({local_time(end)})"
        if "FIXED_PRICE" in options and money(item.get("price")):
            line += f"\n🛒 sau Buy It Now: {esc(money(item.get('price')))}"
        lines.append(line)
    else:
        line = f"🛒 <b>BUY IT NOW</b> · {esc(money(item.get('price')) or '?')}"
        if "BEST_OFFER" in options:
            line += " · acceptă ofertă"
        lines.append(line)

    lines.append(f"<b>{esc(item.get('title', ''))}</b>")
    lines.extend(extra_lines(watch, details, t))
    if watch["key"] == "clara":
        if not item.get("_clara_proof"):
            lines.append("❓ Titlul nu spune anul (2001) – verifică dacă e Clara din 2001")
        blue, eye_lines = clara_eyes(item, t)
        if blue:
            lines.insert(0, eye_lines.pop(0))
        lines.extend(eye_lines)

    ship = (item.get("shippingOptions") or [{}])[0]
    ship_cost = money(ship.get("shippingCost"))
    if ship_cost and ship_cost.startswith("0.00"):
        ship_cost = "gratuit"
    country = (item.get("itemLocation") or {}).get("country", "")
    lines.append(f"📮 Transport: {esc(ship_cost or 'vezi anunțul')}" + (f" · din {esc(country)}" if country else ""))

    seller = item.get("seller") or {}
    cond = item.get("condition") or ""
    seller_txt = esc(seller.get("username", ""))
    if seller.get("feedbackPercentage"):
        seller_txt += f" ({esc(seller['feedbackPercentage'])}%, {esc(seller.get('feedbackScore', 0))})"
    lines.append(f"🏷 {esc(cond)}" + (f" · vânzător {seller_txt}" if seller_txt else ""))

    created = parse_time(item.get("itemCreationDate"))
    origin = parse_time(item.get("itemOriginDate"))
    if created:
        when = f"🕒 Pus pe eBay acum {human_delta((now_dt - created).total_seconds())}"
        if origin and (created - origin).total_seconds() > 6 * 3600:
            when += f" · 🔁 relistat (prima dată {local_time(origin)})"
        lines.append(when)

    link = (item.get("itemWebUrl") or "").split("?")[0] or f"https://www.ebay.com/itm/{item_key(item)}"
    lines.append(f'👉 <a href="{esc(link)}">Deschide pe eBay</a>')
    return "\n".join(lines)[:1024]


# =========================================================
# MAIN LOGIC
# =========================================================
def handle_items(items, seen, alert_cutoff=None, stats=None):
    """alert_cutoff: if set (warm-up), only items created after it are alerted."""
    sent = 0
    for item in items:
        key = item_key(item)
        if not key or key in seen:
            continue
        watch, details = classify(item)
        if watch is None:
            seen.add(key)
            log(f"skip {key}: {details} | {item.get('title', '')[:70]}")
            continue
        if alert_cutoff is not None:
            created = parse_time(item.get("itemCreationDate"))
            if not created or created < alert_cutoff:
                seen.add(key)
                continue
        if watch["key"] == "clara":
            ok, why = clara_gate(item, norm(item.get("title", "")), watch)
            if not ok:
                seen.add(key)
                log(f"skip {key}: clara: {why} | {item.get('title', '')[:70]}")
                continue
        try:
            caption = build_caption(item, watch, details)
            send_alert(caption, photo_urls(item))
            if watch["key"] == "clara" and "CLARA CU OCHI ALBAȘTRI" in caption:
                try:
                    send_text("💙💙 <b>Atenție: Clara cu ochi albaștri!</b> Uită-te la alerta de mai sus.")
                except Exception as e:
                    log(f"Blue-eyes extra message failed: {e}")
            seen.add(key)
            seen.save()
            sent += 1
            log(f"ALERT {watch['key']} {key}: {item.get('title', '')[:70]}")
            time.sleep(1.2)
        except Exception as e:
            SEND_FAILURES[key] = SEND_FAILURES.get(key, 0) + 1
            log(f"Alert failed for {key} ({SEND_FAILURES[key]}x): {e}")
            if SEND_FAILURES[key] >= MAX_SEND_FAILURES:
                seen.add(key)
            notify_error("telegram", f"Nu am putut trimite alerta: {e}")
    if stats is not None:
        stats["sent"] = stats.get("sent", 0) + sent
    return sent


def choose_queries():
    """Check the combined OR search works; otherwise use simple searches."""
    try:
        items, total = search_ebay(COMBINED_QUERY, limit=1)
        if total > 0:
            log(f"Combined search OK, {total} active listings")
            return [COMBINED_QUERY], total
        log("Combined search returned 0 -> using separate searches")
    except EbayRateLimited:
        raise
    except EbayError as e:
        log(f"Combined search failed ({e}) -> using separate searches")
    queries = [q for w in WATCHES for q in w["fallback_queries"]]
    return queries, None


def cycle_seconds(queries):
    sweep_calls = (86400 / SWEEP_EVERY_SECONDS) * len(queries) if SWEEP_ENABLED else 0
    per_day = max(500, DAILY_CALL_BUDGET - sweep_calls)
    return max(MIN_CYCLE_SECONDS, 86400 * len(queries) / per_day)


def run_cycle(queries, seen, alert_cutoff=None):
    sent = 0
    for q in queries:
        items, _ = search_ebay(q)
        sent += handle_items(items, seen, alert_cutoff)
    seen.save()
    return sent


def run_sweep(queries, seen, alert_cutoff=None):
    """Relisted items keep their old date and are not at the top of 'newly listed'."""
    global SWEEP_ENABLED, LAST_SWEEP
    LAST_SWEEP = time.time()
    if not SWEEP_ENABLED:
        return 0
    since = (datetime.now(timezone.utc) - timedelta(hours=SWEEP_LOOKBACK_HOURS)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    sent = 0
    for q in queries:
        try:
            items, _ = search_ebay(q, limit=200, extra_filter=f"itemStartDate:[{since}]")
        except EbayError as e:
            if e.status == 400:
                SWEEP_ENABLED = False
                log(f"Relist sweep disabled ({e})")
                return sent
            raise
        sent += handle_items(items, seen, alert_cutoff)
    seen.save()
    return sent


def startup_message(queries, total, interval):
    lines = ["✅ <b>Bot pornit – versiunea nouă</b>", "Urmăresc (licitații + Buy It Now, orice preț):"]
    for w in WATCHES:
        lines.append(f"{w['emoji']} {esc(w['label'])}")
    lines.append("Fără ornamente, globuri, DVD-uri, cărți și păpușile noi din 2026.")
    lines.append(f"Verific eBay la ~{int(round(interval))} secunde.")
    if total is not None:
        lines.append(f"Anunțuri active acum în căutare: {total}")
    else:
        lines.append(f"Căutări separate: {len(queries)}")
    if not (os.environ.get("DATA_DIR") or os.environ.get("RAILWAY_VOLUME_MOUNT_PATH")):
        lines.append("ℹ️ Fără Volume pe Railway: după fiecare redeploy reiau lista în liniște (fără spam).")
    return "\n".join(lines)


def _sigterm(signum, frame):
    log("SIGTERM received, stopping")
    sys.exit(0)


def main():
    missing = [n for n in ("EBAY_CLIENT_ID", "EBAY_CLIENT_SECRET", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID")
               if not os.environ.get(n)]
    if missing:
        log(f"Missing environment variables: {', '.join(missing)}")
        sys.exit(1)
    signal.signal(signal.SIGTERM, _sigterm)

    seen = SeenStore(SEEN_FILE)
    log(f"Seen file: {SEEN_FILE} ({len(seen.items)} ids, fresh={seen.fresh})")

    while True:
        try:
            queries, total = choose_queries()
            break
        except Exception as e:
            log(f"Startup error: {e}")
            notify_error("startup", str(e))
            time.sleep(60)

    interval = cycle_seconds(queries)
    try:
        send_text(startup_message(queries, total, interval))
    except Exception as e:
        log(f"Could not send start message: {e}")

    if seen.fresh:
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=WARMUP_ALERT_MINUTES)
        log("Fresh start: marking current listings as seen (alerting only the last minutes)")
        while True:
            try:
                run_cycle(queries, seen, alert_cutoff=cutoff)
                run_sweep(queries, seen, alert_cutoff=cutoff)
                seen.fresh = False
                seen.save()
                break
            except EbayRateLimited as e:
                time.sleep(e.retry_after)
            except Exception as e:
                log(f"Warm-up error: {e}")
                time.sleep(60)

    log(f"Running: {len(queries)} search(es) every {interval:.0f}s")
    while True:
        started = time.time()
        try:
            run_cycle(queries, seen)
            if time.time() - LAST_SWEEP >= SWEEP_EVERY_SECONDS:
                run_sweep(queries, seen)
        except EbayRateLimited as e:
            log(str(e))
            notify_error("429", f"eBay a limitat temporar căutările (429). Reiau în {e.retry_after // 60} min.")
            time.sleep(e.retry_after)
            continue
        except EbayError as e:
            log(str(e))
            notify_error(f"ebay{e.status}", str(e))
            time.sleep(60)
            continue
        except requests.RequestException as e:
            log(f"Network error: {e}")
            time.sleep(30)
            continue
        except Exception as e:
            log(f"Unexpected error: {e!r}")
            notify_error("other", repr(e))
            time.sleep(60)
            continue
        time.sleep(max(1, interval - (time.time() - started)))


if __name__ == "__main__":
    main()
