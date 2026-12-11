"""Telegram bot: legal open-access papers and public-domain books, with
free trial credits + paid subscription (manual card-to-card approval).

Runs inside GitHub Actions: each run long-polls Telegram for ~RUN_SECONDS,
answers pending messages, then exits. User data is stored ENCRYPTED in this
repo (data/db.enc) and committed back by the workflow.
Sources: OpenAlex, Unpaywall, arXiv, Gutendex (Project Gutenberg),
Open Library / Internet Archive (public-access items only).
"""
import base64
import hashlib
import html
import json
import os
import random
import re
import subprocess
import sys
import time
from datetime import datetime

import requests
from cryptography.fernet import Fernet

TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
ADMIN = int(os.environ["ADMIN_ID"])
DB_KEY = os.environ["DB_KEY"]                       # long random passphrase (Secret)
DB_PATH = os.environ.get("DB_PATH", "data/db.enc")
MAILTO = os.environ.get("CONTACT_EMAIL", "").strip()
CARD_INFO = os.environ.get("CARD_INFO", "").strip()      # shown to buyers
PRICE = os.environ.get("PLAN_PRICE", "").strip()          # e.g. "99,000 تومان"
PLAN_DAYS = int(os.environ.get("PLAN_DAYS", "30"))
WALLET_TRX = os.environ.get("WALLET_TRX", "").strip()  # USDT on TRON (TRC20)
WALLET_ETH = os.environ.get("WALLET_ETH", "").strip()  # USDT on Ethereum (ERC20)
WALLET_TON = os.environ.get("WALLET_TON", "").strip()  # Gram (native coin of TON)
PLAN_USDT = os.environ.get("PLAN_USDT", "").strip()    # price in USDT, e.g. "3"
TRONGRID_KEY = os.environ.get("TRONGRID_KEY", "").strip()      # optional
TONCENTER_KEY = os.environ.get("TONCENTER_KEY", "").strip()    # optional
FREE_CREDITS = int(os.environ.get("FREE_CREDITS", "3"))
DAILY_LIMIT = int(os.environ.get("DAILY_LIMIT", "30"))    # per subscriber per day
RUN_SECONDS = int(os.environ.get("RUN_SECONDS", "280"))

API = f"https://api.telegram.org/bot{TOKEN}"
MAX_BYTES = 49 * 1024 * 1024
UA = {"User-Agent": f"papers-bot (mailto:{MAILTO or 'none'})"}

DOI_RE = re.compile(r"10\.\d{4,9}/[^\s]+", re.I)
ARXIV_URL_RE = re.compile(r"arxiv\.org/(?:abs|pdf)/([\w.\-/]+?)(?:\.pdf)?(?:\s|$)", re.I)
ARXIV_ID_RE = re.compile(r"^(?:arxiv:)?(\d{4}\.\d{4,5}(?:v\d+)?)$", re.I)

_HELP_LINES = [
    "سلام! 👋",
    "من مقاله‌های open access و کتاب‌های دامنه عمومی رو برات پیدا می‌کنم.",
    "",
    "📄 مقاله با DOI",
    "کد DOI رو بفرست تا PDF قانونی‌اش رو بگیری.",
    "مثال: 10.1038/nature14539",
    "",
    "📑 مقاله از arXiv",
    "لینک یا شناسه‌ی arXiv رو بفرست تا PDF بگیری.",
    "",
    "🔎 جستجوی مقاله",
    "هر متن دیگه‌ای بفرستی (عنوان، موضوع، نویسنده)، مقاله‌های مرتبط رو پیدا می‌کنم.",
    "",
    "📚 کتاب",
    "عنوان یا نویسنده رو بعد از دستور کتاب بنویس.",
    "مثال: /book pride and prejudice",
    "",
    "⚙️ دستورها",
    "وضعیت فرصت‌ها و اشتراک: /status",
    "خرید اشتراک: /buy",
    "",
    f"🎁 جستجو رایگانه؛ فقط هر فایلِ دریافت‌شده یک فرصت حساب می‌شه. {FREE_CREDITS} فرصت رایگان داری.",
]
# U+200F (RLM) at the start of every line forces right-to-left layout even when
# a line begins with Latin text, so nothing flips to the left.
HELP = "\n".join(("\u200f" + ln) if ln else "" for ln in _HELP_LINES)

