import os
import re
import time
import math
import sqlite3
import logging
import asyncio
import threading
from contextlib import closing
from datetime import datetime, timezone, timedelta
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

import requests
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    ApplicationBuilder, CommandHandler,
    CallbackQueryHandler, MessageHandler,
    ContextTypes, filters
)

# =========================================================
# 1) الإعدادات الآمنة
# =========================================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
API_KEY = os.getenv("TWELVE_DATA_API_KEY", "").strip()
OCR_SPACE_API_KEY = os.getenv("OCR_SPACE_API_KEY", "").strip()

if not BOT_TOKEN:
    raise RuntimeError("أضف BOT_TOKEN إلى Environment Variables في Render.")
if not API_KEY:
    raise RuntimeError("أضف TWELVE_DATA_API_KEY إلى Environment Variables في Render.")

BASE_URL = "https://api.twelvedata.com"
DB_PATH = os.getenv("DB_PATH", "trading_signals.db")
CACHE_TTL = 45
PRICE_CACHE_TTL = 15
QUICK_VALIDITY_SEC = 60
MAX_CHART_DIFF_PCT = float(os.getenv("MAX_CHART_DIFF_PCT", "0.15"))
SAUDI_TZ = timezone(timedelta(hours=3))

STRATEGY_PROFILES = {
    "SCALP": {
        "name": "⚡ سكالبينج",
        "min_score": 6,
        "score_margin": 2,
        "w_mtf_align": 2,
        "w_mtf_single": 1,
        "w_ema": 2,
        "w_rsi": 2,
        "w_adx": 1,
        "w_candle": 3,
        "w_structure": 2,
        "max_live_diff_atr": 0.55,
        "max_ext_ema9_atr": 1.15,
        "block_opposite_15m": False,
        "require_15m_align": False,
    },
    "TREND": {
        "name": "🧭 اتجاه 5د",
        "min_score": 7,
        "score_margin": 2,
        "w_mtf_align": 4,
        "w_mtf_single": 2,
        "w_ema": 3,
        "w_rsi": 2,
        "w_adx": 2,
        "w_candle": 2,
        "w_structure": 2,
        "max_live_diff_atr": 0.65,
        "max_ext_ema9_atr": 1.35,
        "block_opposite_15m": True,
        "require_15m_align": True,
    },
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
logger = logging.getLogger("EO_DualProfileBot")

# =========================================================
# 2) خادم Render
# =========================================================

class SimpleHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"EO Dual-Profile Signal Bot is running."
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def run_server():
    port = int(os.environ.get("PORT", "10000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), SimpleHandler)
    server.serve_forever()


threading.Thread(target=run_server, daemon=True).start()

# =========================================================
# 3) الأسواق والفريمات
# =========================================================

MARKETS = [
    ("EUR/USD", "EUR/USD"),
    ("GBP/USD", "GBP/USD"),
    ("USD/JPY", "USD/JPY"),
    ("AUD/USD", "AUD/USD"),
    ("USD/CAD", "USD/CAD"),
    ("USD/CHF", "USD/CHF"),
    ("NZD/USD", "NZD/USD"),
    ("EUR/GBP", "EUR/GBP"),
    ("EUR/JPY", "EUR/JPY"),
    ("GBP/JPY", "GBP/JPY"),
    ("الذهب XAU/USD", "XAU/USD"),
    ("الفضة XAG/USD", "XAG/USD"),
    ("Bitcoin", "BTC/USD"),
    ("Ethereum", "ETH/USD"),
    ("Solana", "SOL/USD"),
]

FX_ONLY_MARKETS = MARKETS[:10]
QUICK_FX_GROUP_1 = MARKETS[:5]
QUICK_FX_GROUP_2 = MARKETS[5:10]

SCAN_GROUPS = {
    "MAIN": FX_ONLY_MARKETS[:7],
    "COMMODITIES": [
        ("EUR/GBP", "EUR/GBP"),
        ("EUR/JPY", "EUR/JPY"),
        ("GBP/JPY", "GBP/JPY"),
        ("الذهب XAU/USD", "XAU/USD"),
        ("الفضة XAG/USD", "XAG/USD"),
    ],
    "DIGITAL": MARKETS[12:],
    "USD_EUR_GBP": [
        ("EUR/USD", "EUR/USD"),
        ("GBP/USD", "GBP/USD"),
        ("USD/JPY", "USD/JPY"),
        ("AUD/USD", "AUD/USD"),
        ("USD/CAD", "USD/CAD"),
        ("USD/CHF", "USD/CHF"),
        ("EUR/GBP", "EUR/GBP"),
    ],
    "JPY_PAIRS": [
        ("USD/JPY", "USD/JPY"),
        ("EUR/JPY", "EUR/JPY"),
        ("GBP/JPY", "GBP/JPY"),
    ],
    "GOLD_SILVER": MARKETS[10:12],
}

SHORT_INTERVALS = ("1min", "5min")
LONG_INTERVALS = ("5min", "15min")

INTERVAL_LABELS = {
    "1min": "1د",
    "5min": "5د",
    "15min": "15د",
}

EXPIRIES = [
    ("5 دقائق", "5min"),
    ("دقيقة واحدة", "1min"),
    ("15 دقيقة", "15min"),
]

SECONDS = {
    "1min": 60,
    "5min": 300,
    "15min": 900,
}

QUICK_EXPIRIES = {
    "30s": ("30 ثانية", 30),
    "45s": ("45 ثانية", 45),
}

SOURCE = {
    "1min": ("1min", 60, 1),
    "5min": ("5min", 300, 1),
    "15min": ("15min", 900, 1),
}

CACHE = {}
CACHE_LOCK = threading.Lock()
API_LOCK = threading.Lock()
LAST_API_CALL = 0.0
HTTP_SESSION = requests.Session()

# =========================================================
# 4) قاعدة البيانات وسجل الإشارات
# =========================================================

def db_connect():
    con = sqlite3.connect(DB_PATH, timeout=20)
    con.execute("PRAGMA journal_mode=WAL;")
    return con


def init_db():
    with closing(db_connect()) as con, con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS signals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                symbol TEXT NOT NULL,
                expiry_interval TEXT NOT NULL,
                direction TEXT NOT NULL,
                entry_price REAL NOT NULL,
                score INTEGER NOT NULL,
                result TEXT DEFAULT 'PENDING',
                trade_started_at REAL,
                expiry_seconds INTEGER
            )
        """)

        cols = {
            row[1] for row in
            con.execute("PRAGMA table_info(signals)").fetchall()
        }

        if "trade_started_at" not in cols:
            con.execute("ALTER TABLE signals ADD COLUMN trade_started_at REAL")

        if "expiry_seconds" not in cols:
            con.execute("ALTER TABLE signals ADD COLUMN expiry_seconds INTEGER")


def save_signal(symbol, expiry, direction, price, score, expiry_seconds=None):
    sec = expiry_seconds if expiry_seconds is not None else SECONDS.get(expiry, 300)
    with closing(db_connect()) as con, con:
        cur = con.execute("""
            INSERT INTO signals
            (created_at, symbol, expiry_interval, direction,
             entry_price, score, result, expiry_seconds)
            VALUES (?, ?, ?, ?, ?, ?, 'PENDING', ?)
        """, (
            datetime.now(timezone.utc).isoformat(),
            symbol,
            expiry,
            direction,
            price,
            score,
            sec
        ))
        return cur.lastrowid


def start_trade(signal_id):
    with closing(db_connect()) as con, con:
        row = con.execute(
            "SELECT result, trade_started_at FROM signals WHERE id=?",
            (signal_id,)
        ).fetchone()

        if not row or row[0] != "PENDING" or row[1] is not None:
            return False

        con.execute(
            "UPDATE signals SET trade_started_at=? WHERE id=?",
            (time.time(), signal_id)
        )
        return True


def set_result(signal_id, result):
    with closing(db_connect()) as con, con:
        cur = con.execute("""
            UPDATE signals SET result=?
            WHERE id=? AND result='PENDING'
        """, (result, signal_id))
        return cur.rowcount > 0


def get_signal(signal_id):
    with closing(db_connect()) as con:
        return con.execute("""
            SELECT id, symbol, expiry_interval, direction,
                   entry_price, score, result, trade_started_at,
                   expiry_seconds
            FROM signals WHERE id=?
        """, (signal_id,)).fetchone()


def get_stats():
    with closing(db_connect()) as con:
        rows = con.execute(
            "SELECT result, COUNT(*) FROM signals GROUP BY result"
        ).fetchall()
    return {r: n for r, n in rows}

# =========================================================
# 5) API وبيانات الشموع مع الكاش وإعادة المحاولة
# =========================================================

def api_get(endpoint, params, retries=2):
    global LAST_API_CALL

    last_err = None
    for attempt in range(retries + 1):
        try:
            with API_LOCK:
                wait = 0.85 - (time.time() - LAST_API_CALL)
                if wait > 0:
                    time.sleep(wait)

                req_params = dict(params)
                req_params["apikey"] = API_KEY

                response = HTTP_SESSION.get(
                    f"{BASE_URL}/{endpoint}",
                    params=req_params,
                    timeout=20
                )
                LAST_API_CALL = time.time()

            if response.status_code == 429:
                if attempt < retries:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise ValueError("تجاوز حد طلبات Twelve Data (429)؛ انتظر قليلاً.")

            if response.status_code >= 500 and attempt < retries:
                time.sleep(1.0 * (attempt + 1))
                continue

            response.raise_for_status()
            data = response.json()

            if isinstance(data, dict) and (data.get("status") == "error" or "code" in data):
                raise ValueError(data.get("message", "خطأ من مزود البيانات"))

            return data
        except requests.RequestException as e:
            last_err = e
            if attempt < retries:
                time.sleep(1.0 * (attempt + 1))
                continue
            raise ValueError(f"تعذر الاتصال بمزود البيانات: {e}") from e

    raise ValueError(str(last_err) if last_err else "خطأ غير متوقع في API.")


def get_price(symbol):
    cache_key = ("PRICE", symbol)
    now = time.time()

    with CACHE_LOCK:
        cached = CACHE.get(cache_key)
        if cached and now - cached["time"] < PRICE_CACHE_TTL:
            return cached["price"]

    data = api_get("price", {"symbol": symbol})

    if "price" not in data:
        raise ValueError("لم يصل سعر صالح.")

    price = float(data["price"])
    if not math.isfinite(price) or price <= 0:
        raise ValueError("السعر المستلم غير صالح.")

    with CACHE_LOCK:
        CACHE[cache_key] = {"time": now, "price": price}

    return price


def parse_datetime(value):
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(value, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    raise ValueError("تنسيق وقت الشمعة غير معروف: " + str(value))


def aggregate_candles(candles, source_seconds, factor):
    target_seconds = source_seconds * factor
    groups = {}

    for c in candles:
        bucket = int(c["timestamp"] // target_seconds)
        groups.setdefault(bucket, []).append(c)

    result = []
    for group in groups.values():
        group = sorted(group, key=lambda x: x["timestamp"])
        if len(group) != factor:
            continue
        result.append({
            "timestamp": group[0]["timestamp"],
            "open": group[0]["open"],
            "high": max(x["high"] for x in group),
            "low": min(x["low"] for x in group),
            "close": group[-1]["close"],
        })

    return sorted(result, key=lambda x: x["timestamp"])


def get_candles(symbol, interval, limit=250):
    if interval not in SOURCE:
        raise ValueError("الفريم غير مدعوم.")

    key = ("CANDLES", symbol, interval, limit)
    now = time.time()

    with CACHE_LOCK:
        item = CACHE.get(key)
        if item and now - item["time"] < CACHE_TTL:
            return item["candles"]

    api_interval, source_seconds, factor = SOURCE[interval]
    outputsize = min(5000, max(limit * factor + 20, 150))

    data = api_get("time_series", {
        "symbol": symbol,
        "interval": api_interval,
        "outputsize": outputsize,
        "timezone": "UTC",
        "format": "JSON",
    })

    if "values" not in data or not data["values"]:
        raise ValueError("لا توجد شموع لهذا السوق.")

    fetch_now = time.time()
    candles = []

    for row in reversed(data["values"]):
        try:
            dt = parse_datetime(row["datetime"])
            c = {
                "timestamp": dt.timestamp(),
                "open": float(row["open"]),
                "high": float(row["high"]),
                "low": float(row["low"]),
                "close": float(row["close"]),
            }
            vals = [c["open"], c["high"], c["low"], c["close"]]
            if not all(math.isfinite(v) and v > 0 for v in vals):
                continue

            if c["timestamp"] + source_seconds <= fetch_now:
                candles.append(c)
        except (ValueError, TypeError, KeyError):
            continue

    if factor > 1:
        candles = aggregate_candles(candles, source_seconds, factor)

    candles = candles[-limit:]

    if len(candles) < 40:
        raise ValueError(
            f"جودة البيانات غير كافية للفريم {interval}: وصلت {len(candles)} شمعة فقط."
        )

    with CACHE_LOCK:
        CACHE[key] = {"time": fetch_now, "candles": candles}

    return candles

# =========================================================
# 6) المؤشرات الفنية
# =========================================================

def ema(values, period):
    if len(values) < period:
        return [None] * len(values)

    alpha = 2 / (period + 1)
    out = [sum(values[:period]) / period]

    for value in values[period:]:
        out.append(alpha * value + (1 - alpha) * out[-1])

    return [None] * (period - 1) + out


def rsi(values, period=14):
    if len(values) <= period:
        return 50.0

    changes = [values[i] - values[i - 1] for i in range(1, len(values))]
    gains = [max(x, 0) for x in changes]
    losses = [max(-x, 0) for x in changes]

    ag = sum(gains[:period]) / period
    al = sum(losses[:period]) / period

    for i in range(period, len(changes)):
        ag = (ag * (period - 1) + gains[i]) / period
        al = (al * (period - 1) + losses[i]) / period

    if ag == 0 and al == 0:
        return 50.0
    if al == 0:
        return 100.0
    if ag == 0:
        return 0.0

    rs = ag / al
    return 100 - 100 / (1 + rs)


def atr(candles, period=14):
    trs = []
    for i in range(1, len(candles)):
        c = candles[i]
        prev = candles[i - 1]["close"]
        trs.append(max(
            c["high"] - c["low"],
            abs(c["high"] - prev),
            abs(c["low"] - prev),
        ))

    if len(trs) < period:
        return 0.001

    val = sum(trs[:period]) / period
    for x in trs[period:]:
        val = (val * (period - 1) + x) / period

    return val


def adx(candles, period=14):
    if len(candles) < period * 2 + 2:
        return 0.0

    plus_dm, minus_dm, tr_list = [], [], []
    for i in range(1, len(candles)):
        c = candles[i]
        p = candles[i - 1]
        up = c["high"] - p["high"]
        down = p["low"] - c["low"]

        plus_dm.append(up if up > down and up > 0 else 0.0)
        minus_dm.append(down if down > up and down > 0 else 0.0)
        tr_list.append(max(
            c["high"] - c["low"],
            abs(c["high"] - p["close"]),
            abs(c["low"] - p["close"]),
        ))

    dx_values = []
    for i in range(period - 1, len(tr_list)):
        start = i - period + 1
        tr_sum = sum(tr_list[start:i + 1])
        if tr_sum <= 0:
            continue
        plus_di = 100 * sum(plus_dm[start:i + 1]) / tr_sum
        minus_di = 100 * sum(minus_dm[start:i + 1]) / tr_sum
        denom = plus_di + minus_di
        dx_values.append(100 * abs(plus_di - minus_di) / denom if denom else 0)

    if len(dx_values) < period:
        return 0.0

    return sum(dx_values[-period:]) / min(period, len(dx_values))

# =========================================================
# 7) توقيت الشمعة والاتجاه وهندسة الشموع والسيولة
# =========================================================

def candle_clock(interval, now=None):
    now = time.time() if now is None else now
    sec = SECONDS[interval]
    start = int(now // sec) * sec
    elapsed = int(now - start)
    remaining = max(0, sec - elapsed)
    return start, elapsed, remaining


def fmt_duration(seconds):
    seconds = max(0, int(seconds))
    m, s = divmod(seconds, 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def candle_timing_text(symbol, interval):
    now = time.time()
    start, elapsed, remaining = candle_clock(interval, now)

    now_utc = datetime.fromtimestamp(now, timezone.utc)
    now_sa = datetime.fromtimestamp(now, SAUDI_TZ)
    start_utc = datetime.fromtimestamp(start, timezone.utc)
    start_sa = datetime.fromtimestamp(start, SAUDI_TZ)
    close_utc = datetime.fromtimestamp(start + SECONDS[interval], timezone.utc)
    close_sa = datetime.fromtimestamp(start + SECONDS[interval], SAUDI_TZ)

    return (
        "🔄 تحديث توقيت الشمعة\n\n"
        f"السوق: {symbol}\n"
        f"الفريم: {INTERVAL_LABELS[interval]}\n\n"
        f"الوقت الحالي (السعودية): {now_sa.strftime('%H:%M:%S')}\n"
        f"الوقت الحالي (UTC): {now_utc.strftime('%H:%M:%S')}\n\n"
        f"افتتاح الشمعة (السعودية): {start_sa.strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"افتتاح الشمعة (UTC): {start_utc.strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"إغلاق الشمعة المتوقع (السعودية): {close_sa.strftime('%H:%M:%S')}\n"
        f"إغلاق الشمعة المتوقع (UTC): {close_utc.strftime('%H:%M:%S')}\n\n"
        f"⏳ المنقضي من الشمعة: {fmt_duration(elapsed)}\n"
        f"⌛ المتبقي لإغلاق الشمعة: {fmt_duration(remaining)}\n\n"
        "تنبيه: توقيت الشمعة محسوب زمنيًا، وقد تختلف حدود الشموع عن منصة EO."
    )


def trend_direction(candles):
    if len(candles) < 60:
        return "NEUTRAL"

    closes = [c["close"] for c in candles]
    e20 = ema(closes, 20)
    e50 = ema(closes, 50)

    if e20[-1] is None or e50[-1] is None or e20[-4] is None:
        return "NEUTRAL"

    slope = e20[-1] - e20[-4]

    if closes[-1] > e20[-1] > e50[-1] and slope >= 0:
        return "UP"
    if closes[-1] < e20[-1] < e50[-1] and slope <= 0:
        return "DOWN"

    return "NEUTRAL"


def candle_anatomy(candles, atr_val):
    curr = candles[-1]
    prev = candles[-2]

    rng = max(curr["high"] - curr["low"], 1e-12)
    body = abs(curr["close"] - curr["open"])
    body_ratio = body / rng
    close_pos = (curr["close"] - curr["low"]) / rng

    upper_wick = curr["high"] - max(curr["open"], curr["close"])
    lower_wick = min(curr["open"], curr["close"]) - curr["low"]
    upper_ratio = upper_wick / rng
    lower_ratio = lower_wick / rng

    bull_engulf = (
        curr["close"] > curr["open"]
        and prev["close"] < prev["open"]
        and curr["close"] >= prev["open"]
        and curr["open"] <= prev["close"]
    )
    bear_engulf = (
        curr["close"] < curr["open"]
        and prev["close"] > prev["open"]
        and curr["open"] >= prev["close"]
        and curr["close"] <= prev["open"]
    )

    bull_rejection = lower_ratio >= 0.45 and close_pos >= 0.62 and rng >= atr_val * 0.55
    bear_rejection = upper_ratio >= 0.45 and close_pos <= 0.38 and rng >= atr_val * 0.55

    recent_slice = candles[-21:-1] if len(candles) >= 21 else candles[:-1]
    swing_high = max(c["high"] for c in recent_slice)
    swing_low = min(c["low"] for c in recent_slice)

    bull_sweep_reclaim = (
        curr["low"] < swing_low
        and curr["close"] > swing_low
        and close_pos >= 0.58
    )
    bear_sweep_reclaim = (
        curr["high"] > swing_high
        and curr["close"] < swing_high
        and close_pos <= 0.42
    )

    near_resistance = (swing_high - curr["close"]) <= atr_val * 0.25 and curr["close"] < swing_high
    near_support = (curr["close"] - swing_low) <= atr_val * 0.25 and curr["close"] > swing_low

    return {
        "rng": rng,
        "body_ratio": body_ratio,
        "close_pos": close_pos,
        "upper_ratio": upper_ratio,
        "lower_ratio": lower_ratio,
        "bull_engulf": bull_engulf,
        "bear_engulf": bear_engulf,
        "bull_rejection": bull_rejection,
        "bear_rejection": bear_rejection,
        "bull_sweep_reclaim": bull_sweep_reclaim,
        "bear_sweep_reclaim": bear_sweep_reclaim,
        "near_resistance": near_resistance,
        "near_support": near_support,
    }

# =========================================================
# 8) محرك التحليل المزدوج + قفل اتجاه فريم 5د
# =========================================================

def get_profile(interval):
    return STRATEGY_PROFILES["SCALP"] if interval == "1min" else STRATEGY_PROFILES["TREND"]


def quality_label(net_score, min_score):
    if net_score >= min_score + 3:
        return "🔥 ممتازة جداً"
    if net_score >= min_score + 1:
        return "✅ قوية"
    return "⚖️ مرنة مقبولة"


def count_consecutive_candles(candles, direction):
    count = 0
    for c in reversed(candles[:-1]):
        if direction == "UP" and c["close"] > c["open"]:
            count += 1
        elif direction == "DOWN" and c["close"] < c["open"]:
            count += 1
        else:
            break
    return count


def pick_quick_expiry_and_tolerance(current_candle, atr_val, live_price, adx_val):
    rng = current_candle["high"] - current_candle["low"]
    impulsive = (rng > atr_val * 1.15) or (adx_val >= 27)
    expiry_key = "30s" if impulsive else "45s"
    _, expiry_sec = QUICK_EXPIRIES[expiry_key]
    max_slippage = max(atr_val * 0.35, live_price * 0.00012)
    return expiry_key, QUICK_EXPIRIES[expiry_key][0], expiry_sec, max_slippage


def quick_rank_key(item):
    res = item["res"]
    rsi_target = 58.0 if res["direction"] == "UP" else 42.0
    return (
        res["score"],
        -len(res["notes"]),
        -abs(res["live_diff_atr"]),
        -abs(res["rsi"] - rsi_target),
    )


def analyze(symbol, interval="5min", include_15m=True):
    profile = get_profile(interval)
    min_score = profile["min_score"]
    score_margin = profile.get("score_margin", 2)

    candles = get_candles(symbol, interval, limit=250)
    c5 = get_candles(symbol, "5min", limit=250) if interval != "5min" else candles
    c15 = get_candles(symbol, "15min", limit=250) if include_15m else None

    if len(candles) < 60:
        raise ValueError("الشموع غير كافية للتحليل.")

    closes = [c["close"] for c in candles]
    current = candles[-1]
    prev = candles[-2]

    e9 = ema(closes, 9)
    e21 = ema(closes, 21)
    e50 = ema(closes, 50)

    r = rsi(closes)
    a = atr(candles)
    dx = adx(candles)

    t5 = trend_direction(c5)
    t15 = trend_direction(c15) if c15 is not None else "SKIPPED"

    if a <= 0 or not math.isfinite(a):
        raise ValueError("قيمة ATR غير صالحة.")

    anatomy = candle_anatomy(candles, a)
    candle_range = anatomy["rng"]
    body_ratio = anatomy["body_ratio"]
    upper_ratio = anatomy["upper_ratio"]
    lower_ratio = anatomy["lower_ratio"]

    consec_up = count_consecutive_candles(candles, "UP")
    consec_down = count_consecutive_candles(candles, "DOWN")

    buy_pts = 0
    sell_pts = 0
    buy_penalties = 0
    sell_penalties = 0

    reasons_up = []
    reasons_down = []
    notes = []
    hard_blockers = []

    if dx > 45:
        hard_blockers.append(f"الزخم حاد جداً (ADX={dx:.1f})؛ يُمنع الدخول المتأخر")

    if include_15m:
        if t5 == "UP" and t15 == "UP":
            buy_pts += profile["w_mtf_align"]
            reasons_up.append("الفريمان 5د و15د صاعدان")
        elif (profile["require_15m_align"] and t15 == "UP" and t5 != "DOWN") or (
            not profile["require_15m_align"] and (t5 == "UP" or t15 == "UP")
        ):
            buy_pts += profile["w_mtf_single"]
            reasons_up.append("توافق جزئي إيجابي للفريمات الأكبر")

        if t5 == "DOWN" and t15 == "DOWN":
            sell_pts += profile["w_mtf_align"]
            reasons_down.append("الفريمان 5د و15د هابطان")
        elif (profile["require_15m_align"] and t15 == "DOWN" and t5 != "UP") or (
            not profile["require_15m_align"] and (t5 == "DOWN" or t15 == "DOWN")
        ):
            sell_pts += profile["w_mtf_single"]
            reasons_down.append("توافق جزئي سلبي للفريمات الأكبر")
    else:
        if t5 == "UP":
            buy_pts += profile["w_mtf_single"]
            reasons_up.append("فريم 5د صاعد")
        if t5 == "DOWN":
            sell_pts += profile["w_mtf_single"]
            reasons_down.append("فريم 5د هابط")

    ema_up = (
        e9[-1] is not None and e21[-1] is not None and e50[-1] is not None
        and e9[-1] > e21[-1] > e50[-1]
    )
    ema_down = (
        e9[-1] is not None and e21[-1] is not None and e50[-1] is not None
        and e9[-1] < e21[-1] < e50[-1]
    )
    ema9_slope = (e9[-1] - e9[-3]) if (e9[-1] is not None and e9[-3] is not None) else 0.0

    if ema_up:
        buy_pts += profile["w_ema"]
        reasons_up.append("ترتيب المتوسطات صاعد (EMA 9 > 21 > 50)")
        if ema9_slope > 0:
            buy_pts += 1
    if ema_down:
        sell_pts += profile["w_ema"]
        reasons_down.append("ترتيب المتوسطات هابط (EMA 9 < 21 < 50)")
        if ema9_slope < 0:
            sell_pts += 1

    if 50 <= r <= 68:
        buy_pts += profile["w_rsi"]
        reasons_up.append(f"زخم صاعد جيد RSI={r:.1f}")
    elif r > 68:
        buy_penalties += 1
        notes.append(f"امتداد شرائي مرتفع RSI={r:.1f}")

    if 32 <= r <= 50:
        sell_pts += profile["w_rsi"]
        reasons_down.append(f"زخم هابط جيد RSI={r:.1f}")
    elif r < 32:
        sell_penalties += 1
        notes.append(f"امتداد بيعي مرتفع RSI={r:.1f}")

    if 18 <= dx <= 38:
        buy_pts += profile["w_adx"]
        sell_pts += profile["w_adx"]
        reasons_up.append(f"قوة اتجاه مناسبة ADX={dx:.1f}")
        reasons_down.append(f"قوة اتجاه مناسبة ADX={dx:.1f}")
    elif dx > 38:
        notes.append(f"زخم حاد جداً؛ راقب التصحيح ADX={dx:.1f}")
    elif dx < 16:
        buy_penalties += 1
        sell_penalties += 1
        notes.append(f"سوق عرضي/تذبذب ADX={dx:.1f}")

    bull_candle_ok = (
        (current["close"] > current["open"] and body_ratio >= 0.35 and anatomy["close_pos"] >= 0.58)
        or anatomy["bull_engulf"]
        or anatomy["bull_rejection"]
        or anatomy["bull_sweep_reclaim"]
    )
    bear_candle_ok = (
        (current["close"] < current["open"] and body_ratio >= 0.35 and anatomy["close_pos"] <= 0.42)
        or anatomy["bear_engulf"]
        or anatomy["bear_rejection"]
        or anatomy["bear_sweep_reclaim"]
    )

    if bull_candle_ok:
        buy_pts += profile["w_candle"]
        if anatomy["bull_sweep_reclaim"]:
            buy_pts += profile["w_structure"]
            reasons_up.append("مصيدة سيولة سفلية واستعادة للقاع")
        elif anatomy["bull_engulf"]:
            reasons_up.append("شمعة ابتلاع شرائي مؤكدة")
        elif anatomy["bull_rejection"]:
            reasons_up.append("رفض سعري سفلي واضح مع إغلاق قوي")
        else:
            reasons_up.append("شمعة صاعدة بإغلاق قوي داخل المدى")
    elif upper_ratio >= 0.52:
        buy_penalties += 1
        notes.append("ظل علوي طويل يشير لضغط بيعي")

    if bear_candle_ok:
        sell_pts += profile["w_candle"]
        if anatomy["bear_sweep_reclaim"]:
            sell_pts += profile["w_structure"]
            reasons_down.append("مصيدة سيولة علوية واستعادة للقمة")
        elif anatomy["bear_engulf"]:
            reasons_down.append("شمعة ابتلاع بيعي مؤكدة")
        elif anatomy["bear_rejection"]:
            reasons_down.append("رفض سعري علوي واضح مع إغلاق ضعيف")
        else:
            reasons_down.append("شمعة هابطة بإغلاق ضعيف داخل المدى")
    elif lower_ratio >= 0.52:
        sell_penalties += 1
        notes.append("ظل سفلي طويل يشير لضغط شرائي")

    if anatomy["bull_rejection"] or anatomy["bull_sweep_reclaim"]:
        sell_penalties += 3
        notes.append("رفض/استعادة شرائية قوية تضعف البيع")

    if anatomy["bear_rejection"] or anatomy["bear_sweep_reclaim"]:
        buy_penalties += 3
        notes.append("رفض/استعادة بيعية قوية تضعف الشراء")

    if anatomy["near_resistance"]:
        buy_penalties += 1
        notes.append("السعر قريب من مقاومة لحظية")
    if anatomy["near_support"]:
        sell_penalties += 1
        notes.append("السعر قريب من دعم لحظي")

    if consec_up >= 4:
        buy_penalties += 1
        notes.append(f"سبقتها {consec_up} شموع صاعدة متتالية")
    if consec_down >= 4:
        sell_penalties += 1
        notes.append(f"سبقتها {consec_down} شموع هابطة متتالية")

    if prev["close"] > prev["open"] and current["close"] < current["open"]:
        buy_penalties += 1
    if prev["close"] < prev["open"] and current["close"] > current["open"]:
        sell_penalties += 1

    if candle_range > a * 2.4:
        hard_blockers.append("مدى الشمعة انفجاري جداً مقارنة بـ ATR")
    elif candle_range > a * 1.75:
        buy_penalties += 1
        sell_penalties += 1
        notes.append("حركة الشمعة أكبر من المعتاد")

    if e9[-1] is not None and abs(current["close"] - e9[-1]) / a > profile["max_ext_ema9_atr"]:
        buy_penalties += 1
        sell_penalties += 1
        notes.append("السعر ممتد بعيداً عن EMA9")

    live_price = get_price(symbol)
    live_diff_atr = (live_price - current["close"]) / a

    if abs(live_diff_atr) > profile["max_live_diff_atr"]:
        hard_blockers.append("السعر اللحظي ابتعد كثيراً عن إغلاق الشمعة")
    elif live_diff_atr < -0.35:
        buy_penalties += 1
        notes.append("تراجع لحظي مقابل الصعود")
    elif live_diff_atr > 0.35:
        sell_penalties += 1
        notes.append("ارتداد لحظي مقابل الهبوط")

    candle_start, elapsed, remaining = candle_clock(interval)
    if elapsed > SECONDS[interval] * 0.85:
        buy_penalties += 1
        sell_penalties += 1
        notes.append("الشمعة الحالية تقترب من الإغلاق")

    net_up = buy_pts - buy_penalties
    net_down = sell_pts - sell_penalties

    e21_val = e21[-1] if e21[-1] is not None else current["close"]
    price_above_e21 = live_price >= e21_val
    price_below_e21 = live_price <= e21_val

    htf_blocks_buy = (t5 == "DOWN") or (include_15m and t15 == "DOWN")
    htf_blocks_sell = (t5 == "UP") or (include_15m and t15 == "UP")

    direction = "WAIT"
    net_score = 0
    reasons = []

    can_buy = (
        not hard_blockers
        and not htf_blocks_buy
        and price_above_e21
        and r <= 70
        and net_up >= min_score
        and (net_up - net_down) >= score_margin
    )

    can_sell = (
        not hard_blockers
        and not htf_blocks_sell
        and price_below_e21
        and r >= 30
        and net_down >= min_score
        and (net_down - net_up) >= score_margin
    )

    if can_buy:
        direction = "UP"
        net_score = net_up
        reasons = reasons_up
    elif can_sell:
        direction = "DOWN"
        net_score = net_down
        reasons = reasons_down

    blockers = list(hard_blockers)
    if direction == "WAIT":
        if htf_blocks_buy and net_up >= min_score:
            blockers.append("الاتجاه الأكبر (5د/15د) هابط؛ يُمنع الشراء المعاكس")
        if htf_blocks_sell and net_down >= min_score:
            blockers.append("الاتجاه الأكبر (5د/15د) صاعد؛ يُمنع البيع المعاكس")
        if net_up >= min_score and not price_above_e21:
            blockers.append("السعر اللحظي تحت EMA21؛ لا تأكيد للشراء")
        if net_down >= min_score and not price_below_e21:
            blockers.append("السعر اللحظي فوق EMA21؛ لا تأكيد للبيع")
        if abs(net_up - net_down) < score_margin and max(net_up, net_down) >= min_score:
            blockers.append(f"فارق النقاط بين الاتجاهين أقل من ({score_margin})")
        if max(net_up, net_down) < min_score:
            blockers.append(
                f"صافي النقاط ({max(net_up, net_down)}) أقل من المطلوب ({min_score})"
            )
        blockers.extend(notes)

    q_key, q_label, q_sec, max_slippage = pick_quick_expiry_and_tolerance(
        current, a, live_price, dx
    )

    if direction == "UP":
        ema_order_text = "9 > 21 > 50" if ema_up else "غير مكتمل للصعود"
    elif direction == "DOWN":
        ema_order_text = "9 < 21 < 50" if ema_down else "غير مكتمل للهبوط"
    else:
        ema_order_text = "9 > 21 > 50" if ema_up else ("9 < 21 < 50" if ema_down else "غير مرتب")

    return {
        "direction": direction,
        "style_label": profile["name"],
        "price": live_price,
        "candle_close": current["close"],
        "live_diff_atr": live_diff_atr,
        "rsi": r,
        "adx": dx,
        "atr": a,
        "trend5": t5,
        "trend15": t15,
        "ema_order": ema_order_text,
        "buy_score": net_up,
        "sell_score": net_down,
        "score": net_score,
        "quality": quality_label(net_score, min_score) if direction != "WAIT" else "—",
        "reasons": reasons,
        "notes": notes,
        "blockers": blockers,
        "expiry": interval,
        "candle_start": candle_start,
        "elapsed": elapsed,
        "remaining": remaining,
        "quick_key": q_key,
        "quick_label": q_label,
        "quick_seconds": q_sec,
        "max_slippage": max_slippage,
    }

# =========================================================
# 9) الاختبار التاريخي المتوافق مع فريم 5د
# =========================================================

def backtest(symbol, interval="5min"):
    candles = get_candles(symbol, interval, limit=500)
    if len(candles) < 120:
        raise ValueError("لا توجد بيانات كافية للاختبار التاريخي.")

    profile = get_profile(interval)
    min_score = profile["min_score"]
    score_margin = profile.get("score_margin", 2)
    wins = losses = ties = trades = 0

    for i in range(100, len(candles) - 1):
        history = candles[:i + 1]
        close = [x["close"] for x in history]

        e9 = ema(close, 9)
        e21 = ema(close, 21)
        e50 = ema(close, 50)
        r = rsi(close)
        a = atr(history)
        dx = adx(history)
        curr = history[-1]
        prev = history[-2]
        t_hist = trend_direction(history)

        if a <= 0 or dx > 45:
            continue

        anatomy = candle_anatomy(history, a)
        rng = anatomy["rng"]
        if rng <= 0 or rng > a * 2.4 or not (16 <= dx <= 38):
            continue

        ema_up = e9[-1] is not None and e21[-1] is not None and e50[-1] is not None and e9[-1] > e21[-1] > e50[-1]
        ema_down = e9[-1] is not None and e21[-1] is not None and e50[-1] is not None and e9[-1] < e21[-1] < e50[-1]

        buy_pts = 0
        sell_pts = 0

        if ema_up:
            buy_pts += profile["w_ema"]
        if ema_down:
            sell_pts += profile["w_ema"]
        if 50 <= r <= 68:
            buy_pts += profile["w_rsi"]
        if 32 <= r <= 50:
            sell_pts += profile["w_rsi"]
        if 18 <= dx <= 38:
            buy_pts += profile["w_adx"]
            sell_pts += profile["w_adx"]

        bull_ok = (
            (curr["close"] > curr["open"] and anatomy["body_ratio"] >= 0.35 and anatomy["close_pos"] >= 0.58)
            or anatomy["bull_engulf"] or anatomy["bull_rejection"] or anatomy["bull_sweep_reclaim"]
        )
        bear_ok = (
            (curr["close"] < curr["open"] and anatomy["body_ratio"] >= 0.35 and anatomy["close_pos"] <= 0.42)
            or anatomy["bear_engulf"] or anatomy["bear_rejection"] or anatomy["bear_sweep_reclaim"]
        )

        if bull_ok:
            buy_pts += profile["w_candle"] + (profile["w_structure"] if anatomy["bull_sweep_reclaim"] else 0)
        if bear_ok:
            sell_pts += profile["w_candle"] + (profile["w_structure"] if anatomy["bear_sweep_reclaim"] else 0)

        if anatomy["bull_rejection"] or anatomy["bull_sweep_reclaim"]:
            sell_pts -= 3
        if anatomy["bear_rejection"] or anatomy["bear_sweep_reclaim"]:
            buy_pts -= 3
        if anatomy["near_resistance"]:
            buy_pts -= 1
        if anatomy["near_support"]:
            sell_pts -= 1
        if prev["close"] > prev["open"] and curr["close"] < curr["open"]:
            buy_pts -= 1
        if prev["close"] < prev["open"] and curr["close"] > curr["open"]:
            sell_pts -= 1

        e21_val = e21[-1] if e21[-1] is not None else curr["close"]
        direction = None
        if (
            t_hist != "DOWN"
            and curr["close"] >= e21_val
            and r <= 70
            and buy_pts >= min_score
            and (buy_pts - sell_pts) >= score_margin
        ):
            direction = "UP"
        elif (
            t_hist != "UP"
            and curr["close"] <= e21_val
            and r >= 30
            and sell_pts >= min_score
            and (sell_pts - buy_pts) >= score_margin
        ):
            direction = "DOWN"

        if not direction:
            continue

        trades += 1
        nxt = candles[i + 1]["close"]
        if nxt == curr["close"]:
            ties += 1
        elif (direction == "UP" and nxt > curr["close"]) or (direction == "DOWN" and nxt < curr["close"]):
            wins += 1
        else:
            losses += 1

    decided = wins + losses
    return {
        "trades": trades,
        "wins": wins,
        "losses": losses,
        "ties": ties,
        "winrate": (wins / decided * 100) if decided else 0,
    }

# =========================================================
# 10) قراءة الصور (OCR) ومقارنة السعر والفريم
# =========================================================

def extract_text_from_image_bytes(img_bytes: bytes) -> str:
    if not OCR_SPACE_API_KEY:
        return ""
    try:
        resp = HTTP_SESSION.post(
            "https://api.ocr.space/parse/image",
            files={"file": ("chart.png", img_bytes)},
            data={
                "apikey": OCR_SPACE_API_KEY,
                "language": "eng",
                "isOverlayRequired": False,
                "OCREngine": 2,
            },
            timeout=20,
        )
        resp.raise_for_status()
        payload = resp.json()
        parsed = payload.get("ParsedResults") or []
        if not parsed:
            return ""
        return (parsed[0].get("ParsedText") or "").strip()
    except Exception as e:
        logger.warning("OCR failed: %s", e)
        return ""


def parse_timeframe_from_text(text: str):
    t = text.lower()
    if re.search(r"\b(15m|15min|m15)\b", t) or "15د" in t:
        return "15min"
    if re.search(r"\b(5m|5min|m5)\b", t) or "5د" in t:
        return "5min"
    if re.search(r"\b(1m|1min|m1)\b", t) or "1د" in t:
        return "1min"
    return None


def parse_price_from_text(text: str, reference_price=None):
    candidates = []
    for raw in re.findall(r"\b\d{1,6}(?:[.,]\d{1,6})\b", text):
        try:
            val = float(raw.replace(",", "."))
            if math.isfinite(val) and val > 0:
                candidates.append(val)
        except ValueError:
            continue

    if not candidates:
        return None

    if reference_price and reference_price > 0:
        near = [
            v for v in candidates
            if abs(v - reference_price) / reference_price <= 0.05
        ]
        if near:
            return min(near, key=lambda v: abs(v - reference_price))

    return candidates[0]


def detect_symbol_from_text(text: str) -> str:
    upper = text.upper()
    for _, sym in MARKETS:
        if sym.upper() in upper or sym.replace("/", "") in upper:
            return sym
    if "XAU" in upper or "GOLD" in upper:
        return "XAU/USD"
    if "XAG" in upper or "SILVER" in upper:
        return "XAG/USD"
    return "EUR/JPY"


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    if not msg or not msg.photo:
        return

    if not OCR_SPACE_API_KEY:
        await msg.reply_text(
            "⚠️ لم يتم ضبط OCR_SPACE_API_KEY في متغيرات البيئة (Render).\n"
            "أضف المفتاح لتفعيل قراءة السعر والفريم تلقائياً من الصور، أو استخدم /compare للمقارنة اليدوية."
        )
        return

    status_msg = await msg.reply_text("🖼️ جاري قراءة السعر والفريم من الصورة ومقارنتهما...")

    try:
        photo = msg.photo[-1]
        tg_file = await photo.get_file()
        img_bytes = bytes(await tg_file.download_as_bytearray())

        ocr_text = await asyncio.to_thread(extract_text_from_image_bytes, img_bytes)
        if not ocr_text:
            await status_msg.edit_text("❌ تعذر استخراج نص واضح من الصورة. جرّب لقطة أقرب لمنطقة السعر والفريم.")
            return

        symbol = detect_symbol_from_text(ocr_text)
        interval = parse_timeframe_from_text(ocr_text) or "5min"

        market_price = await asyncio.to_thread(get_price, symbol)
        chart_price = parse_price_from_text(ocr_text, reference_price=market_price)

        if chart_price is None:
            await status_msg.edit_text(
                f"⚠️ تم التعرف على السوق ({symbol}) والفريم ({INTERVAL_LABELS[interval]})، "
                "لكن لم يظهر سعر رقمي واضح في الصورة للمقارنة."
            )
            return

        diff = market_price - chart_price
        pct_diff = abs(diff) / chart_price * 100.0

        if pct_diff > MAX_CHART_DIFF_PCT:
            await status_msg.edit_text(
                f"🛑 تم إيقاف الإشارة بسبب فرق السعر\n\n"
                f"السوق: {symbol} | الفريم: {INTERVAL_LABELS[interval]}\n"
                f"سعر الصورة: {chart_price:.8g}\n"
                f"سعر المزود: {market_price:.8g}\n"
                f"الفرق النسبي: {pct_diff:.4f}% (الحد: {MAX_CHART_DIFF_PCT:.4f}%)\n\n"
                "لا يُنصح بإرسال إشارة دخول عند وجود فجوة سعرية كبيرة."
            )
            return

        res = await asyncio.to_thread(analyze, symbol, interval, True)
        if res["direction"] == "WAIT":
            blockers_txt = "\n".join("• " + x for x in (res["blockers"] or ["الشروط غير مكتملة"]))
            await status_msg.edit_text(
                f"⚪ انتظار بعد مطابقة الصورة\n\n"
                f"السوق: {symbol} | الفريم: {INTERVAL_LABELS[interval]}\n"
                f"سعر الصورة: {chart_price:.8g} | المزود: {market_price:.8g}\n"
                f"الفرق النسبي: {pct_diff:.4f}%\n\n"
                f"{blockers_txt}"
            )
            return

        sid = await asyncio.to_thread(
            save_signal, symbol, interval, res["direction"], market_price, res["score"]
        )
        direction_text = "🟢 إشارة صعود" if res["direction"] == "UP" else "🔴 إشارة هبوط"

        await status_msg.edit_text(
            f"{direction_text} | {res['style_label']} (مطابق للصورة)\n"
            f"السوق: {symbol} | الفريم: {INTERVAL_LABELS[interval]}\n"
            f"سعر الصورة: {chart_price:.8g} | المزود: {market_price:.8g}\n"
            f"الفرق النسبي: {pct_diff:.4f}%\n"
            f"جودة الفرصة: {res['quality']} ({res['score']} نقاط)\n"
            f"رقم الإشارة: {sid}",
            reply_markup=signal_keyboard(sid, symbol, interval)
        )
    except Exception as e:
        logger.exception("Photo handling failed")
        await status_msg.edit_text(f"❌ تعذر معالجة الصورة: {str(e)[:250]}")

# =========================================================
# 11) واجهة تيليجرام والأزرار
# =========================================================

def main_keyboard():
    rows = []
    for i in range(0, len(MARKETS), 2):
        row = [InlineKeyboardButton(MARKETS[i][0], callback_data=f"M|{MARKETS[i][1]}")]
        if i + 1 < len(MARKETS):
            row.append(InlineKeyboardButton(MARKETS[i + 1][0], callback_data=f"M|{MARKETS[i + 1][1]}"))
        rows.append(row)

    rows.extend([
        [
            InlineKeyboardButton("⚡ سريع 1 (30ث/45ث) | 5", callback_data="SCAN_QUICK_FX_1"),
            InlineKeyboardButton("⚡ سريع 2 (30ث/45ث) | 5", callback_data="SCAN_QUICK_FX_2"),
        ],
        [InlineKeyboardButton("🔍 رئيسية [1د و5د] | 4م–8م", callback_data="SCAN1S")],
        [InlineKeyboardButton("🔍 سلع ومتقاطعات [1د و5د] | 4م–8م", callback_data="SCAN2S")],
        [InlineKeyboardButton("🔍 رقمية [1د و5د] | 24/7", callback_data="SCAN3S")],
        [InlineKeyboardButton("⭐ رئيسية [5د و15د] | 4م–8م", callback_data="SCAN1L")],
        [InlineKeyboardButton("⭐ سلع ومتقاطعات [5د و15د] | 4م–8م", callback_data="SCAN2L")],
        [InlineKeyboardButton("⭐ رقمية [5د و15د] | 24/7", callback_data="SCAN3L")],
        [InlineKeyboardButton("➕ 🔍 دولار ويورو وباوند [1د و5د] | 4م–8م", callback_data="SCAN4S")],
        [InlineKeyboardButton("➕ ⭐ دولار ويورو وباوند [5د و15د] | 4م–8م", callback_data="SCAN4L")],
        [InlineKeyboardButton("➕ 🔍 أزواج الين [1د و5د] | 8ص–12ظ و4م–8م", callback_data="SCAN5S")],
        [InlineKeyboardButton("➕ ⭐ أزواج الين [5د و15د] | 8ص–12ظ و4م–8م", callback_data="SCAN5L")],
        [InlineKeyboardButton("➕ 🔍 الذهب والفضة [1د و5د] | 4م–8م", callback_data="SCAN6S")],
        [InlineKeyboardButton("➕ ⭐ الذهب والفضة [5د و15د] | 4م–8م", callback_data="SCAN6L")],
        [InlineKeyboardButton("📊 الإحصائيات", callback_data="STATS")],
    ])

    return InlineKeyboardMarkup(rows)


def expiry_keyboard(symbol):
    rows = [
        [InlineKeyboardButton(f"⏱️ {label}", callback_data=f"E|{symbol}|{interval}")]
        for label, interval in EXPIRIES
    ]
    rows.append([InlineKeyboardButton("⬅️ الأسواق", callback_data="BACK")])
    return InlineKeyboardMarkup(rows)


def signal_keyboard(signal_id, symbol, interval):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔄 تحديث توقيت الشمعة", callback_data=f"CLOCK|{symbol}|{interval}")],
        [InlineKeyboardButton("▶️ بدأت الصفقة الآن", callback_data=f"TRADE|{signal_id}")],
        [InlineKeyboardButton("⬅️ الأسواق", callback_data="BACK")],
    ])


def clock_keyboard(symbol, interval):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔄 تحديث التوقيت مرة أخرى", callback_data=f"CLOCK|{symbol}|{interval}")],
        [InlineKeyboardButton("⬅️ الأسواق", callback_data="BACK")],
    ])


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(
        "🤖 بوت التحليل المزدوج (فحص يدوي — مضبوط على 5د)\n"
        "🧭 اتجاه 5د بقفل اتجاه صارم مع 15د وEMA21 وفارق حسم.\n"
        "🖼️ يمكنك إرسال لقطة شاشة لمقارنة السعر والفريم قبل الإشارة.\n\n"
        "الأوامر: /help",
        reply_markup=main_keyboard()
    )


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(
        "/start — القائمة\n"
        "/stats — الإحصائيات\n"
        "/result ID WIN — تسجيل فوز\n"
        "/result ID LOSS — تسجيل خسارة\n"
        "/result ID TIE — تسجيل تعادل\n"
        "/backtest EUR/USD 5min — اختبار تاريخي متوافق مع الفلاتر\n"
        "/compare EUR/USD 1.08500 — مقارنة السعر مع EO\n"
        "/timer ID — الوقت المتبقي للصفقة\n\n"
        "الفريمات المتاحة: 1min, 5min, 15min."
    )


async def compare_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if len(context.args) != 2:
        await update.effective_message.reply_text("الصيغة: /compare EUR/USD 1.08500")
        return

    try:
        symbol = context.args[0].upper()
        eo = float(context.args[1])
        if eo <= 0:
            raise ValueError("السعر يجب أن يكون أكبر من صفر.")

        market = await asyncio.to_thread(get_price, symbol)
        diff = market - eo
        pct = abs(diff) / eo * 100

        await update.effective_message.reply_text(
            f"السوق: {symbol}\n"
            f"سعر EO: {eo:.8g}\n"
            f"Twelve Data: {market:.8g}\n"
            f"الفرق: {diff:.8g}\n"
            f"الفرق النسبي: {pct:.5f}%"
        )
    except Exception as e:
        await update.effective_message.reply_text(f"تعذرت المقارنة: {str(e)[:250]}")


async def result_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if len(context.args) != 2:
        await update.effective_message.reply_text("الصيغة: /result 12 WIN\nWIN أو LOSS أو TIE")
        return

    try:
        sid = int(context.args[0])
        result = context.args[1].upper()
        if result not in ("WIN", "LOSS", "TIE"):
            raise ValueError("استخدم WIN أو LOSS أو TIE.")

        ok = await asyncio.to_thread(set_result, sid, result)
        await update.effective_message.reply_text(
            f"تم تسجيل الإشارة {sid}: {result}" if ok else "الإشارة غير موجودة أو سبق تسجيل نتيجتها."
        )
    except ValueError as e:
        await update.effective_message.reply_text(str(e))


async def stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    stats = await asyncio.to_thread(get_stats)
    wins = stats.get("WIN", 0)
    losses = stats.get("LOSS", 0)
    ties = stats.get("TIE", 0)
    pending = stats.get("PENDING", 0)
    decided = wins + losses
    rate = wins / decided * 100 if decided else 0

    await update.effective_message.reply_text(
        f"📊 سجل الإشارات\n\n"
        f"فوز: {wins}\n"
        f"خسارة: {losses}\n"
        f"تعادل: {ties}\n"
        f"معلقة: {pending}\n"
        f"نسبة الفوز بين الصفقات المحسومة: {rate:.1f}%"
    )


async def backtest_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if len(context.args) != 2:
        await update.effective_message.reply_text("الصيغة: /backtest EUR/USD 5min")
        return

    symbol = context.args[0].upper()
    interval = context.args[1]
    if interval not in SECONDS:
        await update.effective_message.reply_text("الفريم غير مدعوم. المتاح: 1min, 5min, 15min.")
        return

    await update.effective_message.reply_text("⏳ جاري الاختبار التاريخي...")
    try:
        res = await asyncio.to_thread(backtest, symbol, interval)
        await update.effective_message.reply_text(
            f"📈 اختبار تاريخي متوافق: {symbol} [{INTERVAL_LABELS[interval]}]\n\n"
            f"الإشارات المختبرة: {res['trades']}\n"
            f"فوز: {res['wins']}\n"
            f"خسارة: {res['losses']}\n"
            f"تعادل: {res['ties']}\n"
            f"نسبة الفوز: {res['winrate']:.1f}%"
        )
    except Exception as e:
        await update.effective_message.reply_text(f"تعذر الاختبار: {str(e)[:250]}")

# =========================================================
# 12) الفحص الجماعي اليدوي + فحص 30ث/45ث
# =========================================================

async def execute_quick_scan(query, markets, group_title):
    await query.edit_message_text(
        f"⚡ بدأ {group_title} (30ث / 45ث)\n\n"
        "النطاق: 5 أزواج عملات/متقاطعات\n"
        "الحد الأقصى للإرسال: أفضل صفقتين\n"
        "⏳ يجري جمع وترتيب الفرص..."
    )

    candidates = []
    errors = 0

    for name, symbol in markets:
        for interval in ("1min", "5min"):
            try:
                res = await asyncio.to_thread(analyze, symbol, interval, True)
                if res["direction"] not in ("UP", "DOWN"):
                    continue

                candidates.append({
                    "name": name,
                    "symbol": symbol,
                    "interval": interval,
                    "res": res,
                })
            except Exception as e:
                errors += 1
                logger.warning("Quick scan failed %s %s: %s", symbol, interval, e)

    candidates.sort(key=quick_rank_key, reverse=True)
    top_two = candidates[:2]

    now_sa = datetime.now(SAUDI_TZ).strftime("%H:%M:%S")
    sent_items = []

    for item in top_two:
        name = item["name"]
        symbol = item["symbol"]
        interval = item["interval"]
        res = item["res"]

        sid = await asyncio.to_thread(
            save_signal,
            symbol,
            res["quick_key"],
            res["direction"],
            res["price"],
            res["score"],
            res["quick_seconds"]
        )

        direction_text = "🟢 إشارة صعود" if res["direction"] == "UP" else "🔴 إشارة هبوط"
        notes_block = ""
        if res["notes"]:
            notes_block = "\nملاحظات:\n" + "\n".join("• " + n for n in res["notes"])

        msg = (
            f"{direction_text} | {res['quick_label']} (تنفيذ سريع)\n"
            f"السوق: {name}\n"
            f"مرجع التحليل: {INTERVAL_LABELS[interval]} | فريم 5د: {res['trend5']}\n"
            f"جودة الفرصة: {res['quality']} ({res['score']} نقاط)\n"
            f"السعر المرجعي: {res['price']:.8g}\n"
            f"الحد الأقصى للانحراف المسموح: ±{res['max_slippage']:.8g}\n"
            f"صلاحية الدخول: حتى {QUICK_VALIDITY_SEC} ثانية من {now_sa} (السعودية)\n"
            f"RSI: {res['rsi']:.1f} | ADX: {res['adx']:.1f}"
            f"{notes_block}\n\n"
            f"رقم الإشارة: {sid}\n"
            f"مدة الصفقة المقترحة: {res['quick_label']}"
        )
        sent_items.append((msg, signal_keyboard(sid, symbol, interval)))

    limit_note = " (أقصى 2)" if len(sent_items) == 2 else ""
    summary = (
        f"⚡ انتهى {group_title} (30ث / 45ث)\n\n"
        f"الأزواج المفحوصة: {len(markets)}\n"
        f"الفرص المؤهلة: {len(candidates)}\n"
        f"المرسلة فعلياً: {len(sent_items)}{limit_note}\n"
        f"الأخطاء أو البيانات غير المتاحة: {errors}\n\n"
        + (
            "👇 أفضل فرصة جاهزة للمراجعة."
            if len(sent_items) == 1
            else ("👇 أفضل فرصتين جاهزتين للمراجعة." if sent_items else "لا توجد فرص تحقق شروط الدقة والانحراف حالياً.")
        )
    )

    await query.edit_message_text(
        summary,
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("⬅️ الأسواق", callback_data="BACK")
        ]])
    )

    for msg, kb in sent_items:
        try:
            await query.message.reply_text(msg, reply_markup=kb)
        except Exception as e:
            logger.error("Could not send quick signal: %s", e)


async def execute_scan(query, markets, intervals, group_title):
    interval_text = "، ".join(INTERVAL_LABELS[x] for x in intervals)
    await query.edit_message_text(
        f"🔍 بدأ الفحص المزدوج\n\n"
        f"المجموعة: {group_title}\n"
        f"الفريمات: {interval_text}\n\n"
        "⏳ يجري فحص الأسواق..."
    )

    found = []
    errors = 0

    for name, symbol in markets:
        for interval in intervals:
            try:
                res = await asyncio.to_thread(analyze, symbol, interval, True)
                if res["direction"] not in ("UP", "DOWN"):
                    continue

                score = res["score"]
                sid = await asyncio.to_thread(
                    save_signal, symbol, interval, res["direction"], res["price"], score
                )

                direction_text = "🟢 إشارة صعود" if res["direction"] == "UP" else "🔴 إشارة هبوط"

                notes_block = ""
                if res["notes"]:
                    notes_block = "\nملاحظات:\n" + "\n".join("• " + n for n in res["notes"])

                message = (
                    f"{direction_text} | {res['style_label']}\n"
                    f"السوق: {name}\n"
                    f"الفريم: {INTERVAL_LABELS[interval]}\n"
                    f"جودة الفرصة: {res['quality']} ({score} نقاط)\n"
                    f"السعر: {res['price']:.8g}\n"
                    f"إغلاق آخر شمعة: {res['candle_close']:.8g}\n"
                    f"RSI: {res['rsi']:.1f} | ADX: {res['adx']:.1f}\n"
                    f"المتوسطات: {res['ema_order']}\n"
                    f"فريم 5د: {res['trend5']} // فريم 15د: {res['trend15']}\n"
                    f"{notes_block}\n\n"
                    f"⏳ المنقضي من الشمعة: {fmt_duration(res['elapsed'])}\n"
                    f"⌛ المتبقي لإغلاق الشمعة: {fmt_duration(res['remaining'])}\n\n"
                    f"رقم الإشارة: {sid}\n"
                    f"مدة الصفقة: {INTERVAL_LABELS[interval]}"
                )

                found.append({
                    "message": message,
                    "keyboard": signal_keyboard(sid, symbol, interval)
                })

            except Exception as e:
                errors += 1
                logger.warning("Scan failed %s %s: %s", symbol, interval, e)

    summary = (
        "🔎 انتهى الفحص المزدوج\n\n"
        f"المجموعة: {group_title}\n"
        f"الفريمات: {interval_text}\n"
        f"عدد الأسواق: {len(markets)}\n"
        f"عدد الإشارات المقبولة: {len(found)}\n"
        f"الأخطاء أو البيانات غير المتاحة: {errors}\n\n"
    )
    summary += (
        "👇 تفاصيل كل إشارة مرسلة في رسالة مستقلة."
        if found else
        "لم تظهر فرص تحقق الحد المطلوب من الدقة حالياً."
    )

    await query.edit_message_text(
        summary,
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("⬅️ الأسواق", callback_data="BACK")
        ]])
    )

    for item in found:
        try:
            await query.message.reply_text(
                item["message"],
                reply_markup=item["keyboard"]
            )
        except Exception as e:
            logger.error("Could not send signal message: %s", e)

# =========================================================
# 13) معالجة أزرار تيليجرام
# =========================================================

async def buttons(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data

    if data == "BACK":
        await query.edit_message_text("اختر السوق:", reply_markup=main_keyboard())
        return

    if data == "SCAN_QUICK_FX_1":
        await execute_quick_scan(query, QUICK_FX_GROUP_1, "الفحص السريع 1")
        return

    if data == "SCAN_QUICK_FX_2":
        await execute_quick_scan(query, QUICK_FX_GROUP_2, "الفحص السريع 2")
        return

    if data.startswith("CLOCK|"):
        parts = data.split("|")
        if len(parts) != 3:
            await query.message.reply_text("تعذر قراءة بيانات توقيت الشمعة.")
            return

        symbol, interval = parts[1], parts[2]
        if interval not in SECONDS:
            await query.message.reply_text("الفريم غير مدعوم.")
            return

        try:
            message = candle_timing_text(symbol, interval)
            await query.message.reply_text(message, reply_markup=clock_keyboard(symbol, interval))
        except Exception as e:
            logger.exception("Clock update failed")
            await query.message.reply_text(f"تعذر تحديث التوقيت: {str(e)[:200]}")
        return

    if data == "STATS":
        stats = await asyncio.to_thread(get_stats)
        wins = stats.get("WIN", 0)
        losses = stats.get("LOSS", 0)
        decided = wins + losses
        rate = wins / decided * 100 if decided else 0

        await query.edit_message_text(
            f"📊 النتائج\n"
            f"فوز: {wins}\n"
            f"خسارة: {losses}\n"
            f"تعادل: {stats.get('TIE', 0)}\n"
            f"معلقة: {stats.get('PENDING', 0)}\n"
            f"نسبة الفوز: {rate:.1f}%",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("⬅️ الأسواق", callback_data="BACK")
            ]])
        )
        return

    scan_config = {
        "SCAN1S": (SCAN_GROUPS["MAIN"], SHORT_INTERVALS, "العملات الرئيسية [1د و5د]"),
        "SCAN2S": (SCAN_GROUPS["COMMODITIES"], SHORT_INTERVALS, "السلع والمتقاطعات [1د و5د]"),
        "SCAN3S": (SCAN_GROUPS["DIGITAL"], SHORT_INTERVALS, "العملات الرقمية [1د و5د]"),
        "SCAN1L": (SCAN_GROUPS["MAIN"], LONG_INTERVALS, "العملات الرئيسية [5د و15د]"),
        "SCAN2L": (SCAN_GROUPS["COMMODITIES"], LONG_INTERVALS, "السلع والمتقاطعات [5د و15د]"),
        "SCAN3L": (SCAN_GROUPS["DIGITAL"], LONG_INTERVALS, "العملات الرقمية [5د و15د]"),
        "SCAN4S": (SCAN_GROUPS["USD_EUR_GBP"], SHORT_INTERVALS, "الدولار واليورو والباوند [1د و5د]"),
        "SCAN4L": (SCAN_GROUPS["USD_EUR_GBP"], LONG_INTERVALS, "الدولار واليورو والباوند [5د و15د]"),
        "SCAN5S": (SCAN_GROUPS["JPY_PAIRS"], SHORT_INTERVALS, "أزواج الين [1د و5د]"),
        "SCAN5L": (SCAN_GROUPS["JPY_PAIRS"], LONG_INTERVALS, "أزواج الين [5د و15د]"),
        "SCAN6S": (SCAN_GROUPS["GOLD_SILVER"], SHORT_INTERVALS, "الذهب والفضة [1د و5د]"),
        "SCAN6L": (SCAN_GROUPS["GOLD_SILVER"], LONG_INTERVALS, "الذهب والفضة [5د و15د]"),
    }

    if data in scan_config:
        markets, intervals, group_title = scan_config[data]
        await execute_scan(query, markets, intervals, group_title)
        return

    if data.startswith("TRADE|"):
        try:
            sid = int(data.split("|", 1)[1])
        except ValueError:
            await query.message.reply_text("رقم الإشارة غير صحيح.")
            return

        ok = await asyncio.to_thread(start_trade, sid)
        if not ok:
            await query.message.reply_text("لم يبدأ العداد: الإشارة غير موجودة أو بدأ عدادها سابقًا أو سُجلت نتيجتها.")
            return

        row = await asyncio.to_thread(get_signal, sid)
        if not row:
            return

        expiry_sec = row[8] or SECONDS.get(row[2], 300)
        now_sa = datetime.now(SAUDI_TZ).strftime("%H:%M:%S")
        duration_label = QUICK_EXPIRIES[row[2]][0] if row[2] in QUICK_EXPIRIES else INTERVAL_LABELS.get(row[2], row[2])

        await query.message.reply_text(
            f"▶️ بدأ عداد الصفقة رقم {sid}\n"
            f"السوق: {row[1]}\n"
            f"المدة: {duration_label}\n"
            f"وقت البداية (السعودية): {now_sa}\n"
            f"مدة الصفقة: {fmt_duration(expiry_sec)}\n\n"
            f"المتبقي: {fmt_duration(expiry_sec)}\n"
            f"استخدم /timer {sid} للتحقق من الوقت المتبقي."
        )
        return

    if data.startswith("M|"):
        symbol = data.split("|", 1)[1]
        await query.edit_message_text(
            f"السوق: {symbol}\nاختر مدة التحليل/الصفقة:",
            reply_markup=expiry_keyboard(symbol)
        )
        return

    if not data.startswith("E|"):
        return

    _, symbol, interval = data.split("|")
    await query.edit_message_text("⏳ يجري تحليل الشموع المكتملة...")

    try:
        res = await asyncio.to_thread(analyze, symbol, interval, True)
        start_dt = datetime.fromtimestamp(res["candle_start"], timezone.utc).strftime("%H:%M:%S UTC")

        if res["direction"] == "WAIT":
            message = (
                f"⚪ انتظار — لا دخول | {res['style_label']}\n"
                f"السوق: {symbol}\n"
                f"الفريم: {INTERVAL_LABELS[interval]}\n"
                f"السعر: {res['price']:.8g}\n"
                f"المتوسطات: {res['ema_order']}\n"
                f"فريم 5د: {res['trend5']} // فريم 15د: {res['trend15']}\n"
                f"RSI: {res['rsi']:.1f} | ADX: {res['adx']:.1f}\n\n"
                "أسباب الانتظار:\n"
                + "\n".join("• " + x for x in (res["blockers"] or ["الشروط غير مكتملة"]))
                + f"\n\nافتتاح الشمعة UTC: {start_dt}\n"
                f"المنقضي: {fmt_duration(res['elapsed'])}\n"
                f"المتبقي لإغلاق الشمعة: {fmt_duration(res['remaining'])}"
            )
            markup = InlineKeyboardMarkup([
                [InlineKeyboardButton("🔄 تحديث توقيت الشمعة", callback_data=f"CLOCK|{symbol}|{interval}")],
                [InlineKeyboardButton("⬅️ الأسواق", callback_data="BACK")]
            ])
        else:
            score = res["score"]
            sid = await asyncio.to_thread(
                save_signal, symbol, interval, res["direction"], res["price"], score
            )

            notes_part = ""
            if res["notes"]:
                notes_part = "\nملاحظات:\n" + "\n".join("• " + n for n in res["notes"])

            message = (
                f"{'🟢 إشارة صعود' if res['direction'] == 'UP' else '🔴 إشارة هبوط'} | {res['style_label']}\n"
                f"السوق: {symbol}\n"
                f"الفريم: {INTERVAL_LABELS[interval]}\n"
                f"جودة الفرصة: {res['quality']} ({score} نقاط)\n"
                f"السعر: {res['price']:.8g}\n"
                f"إغلاق آخر شمعة مكتملة: {res['candle_close']:.8g}\n"
                f"RSI: {res['rsi']:.1f} | ADX: {res['adx']:.1f}\n"
                f"ATR: {res['atr']:.8g}\n"
                f"المتوسطات: {res['ema_order']}\n"
                f"فريم 5د: {res['trend5']} // فريم 15د: {res['trend15']}\n\n"
                "أسباب القبول:\n"
                + "\n".join("• " + x for x in res["reasons"])
                + notes_part
                + f"\n\nافتتاح الشمعة UTC: {start_dt}\n"
                f"المنقضي: {fmt_duration(res['elapsed'])}\n"
                f"المتبقي لإغلاق الشمعة: {fmt_duration(res['remaining'])}\n\n"
                f"رقم الإشارة: {sid}"
            )
            markup = signal_keyboard(sid, symbol, interval)

        await query.edit_message_text(message, reply_markup=markup)

    except Exception as e:
        logger.exception("Analysis failed")
        await query.edit_message_text(
            f"❌ تعذر التحليل:\n{str(e)[:350]}",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("⬅️ الأسواق", callback_data="BACK")
            ]])
        )

# =========================================================
# 14) عداد انتهاء الصفقة
# =========================================================

async def timer_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if len(context.args) != 1:
        await update.effective_message.reply_text("الصيغة: /timer 12")
        return

    try:
        sid = int(context.args[0])
        row = await asyncio.to_thread(get_signal, sid)
        if not row:
            await update.effective_message.reply_text("رقم الإشارة غير موجود.")
            return

        started = row[7]
        if started is None:
            await update.effective_message.reply_text("لم يبدأ عداد الصفقة. اضغط «بدأت الصفقة الآن».")
            return

        duration = row[8] or SECONDS.get(row[2], 300)
        remaining = max(0, int(duration - (time.time() - started)))

        await update.effective_message.reply_text(
            f"⏱️ الصفقة رقم {sid}\n"
            f"السوق: {row[1]}\n"
            f"المدة الأصلية: {fmt_duration(duration)}\n"
            f"المتبقي: {fmt_duration(remaining)}\n"
            + ("انتهت المدة المحددة." if remaining == 0 else "العداد تقريبي.")
        )
    except ValueError:
        await update.effective_message.reply_text("رقم الإشارة غير صحيح.")


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    logger.error("Telegram update error", exc_info=context.error)

# =========================================================
# 15) تشغيل البوت
# =========================================================

def main():
    init_db()
    app = ApplicationBuilder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("compare", compare_cmd))
    app.add_handler(CommandHandler("result", result_cmd))
    app.add_handler(CommandHandler("stats", stats_cmd))
    app.add_handler(CommandHandler("backtest", backtest_cmd))
    app.add_handler(CommandHandler("timer", timer_cmd))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_handler(CallbackQueryHandler(buttons))
    app.add_error_handler(error_handler)

    logger.info("Dual-Profile EO Signal Bot started (5min tuned + photo OCR).")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
