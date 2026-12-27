#!/usr/bin/env python3
"""
متتبع أسعار أمازون السعودية مع تنبيهات تيليجرام / واتساب.

- يقارن السعر الحالي بأعلى سعر سُجّل خلال آخر 30 يوماً.
- لا يكرر تنبيه المنتج نفسه إلا إذا انخفض سعره أكثر من آخر تنبيه.
- يرسل صورة المنتج مع التنبيه على تيليجرام.
- يدخل في "فترة راحة" ساعتين إذا حجبت أمازون الطلبات.
"""
import argparse
import json
import os
import random
import re
import sqlite3
import sys
import time
from datetime import datetime, timedelta

import requests
from bs4 import BeautifulSoup

# ----------------------------- الإعدادات -----------------------------
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
CALLMEBOT_PHONE = os.getenv("CALLMEBOT_PHONE", "")
CALLMEBOT_APIKEY = os.getenv("CALLMEBOT_APIKEY", "")

DB_PATH = os.getenv("TRACKER_DB", "prices.db")
HISTORY_DAYS = 30          # المقارنة بأعلى سعر خلال هذه المدة
COOLDOWN_HOURS = 2         # فترة الراحة بعد حجب أمازون
COOLDOWN_FILE = "cooldown.txt"
LOCK_FILE = "run.lock"
LOCK_MAX_AGE_MIN = 90

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
    "Accept-Language": "ar-SA,ar;q=0.9,en;q=0.8",
}
SESSION = requests.Session()
SESSION.headers.update({
    **HEADERS,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Encoding": "gzip, deflate",
    "Upgrade-Insecure-Requests": "1",
})
# ---------------------------------------------------------------------

ASIN_RE = re.compile(r"/(?:dp|gp/product)/([A-Z0-9]{10})")
ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩٫٬", "0123456789.,")


# ------------------------------ القاعدة ------------------------------
def db_connect():
    con = sqlite3.connect(DB_PATH)
    con.executescript("""
    CREATE TABLE IF NOT EXISTS products(
        asin TEXT PRIMARY KEY, name TEXT, url TEXT,
        last_price REAL, last_checked TEXT, fail_count INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS prices(asin TEXT, price REAL, ts TEXT);
    CREATE INDEX IF NOT EXISTS idx_prices_asin ON prices(asin);
    """)
    # ترقية القاعدة القديمة بأعمدة جديدة
    cols = {r[1] for r in con.execute("PRAGMA table_info(products)")}
    for col, typ in (("image", "TEXT"), ("last_alert_price", "REAL")):
        if col not in cols:
            con.execute(f"ALTER TABLE products ADD COLUMN {col} {typ}")
    con.commit()
    return con


def extract_asin(url):
    m = ASIN_RE.search(url)
    return m.group(1) if m else None


def resolve_short_link(url):
    try:
        r = requests.get(url, headers=HEADERS, timeout=20, allow_redirects=True)
        return extract_asin(r.url)
    except requests.RequestException:
        return None


def load_products(con, path):
    with open(path, encoding="utf-8-sig") as f:
        items = json.load(f)
    known = {r[0] for r in con.execute("SELECT url FROM products")}
    added = skipped = 0
    for it in items:
        url = it["url"]
        if url in known:
            continue
        asin = extract_asin(url)
        if not asin and "amzn.eu" in url:
            asin = resolve_short_link(url)
            time.sleep(1)
        if not asin:
            skipped += 1
            continue
        cur = con.execute(
            "INSERT OR IGNORE INTO products(asin,name,url) VALUES(?,?,?)",
            (asin, it.get("name", asin), url))
        added += cur.rowcount
    con.commit()
    print(f"تم استيراد {added} منتج جديد، وتخطي {skipped} رابط غير صالح.")


# ------------------------------ قراءة الصفحة ------------------------------
def parse_price(text):
    text = text.translate(ARABIC_DIGITS)
    m = re.search(r"\d[\d,]*(?:\.\d+)?", text)
    if not m:
        return None
    try:
        return float(m.group(0).replace(",", ""))
    except ValueError:
        return None


PRICE_SELECTORS = [
    "#corePrice_feature_div span.a-price span.a-offscreen",
    "#corePriceDisplay_desktop_feature_div span.a-price span.a-offscreen",
    "#apex_desktop span.a-price span.a-offscreen",
    "span.priceToPay span.a-offscreen",
    "#priceblock_dealprice",
    "#priceblock_ourprice",
    "span.a-price span.a-offscreen",
]