# ---------- database (encrypted file committed to this repo) ----------
DB = {"users": {}}
DIRTY = False
FERNET = None


def _fernet():
    key = hashlib.pbkdf2_hmac("sha256", DB_KEY.encode(), b"papers-bot-db", 200_000)
    return Fernet(base64.urlsafe_b64encode(key))


def _git(*args):
    return subprocess.run(["git", *args], capture_output=True, text=True, timeout=90)


def load_db():
    global FERNET
    FERNET = _fernet()
    if os.path.exists(DB_PATH):
        with open(DB_PATH, "rb") as f:
            DB.update(json.loads(FERNET.decrypt(f.read())))  # wrong key -> exception -> abort
    DB.setdefault("users", {})
    DB.setdefault("orders", {})
    DB.setdefault("txs", [])


def touch():
    global DIRTY
    DIRTY = True


def save_db():
    global DIRTY
    if not DIRTY:
        return
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    tmp = DB_PATH + ".tmp"
    with open(tmp, "wb") as f:
        f.write(FERNET.encrypt(json.dumps(DB, ensure_ascii=False).encode()))
    os.replace(tmp, DB_PATH)
    if os.environ.get("GITHUB_ACTIONS") != "true":  # local run: file only
        DIRTY = False
        return
    try:
        _git("add", DB_PATH)
        if _git("diff", "--cached", "--quiet").returncode == 0:
            DIRTY = False
            return
        _git("commit", "-m", "db update")
        r = _git("push")
        if r.returncode != 0:  # e.g. someone pushed code meanwhile
            _git("pull", "--rebase")
            r = _git("push")
        if r.returncode == 0:
            DIRTY = False
        else:
            print("push failed:", r.stderr[-300:], file=sys.stderr)
    except (subprocess.SubprocessError, OSError) as e:
        print("save error", repr(e), file=sys.stderr)


def user(uid, name=""):
    k = str(uid)
    u = DB["users"].get(k)
    if not u:
        u = {"free": FREE_CREDITS, "sub": 0, "name": name, "day": "", "n": 0,
             "joined": int(time.time())}
        DB["users"][k] = u
        touch()
    return u


def check_quota(uid):
    """'ok' | 'pay' | 'daily'"""
    if uid == ADMIN:
        return "ok"
    u = user(uid)
    if u["sub"] > time.time():
        today = time.strftime("%Y-%m-%d")
        if u["day"] != today:
            u["day"], u["n"] = today, 0
            touch()
        return "ok" if u["n"] < DAILY_LIMIT else "daily"
    return "ok" if u["free"] > 0 else "pay"


def charge(uid):
    if uid == ADMIN:
        return
    u = user(uid)
    if u["sub"] > time.time():
        u["n"] += 1
    else:
        u["free"] = max(0, u["free"] - 1)
    touch()