def extract_image(soup):
    img = soup.select_one("#landingImage") or soup.select_one("#imgBlkFront")
    if img:
        for attr in ("data-old-hires", "src"):
            v = img.get(attr) or ""
            if v.startswith("http"):
                return v
    og = soup.select_one('meta[property="og:image"]')
    if og and (og.get("content") or "").startswith("http"):
        return og["content"]
    return None


def parse_page(html):
    """يعيد (السعر, رابط الصورة) من صفحة المنتج."""
    soup = BeautifulSoup(html, "html.parser")
    price = None
    for sel in PRICE_SELECTORS:
        el = soup.select_one(sel)
        if el:
            price = parse_price(el.get_text())
            if price:
                break
    return price, extract_image(soup)


class Blocked(Exception):
    pass


def fetch_page(asin):
    r = SESSION.get(f"https://www.amazon.sa/dp/{asin}", timeout=25)
    body = r.text
    if r.status_code in (429, 503) or "captcha" in body.lower() \
            or "api-services-support@amazon.com" in body:
        raise Blocked(f"HTTP {r.status_code}")
    if r.status_code == 404:
        return None, None
    return parse_page(body)


# ------------------------- فترة الراحة والقفل -------------------------
def in_cooldown():
    if os.path.exists(COOLDOWN_FILE):
        try:
            until = datetime.fromisoformat(open(COOLDOWN_FILE).read().strip())
            if datetime.now() < until:
                print(f"في فترة راحة بعد حجب أمازون حتى {until:%Y-%m-%d %H:%M}.")
                return True
        except ValueError:
            pass
    return False


def start_cooldown():
    until = datetime.now() + timedelta(hours=COOLDOWN_HOURS)
    open(COOLDOWN_FILE, "w").write(until.isoformat(timespec="seconds"))


def acquire_lock():
    if os.path.exists(LOCK_FILE) and \
            time.time() - os.path.getmtime(LOCK_FILE) < LOCK_MAX_AGE_MIN * 60:
        print("نسخة أخرى تعمل الآن؛ تخطيت هذا التشغيل.")
        return False
    open(LOCK_FILE, "w").write(str(os.getpid()))
    return True


def release_lock():
    try:
        os.remove(LOCK_FILE)
    except OSError:
        pass


# ----------------------------- التنبيهات -----------------------------
def get_chat_id():
    global TELEGRAM_CHAT_ID
    if TELEGRAM_CHAT_ID:
        return TELEGRAM_CHAT_ID
    cache = "chat_id.txt"
    if os.path.exists(cache):
        TELEGRAM_CHAT_ID = open(cache).read().strip()
        return TELEGRAM_CHAT_ID
    try:
        data = requests.get(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getUpdates", timeout=20).json()
        for upd in reversed(data.get("result", [])):
            msg = upd.get("message") or upd.get("edited_message")
            if msg:
                TELEGRAM_CHAT_ID = str(msg["chat"]["id"])
                open(cache, "w").write(TELEGRAM_CHAT_ID)
                return TELEGRAM_CHAT_ID
    except Exception as e:
        print("تعذّر جلب chat_id:", e)
    print("لم أجد chat_id: افتح البوت في تيليجرام وأرسل له /start ثم أعد التشغيل.")
    return ""


def _tg_post(method, data):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/{method}"
    r = requests.post(url, data=data, timeout=30)
    if r.status_code == 429:   # تيليجرام يطلب التمهل
        try:
            wait = int(r.json()["parameters"]["retry_after"])
        except Exception:
            wait = 5
        time.sleep(min(wait, 60) + 1)
        r = requests.post(url, data=data, timeout=30)
    return r


def send_telegram(text, image=None):
    chat = get_chat_id()
    if image:
        r = _tg_post("sendPhoto", {"chat_id": chat, "photo": image,
                                   "caption": text[:1024]})
        if r.ok:
            return True
        print("تعذّر إرسال الصورة، سأرسل نصاً فقط:", r.status_code, r.text[:200])
    r = _tg_post("sendMessage", {"chat_id": chat, "text": text[:4096],
                                 "disable_web_page_preview": "true"})
    if not r.ok:
        print("رد تيليجرام:", r.status_code, r.text)
    return r.ok


def chunk_text(lines, limit=3500):
    chunk, size = [], 0
    for ln in lines:
        if size + len(ln) > limit and chunk:
            yield "\n\n".join(chunk)
            chunk, size = [], 0
        chunk.append(ln)
        size += len(ln) + 2
    if chunk:
        yield "\n\n".join(chunk)


def notify(alerts):
    """alerts: قائمة قواميس {"text":..., "image":...}"""
    if not alerts:
        return
    tg = bool(TELEGRAM_TOKEN) and bool(get_chat_id())
    wa = bool(CALLMEBOT_PHONE and CALLMEBOT_APIKEY)
    if not (tg or wa):
        print("\n--- تنبيه (لم تُضبط قناة إرسال) ---")
        for a in alerts:
            print(a["text"], "\n")
        return
    if tg:
        for a in alerts:
            send_telegram(a["text"], a.get("image"))
            time.sleep(1.5)
    if wa:
        for msg in chunk_text([a["text"] for a in alerts]):
            requests.get("https://api.callmebot.com/whatsapp.php",
                         params={"phone": CALLMEBOT_PHONE, "text": msg,
                                 "apikey": CALLMEBOT_APIKEY}, timeout=30)
            time.sleep(3)


# ------------------------------- المنطق -------------------------------
_L = r"A-Za-z0-9\u0600-\u06FF"


def _kw_regex(kw):
    """مطابقة الكلمة كاملة مع تجاهل (ال) وحروف الجر الشائعة وتصريفات بسيطة."""
    kw = re.escape(kw)
    return re.compile(
        rf"(?<![{_L}])(?:[وبلكف]{{0,1}}(?:ال)?|لل)?{kw}"
        rf"(?:ة|ه|ات|ان|ين|ون|ي|يه|ية)?(?![{_L}])")


def load_keywords(path):
    """watch.txt: كلمة في كل سطر؛ السطر الذي يبدأ بـ - للاستبعاد؛ # للتعليق.
    يعيد (قائمة التضمين, قائمة الاستبعاد)، أو None إن لم يوجد الملف."""
    if not os.path.exists(path):
        return None
    inc, exc = [], []
    with open(path, encoding="utf-8-sig") as f:
        for ln in f:
            ln = ln.strip()
            if not ln or ln.startswith("#"):
                continue
            if ln.startswith("-"):
                w = ln[1:].strip()
                if w:
                    exc.append(_kw_regex(w))
            else:
                inc.append(_kw_regex(ln))
    return (inc, exc) if (inc or exc) else None


def keyword_match(name, kw):
    inc, exc = kw
    name = name or ""
    if inc and not any(r.search(name) for r in inc):
        return False
    return not any(r.search(name) for r in exc)


# ------------------------------ المجموعات ------------------------------
def _kw_pattern(kw):
    kw = re.escape(kw)
    return (rf"(?<![{_L}])(?:[وبلكف]{{0,1}}(?:ال)?|لل)?{kw}"
            rf"(?:ة|ه|ات|ان|ين|ون|ي|يه|ية)?(?![{_L}])")


def _combine(words):
    if not words:
        return None
    return re.compile("|".join(f"(?:{_kw_pattern(w)})" for w in words))


def parse_hours(spec):
    """'8-19' أو '22-5' (يعبر منتصف الليل) أو '6-7,20-23'."""
    hrs = set()
    for part in re.split(r"[,\s]+", spec.strip()):
        if not part:
            continue
        if "-" in part:
            a, b = (int(x) % 24 for x in part.split("-", 1))
            h = a
            while True:
                hrs.add(h)
                if h == b:
                    break
                h = (h + 1) % 24
        else:
            hrs.add(int(part) % 24)
    return hrs


def load_groups(folder):
    """يقرأ ملفات المجموعات groups/*.txt بترتيب الأسماء."""
    import glob
    groups = []
    for path in sorted(glob.glob(os.path.join(folder, "*.txt"))):
        g = {"file": os.path.splitext(os.path.basename(path))[0], "name": None,
             "threshold": None, "limit": None, "hours": None,
             "enabled": True, "all": False}
        inc, exc = [], []
        with open(path, encoding="utf-8-sig") as f:
            for ln in f:
                ln = ln.strip()
                if not ln or ln.startswith("#"):
                    continue
                if ln.startswith("@"):
                    key, _, val = ln[1:].partition(" ")
                    key, val = key.lower(), val.strip()
                    try:
                        if key == "name":
                            g["name"] = val
                        elif key == "threshold":
                            g["threshold"] = float(val)
                        elif key == "limit":
                            g["limit"] = int(val)
                        elif key == "hours":
                            g["hours"] = parse_hours(val)
                        elif key == "enabled":
                            g["enabled"] = val.lower() not in ("no", "false", "0", "لا")
                        elif key == "all":
                            g["all"] = True
                    except ValueError:
                        print(f"تنبيه: سطر غير صالح في {path}: {ln}")
                elif ln.startswith("-"):
                    if ln[1:].strip():
                        exc.append(ln[1:].strip())
                else:
                    inc.append(ln)
        g["name"] = g["name"] or g["file"]
        g["inc"], g["exc"] = _combine(inc), _combine(exc)
        groups.append(g)
    return groups


def group_matches(name, g):
    name = name or ""
    if g["exc"] and g["exc"].search(name):
        return False
    if g["all"]:
        return True
    return bool(g["inc"] and g["inc"].search(name))


def assign_groups(rows, groups):
    """يعيد {asin: رقم المجموعة}؛ المنتج لأول مجموعة تطابقه فقط."""
    owner = {}
    for asin, name in rows:
        for i, g in enumerate(groups):
            if group_matches(name, g):
                owner[asin] = i
                break
    return owner


def run_groups(con, groups, args):
    rows = con.execute("SELECT asin,name FROM products").fetchall()
    owner = assign_groups(rows, groups)
    members = {i: {a for a, gi in owner.items() if gi == i} for i in range(len(groups))}

    if args.groups_report:
        hour = datetime.now().hour
        print(f"إجمالي المنتجات: {len(rows)} | الساعة الآن: {hour}:00")
        for i, g in enumerate(groups):
            hrs = "طوال اليوم" if g["hours"] is None else \
                ",".join(str(h) for h in sorted(g["hours"]))
            state = "مفعّلة" if g["enabled"] else "معطّلة"
            now = " ◀ تعمل الآن" if g["enabled"] and (g["hours"] is None or hour in g["hours"]) else ""
            print(f"- {g['name']}: {len(members[i])} منتج | {state} | الساعات: {hrs} | "
                  f"تنبيه ≥ {g['threshold'] or args.threshold:g}% | دفعة {g['limit'] or args.limit}{now}")
        print(f"بدون مجموعة: {len(rows) - len(owner)}")
        return

    hour = datetime.now().hour
    if args.group:
        active = [i for i, g in enumerate(groups)
                  if args.group in (g["file"], g["name"])]
        if not active:
            sys.exit(f"لا توجد مجموعة باسم: {args.group}")
    else:
        active = [i for i, g in enumerate(groups)
                  if g["enabled"] and (g["hours"] is None or hour in g["hours"])]
    if not active:
        print(f"لا توجد مجموعة مجدولة في الساعة {hour}:00؛ لا شيء للفحص الآن.")
        return

    all_alerts = []
    for i in active:
        g = groups[i]
        if in_cooldown():
            break
        print(f"--- مجموعة: {g['name']} ({len(members[i])} منتج) ---")
        all_alerts += check_batch(
            con, g["limit"] or args.limit, g["threshold"] or args.threshold,
            args.min_delay, args.max_delay, asins=members[i], label=g["name"])
    if all_alerts:
        notify([{"text": f"انخفضت أسعار {len(all_alerts)} منتج على amazon.sa:"}] + all_alerts)


def check_batch(con, limit, threshold, min_delay, max_delay, keywords=None,
                asins=None, label=""):
    rows = con.execute(
        "SELECT asin,name,url,image,last_alert_price FROM products "
        "ORDER BY (last_checked IS NOT NULL), last_checked ASC").fetchall()
    if asins is not None:
        rows = [r for r in rows if r[0] in asins]
    if keywords:
        rows = [r for r in rows if keyword_match(r[1], keywords)]
        print(f"قائمة المراقبة: {len(rows)} منتج مطابق للكلمات المفتاحية.")
    rows = rows[:limit]

    alerts, checked, failed = [], 0, 0
    for asin, name, url, image, last_alert in rows:
        now = datetime.now()
        now_s = now.isoformat(timespec="seconds")
        try:
            price, img = fetch_page(asin)
        except Blocked as e:
            start_cooldown()
            print(f"تم حجب الطلبات من أمازون ({e}). أوقفت الدفعة وسأرتاح "
                  f"{COOLDOWN_HOURS} ساعة قبل المحاولة التالية.")
            break
        except requests.RequestException as e:
            print(f"خطأ شبكة في {asin}: {e}")
            failed += 1
            continue
        checked += 1
        if price is None:
            con.execute("UPDATE products SET last_checked=?, fail_count=fail_count+1 "
                        "WHERE asin=?", (now_s, asin))
            failed += 1
        else:
            cutoff = (now - timedelta(days=HISTORY_DAYS)).isoformat(timespec="seconds")
            ref = con.execute("SELECT MAX(price) FROM prices WHERE asin=? AND ts>=?",
                              (asin, cutoff)).fetchone()[0]
            con.execute("INSERT INTO prices VALUES(?,?,?)", (asin, price, now_s))
            image = img or image
            con.execute("UPDATE products SET last_price=?, last_checked=?, "
                        "fail_count=0, image=? WHERE asin=?",
                        (price, now_s, image, asin))
            if ref:
                is_deal = price <= ref * (1 - threshold / 100)
                if is_deal:
                    if last_alert is None or price < last_alert:
                        pct = (ref - price) / ref * 100
                        text = (f"🔻 {(name or asin)[:200]}\n"
                                f"أعلى سعر خلال {HISTORY_DAYS} يوماً: {ref:.2f} ر.س\n"
                                f"السعر الآن: {price:.2f} ر.س (-{pct:.0f}%)")
                        if last_alert is not None:
                            text += f"\n⬇️ انخفاض إضافي عن آخر تنبيه ({last_alert:.2f})"
                        if label:
                            text += f"\n🏷 {label}"
                        text += f"\n{url}"
                        alerts.append({"text": text, "image": image})
                        con.execute("UPDATE products SET last_alert_price=? WHERE asin=?",
                                    (price, asin))
                elif last_alert is not None:
                    # عاد السعر طبيعياً: نسمح بتنبيه جديد عند أي عرض قادم
                    con.execute("UPDATE products SET last_alert_price=NULL WHERE asin=?",
                                (asin,))
        con.commit()
        time.sleep(random.uniform(min_delay, max_delay))
    print(f"تم فحص {checked} منتج، فشل/بدون سعر: {failed}، تنبيهات: {len(alerts)}")
    return alerts


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--products", default="products.json")
    ap.add_argument("--limit", type=int, default=120, help="عدد المنتجات في كل تشغيل")
    ap.add_argument("--threshold", type=float, default=25,
                    help="نسبة الانخفاض الدنيا للتنبيه (%%)")
    ap.add_argument("--min-delay", type=float, default=12)
    ap.add_argument("--max-delay", type=float, default=20)
    ap.add_argument("--watch", default="watch.txt",
                    help="ملف كلمات مفتاحية (اختياري) لتضييق القائمة")
    ap.add_argument("--groups-dir", default="groups",
                    help="مجلد ملفات المجموعات (إن وُجد يُستخدم بدل watch.txt)")
    ap.add_argument("--group", default="",
                    help="يشغّل مجموعة محددة الآن بغض النظر عن ساعتها")
    ap.add_argument("--groups-report", action="store_true",
                    help="يعرض أعداد المنتجات وجدول كل مجموعة ثم يخرج")
    ap.add_argument("--test-telegram", action="store_true",
                    help="يرسل رسالة تجربة إلى تيليجرام ثم يخرج")
    args = ap.parse_args()

    if args.test_telegram:
        notify([{"text": "✅ تجربة: التنبيهات تعمل."}])
        return
    if not args.groups_report and (in_cooldown() or not acquire_lock()):
        return
    try:
        con = db_connect()
        if os.path.exists(args.products):
            load_products(con, args.products)
        if not con.execute("SELECT COUNT(*) FROM products").fetchone()[0]:
            sys.exit("لا توجد منتجات للفحص.")
        groups = load_groups(args.groups_dir) if os.path.isdir(args.groups_dir) else []
        if groups:
            run_groups(con, groups, args)
            return
        alerts = check_batch(con, args.limit, args.threshold, args.min_delay,
                             args.max_delay, load_keywords(args.watch))
        if alerts:
            notify([{"text": f"انخفضت أسعار {len(alerts)} منتج على amazon.sa:"}] + alerts)
    finally:
        if not args.groups_report:
            release_lock()


if __name__ == "__main__":
    main()