def status_text(uid):
    if uid == ADMIN:
        return "شما ادمین هستید؛ بدون محدودیت."
    u = user(uid)
    if u["sub"] > time.time():
        days = int((u["sub"] - time.time()) // 86400) + 1
        return f"اشتراک فعال: حدود {days} روز مانده. امروز {u['n']}/{DAILY_LIMIT} دانلود."
    return f"اشتراک نداری. فرصت رایگان باقی‌مانده: {u['free']}"


# ---------- Telegram helpers ----------
def tg(method, http_timeout=40, **params):
    try:
        r = requests.post(f"{API}/{method}", json=params, timeout=http_timeout)
        return r.json()
    except (requests.RequestException, ValueError):
        return {"ok": False}


def send(chat, text, markup=None):
    p = {"chat_id": chat, "text": text[:4000], "disable_web_page_preview": True}
    if markup:
        p["reply_markup"] = markup
    return tg("sendMessage", **p)


def send_document(chat, data, filename, caption=""):
    try:
        r = requests.post(
            f"{API}/sendDocument",
            data={"chat_id": chat, "caption": caption[:1000]},
            files={"document": (filename, data)},
            timeout=180,
        )
        return r.json().get("ok", False)
    except (requests.RequestException, ValueError):
        return False


BUY_BTN = {"inline_keyboard": [[{"text": "💳 خرید اشتراک", "callback_data": "buy"}]]}


def paywall(chat):
    send(chat, f"فرصت‌های رایگانت تموم شد.\nاشتراک {PLAN_DAYS} روزه: {PRICE}\n"
               f"با اشتراک تا {DAILY_LIMIT} دانلود در روز داری.", BUY_BTN)


def show_payment(chat):
    rows = []
    if CARD_INFO:
        rows.append([{"text": "💳 کارت به کارت", "callback_data": "pay_card"}])
    for key, n in NETS.items():
        rows.append([{"text": "🪙 " + n["label"], "callback_data": f"pay:{key}"}])
    if not rows:
        send(chat, "پرداخت هنوز فعال نشده.")
        return
    send(chat, f"اشتراک {PLAN_DAYS} روزه — روش پرداخت را انتخاب کن:", {"inline_keyboard": rows})


def show_card(chat):
    info = html.escape(CARD_INFO)
    # long digit runs (card number) go in <code> so a tap copies them
    info = re.sub(r"\d{12,19}", lambda m: f"<code>{m.group(0)}</code>", info)
    text = (f"اشتراک {PLAN_DAYS} روزه: {html.escape(PRICE)}\n\n"
            f"مبلغ را به این کارت واریز کن:\n{info}\n\n"
            "بعد از پرداخت، عکس رسید را همین‌جا بفرست تا بعد از تأیید فعال شود.")
    tg("sendMessage", chat_id=chat, text=text, parse_mode="HTML",
       disable_web_page_preview=True)


# ---------- crypto: auto-detected by unique amount ----------
ORDER_TTL = 2 * 3600
TXID_RE = re.compile(r"^(?:0x)?[0-9a-fA-F]{64}$")
USDT_TRC20 = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
USDT_ERC20 = "0xdac17f958d2ee523a2206206994597c13d831ec7"
LAST_CHECK = {}


def _tron_incoming(now):
    headers = dict(UA)
    if TRONGRID_KEY:
        headers["TRON-PRO-API-KEY"] = TRONGRID_KEY
    r = requests.get(
        f"https://api.trongrid.io/v1/accounts/{WALLET_TRX}/transactions/trc20",
        params={"only_to": "true", "only_confirmed": "true", "limit": 100,
                "contract_address": USDT_TRC20,
                "min_timestamp": int((now - ORDER_TTL - 600) * 1000)},
        headers=headers, timeout=30)
    out = []
    for tx in (r.json().get("data", []) if r.status_code == 200 else []):
        if tx.get("to") != WALLET_TRX or (tx.get("token_info") or {}).get("address") != USDT_TRC20:
            continue
        try:
            out.append({"id": tx["transaction_id"], "amt": int(tx["value"]),
                        "ts": tx.get("block_timestamp", 0) / 1000})
        except (KeyError, ValueError):
            pass
    return out


def _eth_incoming(now):
    r = requests.get(
        f"https://eth.blockscout.com/api/v2/addresses/{WALLET_ETH}/token-transfers",
        params={"type": "ERC-20", "filter": "to"}, headers=UA, timeout=30)
    out = []
    for it in (r.json().get("items", []) if r.status_code == 200 else []):
        tok = it.get("token") or {}
        taddr = tok.get("address_hash") or tok.get("address") or ""
        if not isinstance(taddr, str) or taddr.lower() != USDT_ERC20:
            continue
        if ((it.get("to") or {}).get("hash") or "").lower() != WALLET_ETH.lower():
            continue
        try:
            ts = datetime.fromisoformat(it["timestamp"].replace("Z", "+00:00")).timestamp()
            val = int((it.get("total") or {})["value"])
            tid = f"{it['transaction_hash']}:{it.get('log_index', '')}"
        except (KeyError, ValueError, TypeError):
            continue
        if now - ts < 180:  # wait a few minutes for confirmations
            continue
        out.append({"id": tid, "amt": val, "ts": ts})
    return out


def _ton_incoming(now):
    headers = dict(UA)
    if TONCENTER_KEY:
        headers["X-API-Key"] = TONCENTER_KEY
    r = requests.get("https://toncenter.com/api/v2/getTransactions",
                     params={"address": WALLET_TON, "limit": 50}, headers=headers, timeout=30)
    out = []
    for tx in (r.json().get("result", []) if r.status_code == 200 else []):
        m = tx.get("in_msg") or {}
        if not m.get("source"):  # external message, not a transfer
            continue
        try:
            out.append({"id": tx["transaction_id"]["hash"], "amt": int(m.get("value") or 0),
                        "ts": float(tx["utime"])})
        except (KeyError, ValueError, TypeError):
            pass
    return out


_PRICE = {"v": None, "t": 0.0}


def gram_usd():
    """Live Gram (ex-Toncoin) price in USD: mean of CoinGecko + CoinPaprika; None if unsure."""
    now = time.time()
    if _PRICE["v"] and now - _PRICE["t"] < 300:
        return _PRICE["v"]
    vals = []
    try:
        r = requests.get("https://api.coingecko.com/api/v3/simple/price",
                         params={"ids": "the-open-network", "vs_currencies": "usd"},
                         headers=UA, timeout=20)
        if r.status_code == 200:
            vals.append(float(r.json()["the-open-network"]["usd"]))
    except (requests.RequestException, ValueError, KeyError, TypeError):
        pass
    try:
        r = requests.get("https://api.coinpaprika.com/v1/tickers/toncoin-the-open-network",
                         headers=UA, timeout=20)
        if r.status_code == 200:
            vals.append(float(r.json()["quotes"]["USD"]["price"]))
    except (requests.RequestException, ValueError, KeyError, TypeError):
        pass
    vals = [v for v in vals if v > 0]
    if vals and not (len(vals) == 2 and abs(vals[0] - vals[1]) / min(vals) > 0.10):
        _PRICE["v"], _PRICE["t"] = sum(vals) / len(vals), now
        return _PRICE["v"]
    if _PRICE["v"] and now - _PRICE["t"] < 3600:  # brief outage: reuse last good price
        return _PRICE["v"]
    return None


def _usdt_base():
    return int(round(float(PLAN_USDT) * 1_000_000))


def _gram_base():
    price = gram_usd()
    if not price:
        return None
    return int(round(float(PLAN_USDT) / price * 10_000)) * 100_000  # 4 decimals, in nanoGram


FEE_ALL = ("• کارمزد شبکه جدا از مبلغ اشتراک است و با خودت. اگر از صرافی برداشت می‌کنی، "
           "مبلغ را طوری بزن که بعد از کسر کارمزد دقیقا مبلغ بالا به آدرس ما برسد.\n")
NETS = {}
if WALLET_ETH and PLAN_USDT:
    NETS["eth"] = dict(
        label="USDT روی اتریوم (ERC20) ⭐ کارمزد کمتر", unit="USDT", wallet=WALLET_ETH,
        base=_usdt_base, dec=6, step=1000, tag=199, disp=3, fetch=_eth_incoming,
        note="• کارمزد اتریوم فعلا خیلی کم است (معمولا کمتر از ۱ تتر)، ولی در شلوغی شبکه بالا می‌رود.\n")
if WALLET_TON and PLAN_USDT:
    NETS["ton"] = dict(
        label="Gram روی شبکه TON", unit="Gram", wallet=WALLET_TON,
        base=_gram_base, dec=9, step=100_000, tag=999, disp=4, fetch=_ton_incoming,
        note="• مبلغ Gram با قیمت لحظه‌ای هم‌ارز اشتراک USDT محاسبه و برای این سفارش ثابت شده است.\n"
             "• کارمزد شبکه TON ناچیز است.\n")
if WALLET_TRX and PLAN_USDT:
    NETS["trx"] = dict(
        label="USDT روی TRON (TRC20)", unit="USDT", wallet=WALLET_TRX,
        base=_usdt_base, dec=6, step=1000, tag=199, disp=3, fetch=_tron_incoming,
        note="• ⚠️ کارمزد انتقال روی TRON معمولا حدود ۱ تتر یا بیشتر است (روی اتریوم فعلا کمتر است).\n")


def expire_orders():
    now = time.time()
    orders = DB.setdefault("orders", {})
    for k in [k for k, o in orders.items() if o["exp"] < now]:
        del orders[k]
        touch()


def crypto_order(uid, net):
    expire_orders()
    orders = DB["orders"]
    n = NETS[net]
    o = orders.get(str(uid))
    if o and o.get("net") == net:
        return o
    now = time.time()
    base = n["base"]()
    if base is None:
        return None
    taken = {x["amt"] for x in orders.values() if x.get("net") == net}
    amt = base + random.randint(1, n["tag"]) * n["step"]
    for _ in range(200):
        if amt not in taken:
            break
        amt = base + random.randint(1, n["tag"]) * n["step"]
    o = {"net": net, "amt": amt, "ts": now, "exp": now + ORDER_TTL}
    orders[str(uid)] = o
    touch()
    return o


def show_crypto(chat, net):
    n = NETS.get(net)
    if not n:
        send(chat, "این روش پرداخت فعال نیست.")
        return
    o = crypto_order(chat, net)
    if o is None:
        send(chat, "قیمت لحظه‌ای Gram الان در دسترس نیست؛ چند دقیقه بعد دوباره امتحان کن یا روش دیگری بزن.")
        return
    mins = max(1, int((o["exp"] - time.time()) // 60))
    amount = f"{o['amt'] / 10 ** n['dec']:.{n['disp']}f} {n['unit']}"
    send(chat,
         f"پرداخت {n['label']}\n\n"
         f"مبلغ دقیق: {amount}\n"
         f"آدرس:\n{n['wallet']}\n\n"
         f"• دقیقا همین مبلغ (با همه رقم‌های اعشار) و فقط روی همین شبکه بفرست؛ "
         "مبلغ یا شبکه متفاوت شناسایی نمی‌شود.\n"
         f"{FEE_ALL}{n['note']}"
         f"• این سفارش {mins} دقیقه اعتبار دارد.\n"
         "• بعد از تأیید شبکه (چند دقیقه) اشتراک خودکار فعال می‌شود.\n"
         "• اگر مشکلی پیش آمد، TXID تراکنش را همین‌جا بفرست تا ادمین بررسی کند.")


def check_crypto():
    """Match confirmed incoming transfers to pending orders by exact amount."""
    expire_orders()
    orders = DB["orders"]
    now = time.time()
    for net, n in NETS.items():
        pending = {k: o for k, o in orders.items() if o.get("net") == net}
        if not pending or now - LAST_CHECK.get(net, 0) < 45:
            continue
        LAST_CHECK[net] = now
        try:
            incoming = n["fetch"](now)
        except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError):
            continue
        used = set(DB["txs"])
        for tx in incoming:
            if tx["id"] in used:
                continue
            for k, o in list(pending.items()):
                if o["amt"] == tx["amt"] and tx["ts"] >= o["ts"] - 60:
                    DB["txs"] = (DB["txs"] + [tx["id"]])[-500:]
                    used.add(tx["id"])
                    orders.pop(k, None)
                    pending.pop(k, None)
                    touch()
                    approve(int(k))
                    break


def handle_txid(chat, txid):
    send(ADMIN, f"TXID از {chat}:\n{txid}\n"
                f"tronscan.org/#/transaction/{txid.removeprefix('0x')}\n"
                f"etherscan.io/tx/0x{txid.removeprefix('0x')}",
         {"inline_keyboard": [[
             {"text": "✅ تأیید", "callback_data": f"ap:{chat}"},
             {"text": "❌ رد", "callback_data": f"rj:{chat}"}]]})
    send(chat, "TXID دریافت شد؛ ادمین بررسی می‌کند.")


# ---------- download helpers ----------
def download(url):
    """Return (data, err). err is None, 'big' or 'fail'."""
    try:
        with requests.get(url, headers=UA, stream=True, timeout=60, allow_redirects=True) as r:
            if r.status_code != 200:
                return None, "fail"
            if int(r.headers.get("Content-Length") or 0) > MAX_BYTES:
                return None, "big"
            buf = bytearray()
            for chunk in r.iter_content(65536):
                buf += chunk
                if len(buf) > MAX_BYTES:
                    return None, "big"
            return bytes(buf), None
    except requests.RequestException:
        return None, "fail"


def clean_name(s, ext):
    s = re.sub(r"[^\w\- ]+", "", s or "", flags=re.U).strip()[:80] or "file"
    return f"{s}.{ext}"


def get_json(url, **params):
    try:
        r = requests.get(url, params=params, headers=UA, timeout=30)
        if r.status_code != 200:
            return None
        return r.json()
    except (requests.RequestException, ValueError):
        return None


def lic_ok(lic, url, strict):
    """Only redistribute files whose license clearly allows commercial reuse."""
    if not strict:
        return True
    if not lic:
        return "arxiv.org" not in url
    l = lic.lower()
    if "-nc" in l or "-nd" in l:
        return False
    return l.startswith("cc-by") or l in ("cc0", "public-domain", "pd")


def deliver_pdf(chat, title, cands, landing, strict):
    """Send first usable PDF. Returns True only if a file was delivered."""
    seen, blocked = set(), False
    for url, lic in cands:
        if not url or url in seen:
            continue
        seen.add(url)
        if not lic_ok(lic, url, strict):
            blocked = True
            continue
        data, err = download(url)
        if err == "big":
            send(chat, f"فایل بزرگ‌تر از ۵۰ مگابایته؛ از این لینک بگیر:\n{url}")
            return False
        if data and data[:5] == b"%PDF-":
            if send_document(chat, data, clean_name(title, "pdf"), title):
                return True
            send(chat, f"ارسال فایل ناموفق بود؛ لینک مستقیم:\n{url}")
            return False
    msg = ("لایسنس این مقاله اجازه بازنشر نمی‌دهد (مثلا غیرتجاری یا مخصوص ناشر)."
           if blocked else "PDF مستقیم قانونی پیدا نشد.")
    msg += " فرصتی کم نشد."
    if landing:
        msg += f"\nصفحه مقاله:\n{landing}"
    send(chat, msg)
    return False


# ---------- papers ----------
def oa_candidates(w):
    cands = []
    for loc in [w.get("best_oa_location")] + (w.get("locations") or []):
        if loc and loc.get("pdf_url"):
            cands.append((loc["pdf_url"], loc.get("license")))
    oa = (w.get("open_access") or {}).get("oa_url")
    if oa:
        cands.append((oa, None))
    title = w.get("title") or w.get("display_name") or "paper"
    return title, cands, oa or w.get("doi")


def paper_by_openalex(chat, ident, doi=None, extra=None):
    strict = chat != ADMIN
    params = {"mailto": MAILTO} if MAILTO else {}
    w = get_json(f"https://api.openalex.org/works/{ident}", **params)
    title, cands, landing = "paper", [], None
    if w:
        title, cands, landing = oa_candidates(w)
        doi = doi or (w.get("doi") or "").replace("https://doi.org/", "") or None
    if doi and MAILTO:
        u = get_json(f"https://api.unpaywall.org/v2/{doi}", email=MAILTO)
        if u:
            for loc in [u.get("best_oa_location")] + (u.get("oa_locations") or []):
                if loc:
                    cands.append((loc.get("url_for_pdf"), loc.get("license")))
                    landing = landing or loc.get("url")
            title = u.get("title") or title
    cands += extra or []
    if not w and not cands:
        send(chat, "این مورد پیدا نشد. فرصتی کم نشد.")
        return False
    return deliver_pdf(chat, title, cands, landing, strict)


def paper_by_doi(chat, doi):
    doi = doi.rstrip(".,;)")
    send(chat, "دارم دنبال نسخه قانونی می‌گردم…")
    return paper_by_openalex(chat, f"doi:{doi}", doi=doi)


def paper_by_arxiv(chat, aid):
    send(chat, "دارم از arXiv می‌گیرم…")
    base = re.sub(r"v\d+$", "", aid)
    return paper_by_openalex(
        chat, f"doi:10.48550/arXiv.{base}", doi=f"10.48550/arXiv.{base}",
        extra=[(f"https://arxiv.org/pdf/{aid}", None)],
    )


def paper_search(chat, q):
    params = {"search": q, "filter": "open_access.is_oa:true", "per-page": 6}
    if MAILTO:
        params["mailto"] = MAILTO
    d = get_json("https://api.openalex.org/works", **params)
    res = (d or {}).get("results") or []
    if not res:
        send(chat, "نتیجه open access پیدا نشد. DOI یا عنوان دقیق‌تر امتحان کن.")
        return
    lines, buttons = [], []
    for i, w in enumerate(res, 1):
        wid = w["id"].rsplit("/", 1)[-1]
        au = ((w.get("authorships") or [{}])[0].get("author") or {}).get("display_name", "")
        t = w.get("title") or w.get("display_name") or "?"
        lines.append(f"{i}. {t[:110]} — {au} ({w.get('publication_year')})")
        buttons.append([{"text": f"{i}. {t[:45]}", "callback_data": f"oa:{wid}"}])
    send(chat, "نتایج (جستجو رایگانه):\n\n" + "\n".join(lines), {"inline_keyboard": buttons})


# ---------- books ----------
def book_search(chat, q):
    lines, buttons = [], []
    g = get_json("https://gutendex.com/books/", search=q)
    for b in ((g or {}).get("results") or [])[:4]:
        au = ", ".join(a["name"] for a in b.get("authors", [])[:2])
        lines.append(f"[Gutenberg] {b['title'][:90]} — {au}")
        buttons.append([{"text": f"G: {b['title'][:45]}", "callback_data": f"gb:{b['id']}"}])
    o = get_json(
        "https://openlibrary.org/search.json",
        q=q, has_fulltext="true", ebook_access="public",
        fields="title,author_name,ia,first_publish_year", limit=6,
    )
    n = 0
    for b in ((o or {}).get("docs") or []):
        if not b.get("ia") or n >= 4:
            continue
        n += 1
        au = ", ".join((b.get("author_name") or [])[:2])
        lines.append(f"[Archive] {b['title'][:90]} — {au} ({b.get('first_publish_year', '')})")
        buttons.append([{"text": f"A: {b['title'][:45]}", "callback_data": f"ia:{b['ia'][0][:55]}"}])
    if not buttons:
        send(chat, "کتاب دامنه عمومی پیدا نشد.")
        return
    send(chat, "نتایج (جستجو رایگانه):\n\n" + "\n".join(lines), {"inline_keyboard": buttons})


def book_gutenberg(chat, gid):
    b = get_json(f"https://gutendex.com/books/{gid}/")
    if not b:
        send(chat, "کتاب پیدا نشد.")
        return False
    fm = b.get("formats", {})
    url = next((fm[k] for k in fm if k.startswith("application/epub")), None) \
        or next((fm[k] for k in fm if k.startswith("application/pdf")), None)
    if not url:
        send(chat, f"فرمت قابل ارسال نبود: https://www.gutenberg.org/ebooks/{gid}")
        return False
    ext = "pdf" if url.endswith(".pdf") else "epub"
    data, err = download(url)
    if err == "big":
        send(chat, f"فایل بزرگ است:\n{url}")
        return False
    if data and send_document(chat, data, clean_name(b["title"], ext), b["title"]):
        return True
    send(chat, f"دانلود ناموفق؛ لینک:\n{url}")
    return False


def book_archive(chat, ia):
    page = f"https://archive.org/details/{ia}"
    data, err = download(f"https://archive.org/download/{ia}/{ia}.pdf")
    if err == "big":
        send(chat, f"فایل بزرگ‌تر از ۵۰ مگابایته؛ از اینجا بگیر:\n{page}")
        return False
    if data and data[:5] == b"%PDF-":
        if send_document(chat, data, clean_name(ia, "pdf"), ia):
            return True
        send(chat, f"ارسال ناموفق؛ صفحه کتاب:\n{page}")
        return False
    send(chat, f"PDF مستقیم نبود؛ صفحه کتاب:\n{page}")
    return False


# ---------- quota gate ----------
def gated(chat, fn, *args):
    s = check_quota(chat)
    if s == "pay":
        paywall(chat)
        return
    if s == "daily":
        send(chat, "سقف دانلود امروزت تموم شد؛ فردا دوباره امتحان کن.")
        return
    if fn(chat, *args):
        charge(chat)


# ---------- admin ----------
def approve(uid):
    u = user(uid)
    u["sub"] = max(time.time(), u["sub"]) + PLAN_DAYS * 86400
    touch()
    send(uid, f"✅ اشتراک {PLAN_DAYS} روزه فعال شد. ممنون!")
    send(ADMIN, f"اشتراک {uid} فعال شد.")


def admin_text(t):
    if t.startswith("/stats"):
        us = DB["users"].values()
        active = sum(1 for u in us if u["sub"] > time.time())
        send(ADMIN, f"کاربران: {len(DB['users'])} | اشتراک فعال: {active}")
        return True
    m = re.match(r"^/grant\s+(\d+)\s+(\d+)", t)
    if m:
        u = user(int(m.group(1)))
        u["sub"] = max(time.time(), u["sub"]) + int(m.group(2)) * 86400
        touch()
        send(int(m.group(1)), f"✅ اشتراکت {m.group(2)} روز تمدید شد.")
        send(ADMIN, "انجام شد.")
        return True
    return False


def handle_receipt(msg):
    uid = msg["chat"]["id"]
    name = msg["from"].get("first_name", "")
    tg("forwardMessage", chat_id=ADMIN, from_chat_id=uid, message_id=msg["message_id"])
    send(ADMIN, f"رسید از {name} ({uid})", {"inline_keyboard": [[
        {"text": "✅ تأیید", "callback_data": f"ap:{uid}"},
        {"text": "❌ رد", "callback_data": f"rj:{uid}"}]]})
    send(uid, "رسید دریافت شد؛ بعد از بررسی اشتراکت فعال می‌شود.")


# ---------- dispatch ----------
def handle_text(chat, text):
    t = text.strip()
    if chat == ADMIN and admin_text(t):
        return
    if re.match(r"^/(start|help)\b", t):
        send(chat, HELP)
    elif re.match(r"^/status\b", t):
        send(chat, status_text(chat))
    elif re.match(r"^/buy\b", t):
        show_payment(chat)
    elif TXID_RE.match(t) and chat != ADMIN:
        handle_txid(chat, t)
    elif re.match(r"^/book\b", t):
        q = re.sub(r"^/book(@\w+)?\s*", "", t)
        book_search(chat, q) if q else send(chat, "مثال: /book pride and prejudice")
    else:
        t = re.sub(r"^/paper(@\w+)?\s*", "", t)
        m_doi, m_ax, m_id = DOI_RE.search(t), ARXIV_URL_RE.search(t + " "), ARXIV_ID_RE.match(t)
        if m_doi:
            gated(chat, paper_by_doi, m_doi.group(0))
        elif m_ax:
            gated(chat, paper_by_arxiv, m_ax.group(1))
        elif m_id:
            gated(chat, paper_by_arxiv, m_id.group(1))
        elif t:
            paper_search(chat, t)


def handle_callback(chat, sender, data):
    kind, _, val = data.partition(":")
    if kind in ("ap", "rj") and sender == ADMIN:
        if kind == "ap":
            approve(int(val))
        else:
            send(int(val), "رسید تأیید نشد. اگر اشتباهی شده دوباره بفرست یا پیام بده.")
            send(ADMIN, "رد شد.")
    elif kind == "buy":
        show_payment(chat)
    elif kind == "pay_card":
        show_card(chat)
    elif kind == "pay" and val in NETS:
        show_crypto(chat, val)
    elif kind == "oa":
        gated(chat, paper_by_openalex, val)
    elif kind == "gb":
        gated(chat, book_gutenberg, val)
    elif kind == "ia":
        gated(chat, book_archive, val)


def main():
    try:
        load_db()
    except Exception as e:
        print("cannot load db:", repr(e), file=sys.stderr)
        sys.exit(1)
    tg("deleteWebhook")
    deadline = time.time() + RUN_SECONDS
    offset = None
    while time.time() < deadline:
        wait = max(1, min(25, int(deadline - time.time())))
        params = {"timeout": wait, "allowed_updates": ["message", "callback_query"]}
        if offset is not None:
            params["offset"] = offset
        r = tg("getUpdates", http_timeout=wait + 15, **params)
        if not r.get("ok"):
            time.sleep(3)
            continue
        for u in r.get("result", []):
            offset = u["update_id"] + 1
            msg, cb = u.get("message"), u.get("callback_query")
            src = cb["message"] if cb else msg
            if not src or src["chat"].get("type") != "private":
                continue
            chat = src["chat"]["id"]
            sender = (cb or msg)["from"]
            try:
                user(sender["id"], sender.get("first_name", ""))
                if cb:
                    tg("answerCallbackQuery", callback_query_id=cb["id"])
                    handle_callback(chat, sender["id"], cb.get("data", ""))
                elif msg.get("text"):
                    handle_text(chat, msg["text"])
                elif msg.get("photo") and chat != ADMIN:
                    handle_receipt(msg)
            except Exception as e:  # keep the loop alive
                send(chat, "خطایی رخ داد؛ دوباره امتحان کن.")
                print("error:", repr(e), file=sys.stderr)
            save_db()
        check_crypto()
        save_db()
    if offset is not None:
        tg("getUpdates", offset=offset, http_timeout=10, timeout=0)
    save_db()


if __name__ == "__main__":
    main()
