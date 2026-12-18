import os
import time
import math
import sqlite3
import logging
import asyncio
import threading
from datetime import datetime, timezone, timedelta
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

import requests
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    ApplicationBuilder, CommandHandler,
    CallbackQueryHandler, ContextTypes
)

# =========================================================
# EO SmartBot V2 - Manual Signal Mode
# =========================================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
API_KEY = os.getenv("TWELVE_DATA_API_KEY", "").strip()

if not BOT_TOKEN:
    raise RuntimeError("أضف BOT_TOKEN إلى Environment Variables في Render.")
if not API_KEY:
    raise RuntimeError("أضف TWELVE_DATA_API_KEY إلى Environment Variables في Render.")

BASE_URL = "https://api.twelvedata.com"
DB_PATH = os.getenv("DB_PATH", "trading_signals.db")
CACHE_TTL = 25
SAUDI_TZ = timezone(timedelta(hours=3))

# حد التوافق الفني من 100، وليس احتمال ربح.
MIN_ALIGNMENT_SCORE = 62
MIN_SCORE_GAP = 10
MIN_DIRECTION_CONFIRMATIONS = 3

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
logger = logging.getLogger("EO_SmartBot_V2")


# =========================================================
# Render health server
# =========================================================

class SimpleHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"EO SmartBot V2 is running (manual signal mode)."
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
# Markets and intervals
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

SCAN_GROUPS = {
    "MAIN": MARKETS[:7],
    "COMMODITIES": MARKETS[7:12],
    "DIGITAL": MARKETS[12:],
    "USD_EUR_GBP": [
        ("EUR/USD", "EUR/USD"), ("GBP/USD", "GBP/USD"),
        ("USD/JPY", "USD/JPY"), ("AUD/USD", "AUD/USD"),
        ("USD/CAD", "USD/CAD"), ("USD/CHF", "USD/CHF"),
        ("EUR/GBP", "EUR/GBP"),
    ],
    "JPY_PAIRS": [
        ("USD/JPY", "USD/JPY"), ("EUR/JPY", "EUR/JPY"),
        ("GBP/JPY", "GBP/JPY"),
    ],
    "GOLD_SILVER": [
        ("الذهب XAU/USD", "XAU/USD"), ("الفضة XAG/USD", "XAG/USD"),
    ],
}

SHORT_INTERVALS = ("1min", "5min")
LONG_INTERVALS = ("5min", "15min")

INTERVAL_LABELS = {"1min": "1د", "5min": "5د", "15min": "15د"}
EXPIRIES = [
    ("دقيقة واحدة", "1min"),
    ("5 دقائق", "5min"),
    ("15 دقيقة", "15min"),
]
SECONDS = {"1min": 60, "5min": 300, "15min": 900}
SOURCE = {
    "1min": ("1min", 60, 1),
    "5min": ("5min", 300, 1),
    "15min": ("15min", 900, 1),
}

CACHE = {}
CACHE_LOCK = threading.Lock()
API_LOCK = threading.Lock()
LAST_API_CALL = 0.0


# =========================================================
# SQLite signal journal
# =========================================================

def db_connect():
    return sqlite3.connect(DB_PATH, timeout=20)


def init_db():
    with db_connect() as con:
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
            row[1] for row in con.execute("PRAGMA table_info(signals)").fetchall()
        }
        if "trade_started_at" not in cols:
            con.execute("ALTER TABLE signals ADD COLUMN trade_started_at REAL")
        if "expiry_seconds" not in cols:
            con.execute("ALTER TABLE signals ADD COLUMN expiry_seconds INTEGER")
        con.commit()


def save_signal(symbol, expiry, direction, price, score):
    with db_connect() as con:
        cur = con.execute("""
            INSERT INTO signals
            (created_at, symbol, expiry_interval, direction, entry_price,
             score, result, expiry_seconds)
            VALUES (?, ?, ?, ?, ?, ?, 'PENDING', ?)
        """, (
            datetime.now(timezone.utc).isoformat(),
            symbol, expiry, direction, price, score, SECONDS[expiry]
        ))
        con.commit()
        return cur.lastrowid


def start_trade(signal_id):
    with db_connect() as con:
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
        con.commit()
        return True


def set_result(signal_id, result):
    with db_connect() as con:
        cur = con.execute("""
            UPDATE signals SET result=?
            WHERE id=? AND result='PENDING'
        """, (result, signal_id))
        con.commit()
        return cur.rowcount > 0


def get_signal(signal_id):
    with db_connect() as con:
        return con.execute("""
            SELECT id, symbol, expiry_interval, direction, entry_price,
                   score, result, trade_started_at, expiry_seconds
            FROM signals WHERE id=?
        """, (signal_id,)).fetchone()


def get_stats():
    with db_connect() as con:
        rows = con.execute(
            "SELECT result, COUNT(*) FROM signals GROUP BY result"
        ).fetchall()
    return {r: n for r, n in rows}


# =========================================================
# Twelve Data API and completed candles
# =========================================================

def api_get(endpoint, params):
    global LAST_API_CALL
    with API_LOCK:
        wait = 0.85 - (time.time() - LAST_API_CALL)
        if wait > 0:
            time.sleep(wait)
        request_params = dict(params)
        request_params["apikey"] = API_KEY
        response = requests.get(
            f"{BASE_URL}/{endpoint}",
            params=request_params,
            timeout=20
        )
        LAST_API_CALL = time.time()

    if response.status_code == 429:
        raise ValueError("تجاوز حد طلبات Twelve Data؛ انتظر قليلاً ثم أعد المحاولة.")
    response.raise_for_status()
    data = response.json()
    if data.get("status") == "error" or "code" in data:
        raise ValueError(data.get("message", "خطأ من مزود البيانات"))
    return data


def get_price(symbol):
    cache_key = ("PRICE", symbol)
    now = time.time()
    with CACHE_LOCK:
        cached = CACHE.get(cache_key)
        if cached and now - cached["time"] < 8:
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
            continue
    raise ValueError("تنسيق وقت الشمعة غير معروف: " + str(value))


def get_candles(symbol, interval, limit=250):
    if interval not in SOURCE:
        raise ValueError("الفريم غير مدعوم.")

    key = ("CANDLES", symbol, interval, limit)
    now = time.time()
    with CACHE_LOCK:
        cached = CACHE.get(key)
        if cached and now - cached["time"] < CACHE_TTL:
            return cached["candles"]

    api_interval, source_seconds, _ = SOURCE[interval]
    outputsize = min(5000, max(limit + 20, 150))
    data = api_get("time_series", {
        "symbol": symbol,
        "interval": api_interval,
        "outputsize": outputsize,
        "timezone": "UTC",
        "format": "JSON",
    })

    if "values" not in data or not data["values"]:
        raise ValueError("لا توجد شموع لهذا السوق.")

    now = time.time()
    candles = []
    # Twelve Data returns newest first; normalize to oldest first.
    for item in reversed(data["values"]):
        try:
            dt = parse_datetime(item["datetime"])
            candle = {
                "timestamp": dt.timestamp(),
                "open": float(item["open"]),
                "high": float(item["high"]),
                "low": float(item["low"]),
                "close": float(item["close"]),
            }
            vals = [
                candle["open"], candle["high"],
                candle["low"], candle["close"]
            ]
            if not all(math.isfinite(v) and v > 0 for v in vals):
                continue
            if candle["high"] < max(candle["open"], candle["close"]):
                continue
            if candle["low"] > min(candle["open"], candle["close"]):
                continue
            # Exclude any candle that has not fully closed.
            if candle["timestamp"] + source_seconds <= now:
                candles.append(candle)
        except (ValueError, TypeError, KeyError):
            continue

    candles = candles[-limit:]
    if len(candles) < 60:
        raise ValueError(
            f"جودة البيانات غير كافية للفريم {interval}: "
            f"وصلت {len(candles)} شمعة مكتملة فقط."
        )

    with CACHE_LOCK:
        CACHE[key] = {"time": now, "candles": candles}
    return candles


# =========================================================
# Technical indicators
# =========================================================

def ema(values, period):
    if len(values) < period:
        return [None] * len(values)
    alpha = 2 / (period + 1)
    seed = sum(values[:period]) / period
    out = [seed]
    for value in values[period:]:
        out.append(alpha * value + (1 - alpha) * out[-1])
    return [None] * (period - 1) + out


def rsi(values, period=14):
    if len(values) <= period:
        return 50.0
    changes = [values[i] - values[i - 1] for i in range(1, len(values))]
    gains = [max(x, 0) for x in changes]
    losses = [max(-x, 0) for x in changes]
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for i in range(period, len(changes)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
    if avg_gain == 0 and avg_loss == 0:
        return 50.0
    if avg_loss == 0:
        return 100.0
    if avg_gain == 0:
        return 0.0
    rs = avg_gain / avg_loss
    return 100 - (100 / (1 + rs))


def atr(candles, period=14):
    trs = []
    for i in range(1, len(candles)):
        c = candles[i]
        prev_close = candles[i - 1]["close"]
        trs.append(max(
            c["high"] - c["low"],
            abs(c["high"] - prev_close),
            abs(c["low"] - prev_close)
        ))
    if len(trs) < period:
        return 0.0
    value = sum(trs[:period]) / period
    for item in trs[period:]:
        value = (value * (period - 1) + item) / period
    return value


def macd(values, fast=12, slow=26, signal=9):
    if len(values) < slow + signal + 5:
        return 0.0, 0.0, 0.0
    fast_ema = ema(values, fast)
    slow_ema = ema(values, slow)
    line = [
        fast_ema[i] - slow_ema[i]
        if fast_ema[i] is not None and slow_ema[i] is not None
        else None
        for i in range(len(values))
    ]
    valid = [x for x in line if x is not None]
    signal_line = ema(valid, signal)
    if not signal_line or signal_line[-1] is None:
        return 0.0, 0.0, 0.0
    macd_line = valid[-1]
    sig = signal_line[-1]
    return macd_line, sig, macd_line - sig


def adx_details(candles, period=14):
    """Wilder-smoothed ADX, +DI and -DI."""
    if len(candles) < period * 2 + 2:
        return {"adx": 0.0, "plus_di": 0.0, "minus_di": 0.0}

    tr_values, plus_dm, minus_dm = [], [], []
    for i in range(1, len(candles)):
        c, p = candles[i], candles[i - 1]
        up_move = c["high"] - p["high"]
        down_move = p["low"] - c["low"]
        plus_dm.append(up_move if up_move > down_move and up_move > 0 else 0.0)
        minus_dm.append(down_move if down_move > up_move and down_move > 0 else 0.0)
        tr_values.append(max(
            c["high"] - c["low"],
            abs(c["high"] - p["close"]),
            abs(c["low"] - p["close"])
        ))

    sm_tr = sum(tr_values[:period])
    sm_plus = sum(plus_dm[:period])
    sm_minus = sum(minus_dm[:period])
    dx_values = []
    last_plus = last_minus = 0.0

    for i in range(period - 1, len(tr_values)):
        if i >= period:
            sm_tr = sm_tr - sm_tr / period + tr_values[i]
            sm_plus = sm_plus - sm_plus / period + plus_dm[i]
            sm_minus = sm_minus - sm_minus / period + minus_dm[i]
        if sm_tr <= 0:
            continue
        last_plus = 100 * sm_plus / sm_tr
        last_minus = 100 * sm_minus / sm_tr
        total = last_plus + last_minus
        dx_values.append(
            100 * abs(last_plus - last_minus) / total if total else 0.0
        )

    if len(dx_values) < period:
        return {
            "adx": 0.0, "plus_di": last_plus, "minus_di": last_minus
        }

    adx_value = sum(dx_values[:period]) / period
    for dx in dx_values[period:]:
        adx_value = (adx_value * (period - 1) + dx) / period

    return {
        "adx": adx_value,
        "plus_di": last_plus,
        "minus_di": last_minus
    }


def candle_patterns(candles):
    """Patterns from the last fully closed candle and its predecessor."""
    if len(candles) < 3:
        return {
            "bullish": False, "bearish": False, "patterns": [],
            "body_ratio": 0.0, "upper_ratio": 0.0, "lower_ratio": 0.0
        }

    c, p = candles[-1], candles[-2]
    candle_range = c["high"] - c["low"]
    if candle_range <= 0:
        return {
            "bullish": False, "bearish": False, "patterns": [],
            "body_ratio": 0.0, "upper_ratio": 0.0, "lower_ratio": 0.0
        }

    body = abs(c["close"] - c["open"])
    upper = c["high"] - max(c["open"], c["close"])
    lower = min(c["open"], c["close"]) - c["low"]
    body_ratio = body / candle_range
    upper_ratio = upper / candle_range
    lower_ratio = lower / candle_range

    bullish = bearish = False
    patterns = []

    if (
        p["close"] < p["open"] and c["close"] > c["open"]
        and c["open"] <= p["close"] and c["close"] >= p["open"]
    ):
        bullish = True
        patterns.append("ابتلاع شرائي")

    if (
        p["close"] > p["open"] and c["close"] < c["open"]
        and c["open"] >= p["close"] and c["close"] <= p["open"]
    ):
        bearish = True
        patterns.append("ابتلاع بيعي")

    if lower_ratio >= 0.55 and upper_ratio <= 0.20 and body_ratio <= 0.35:
        bullish = True
        patterns.append("مطرقة / رفض سعري سفلي")

    if upper_ratio >= 0.55 and lower_ratio <= 0.20 and body_ratio <= 0.35:
        bearish = True
        patterns.append("شهاب / رفض سعري علوي")

    if c["close"] > c["open"] and body_ratio >= 0.70:
        bullish = True
        patterns.append("شمعة زخم صاعدة")

    if c["close"] < c["open"] and body_ratio >= 0.70:
        bearish = True
        patterns.append("شمعة زخم هابطة")

    if body_ratio <= 0.10:
        patterns.append("دوجي - تردد السوق")

    return {
        "bullish": bullish,
        "bearish": bearish,
        "patterns": patterns,
        "body_ratio": body_ratio,
        "upper_ratio": upper_ratio,
        "lower_ratio": lower_ratio
    }


def market_structure(candles, lookback=60):
    """Nearest confirmed local swing support and resistance."""
    recent = candles[-lookback:]
    supports, resistances = [], []

    # Exclude the two newest candles from pivot confirmation.
    for i in range(2, len(recent) - 2):
        c = recent[i]
        if (
            c["low"] < recent[i - 1]["low"]
            and c["low"] < recent[i - 2]["low"]
            and c["low"] <= recent[i + 1]["low"]
            and c["low"] <= recent[i + 2]["low"]
        ):
            supports.append(c["low"])
        if (
            c["high"] > recent[i - 1]["high"]
            and c["high"] > recent[i - 2]["high"]
            and c["high"] >= recent[i + 1]["high"]
            and c["high"] >= recent[i + 2]["high"]
        ):
            resistances.append(c["high"])

    price = recent[-1]["close"]
    below = [x for x in supports if x < price]
    above = [x for x in resistances if x > price]
    return {
        "support": max(below) if below else None,
        "resistance": min(above) if above else None
    }


def rsi_divergence(candles, period=14):
    """Simple swing-based RSI divergence; used as supporting evidence only."""
    if len(candles) < 50:
        return "NONE"

    closes = [x["close"] for x in candles]
    rsi_values = [None] * len(closes)
    for i in range(period + 1, len(closes) + 1):
        rsi_values[i - 1] = rsi(closes[:i], period)

    low_pivots, high_pivots = [], []
    start = max(2, len(candles) - 35)
    end = len(candles) - 2

    for i in range(start, end):
        if (
            candles[i]["low"] < candles[i - 1]["low"]
            and candles[i]["low"] <= candles[i + 1]["low"]
        ):
            low_pivots.append(i)
        if (
            candles[i]["high"] > candles[i - 1]["high"]
            and candles[i]["high"] >= candles[i + 1]["high"]
        ):
            high_pivots.append(i)

    if len(low_pivots) >= 2:
        i1, i2 = low_pivots[-2:]
        if (
            candles[i2]["low"] < candles[i1]["low"]
            and rsi_values[i1] is not None
            and rsi_values[i2] is not None
            and rsi_values[i2] > rsi_values[i1] + 3
        ):
            return "BULLISH"

    if len(high_pivots) >= 2:
        i1, i2 = high_pivots[-2:]
        if (
            candles[i2]["high"] > candles[i1]["high"]
            and rsi_values[i1] is not None
            and rsi_values[i2] is not None
            and rsi_values[i2] < rsi_values[i1] - 3
        ):
            return "BEARISH"

    return "NONE"


def trend_direction(candles):
    if len(candles) < 60:
        return "NEUTRAL"
    closes = [c["close"] for c in candles]
    e20, e50 = ema(closes, 20), ema(closes, 50)
    if e20[-1] is None or e50[-1] is None:
        return "NEUTRAL"

    slope = e20[-1] - e20[-4]
    prior_slope = e20[-4] - e20[-7]

    if closes[-1] > e20[-1] > e50[-1] and slope > 0 and prior_slope >= 0:
        return "UP"
    if closes[-1] < e20[-1] < e50[-1] and slope < 0 and prior_slope <= 0:
        return "DOWN"
    return "NEUTRAL"


# =========================================================
# Candle clock helpers
# =========================================================

def candle_clock(interval, now=None):
    now = time.time() if now is None else now
    sec = SECONDS[interval]
    start = int(now // sec) * sec
    elapsed = int(now - start)
    return start, elapsed, max(0, sec - elapsed)


def fmt_duration(seconds):
    seconds = max(0, int(seconds))
    minutes, secs = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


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
        f"السوق: {symbol}\nالفريم: {INTERVAL_LABELS[interval]}\n\n"
        f"الوقت الحالي (السعودية): {now_sa.strftime('%H:%M:%S')}\n"
        f"الوقت الحالي (UTC): {now_utc.strftime('%H:%M:%S')}\n"
        f"افتتاح الشمعة (السعودية): {start_sa.strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"افتتاح الشمعة (UTC): {start_utc.strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"إغلاق الشمعة المتوقع (السعودية): {close_sa.strftime('%H:%M:%S')}\n"
        f"إغلاق الشمعة المتوقع (UTC): {close_utc.strftime('%H:%M:%S')}\n\n"
        f"⏳ المنقضي: {fmt_duration(elapsed)}\n"
        f"⌛ المتبقي: {fmt_duration(remaining)}\n\n"
        "تنبيه: توقيت Twelve Data قد يختلف عن حدود الشموع في EO."
    )


# =========================================================
# V2 analysis engine
# =========================================================

def quality_label(score):
    if score >= 85:
        return "🔥 توافق فني مرتفع جداً"
    if score >= 75:
        return "✅ توافق فني مرتفع"
    if score >= MIN_ALIGNMENT_SCORE:
        return "⚖️ توافق فني مقبول"
    return "غير كافٍ"


def analyze(symbol, interval):
    if interval not in SECONDS:
        raise ValueError("الفريم غير مدعوم.")

    # Use only fully closed candles for all technical calculations.
    candles = get_candles(symbol, interval, limit=250)
    c1 = get_candles(symbol, "1min", limit=250)
    c5 = get_candles(symbol, "5min", limit=250)
    c15 = get_candles(symbol, "15min", limit=250)

    if min(len(candles), len(c1), len(c5), len(c15)) < 60:
        raise ValueError("بيانات الفريمات غير كافية للتحليل.")

    current = candles[-1]
    closes = [x["close"] for x in candles]
    e9, e21, e50 = ema(closes, 9), ema(closes, 21), ema(closes, 50)

    r = rsi(closes)
    r_previous = rsi(closes[:-1])
    a = atr(candles)
    if not math.isfinite(a) or a <= 0:
        raise ValueError("ATR غير صالح.")

    adx_data = adx_details(candles)
    dx = adx_data["adx"]
    plus_di = adx_data["plus_di"]
    minus_di = adx_data["minus_di"]

    t1, t5, t15 = (
        trend_direction(c1),
        trend_direction(c5),
        trend_direction(c15)
    )

    live_price = get_price(symbol)
    if not math.isfinite(live_price) or live_price <= 0:
        raise ValueError("السعر اللحظي غير صالح.")

    patterns = candle_patterns(candles)
    structure = market_structure(candles)
    divergence = rsi_divergence(candles)
    macd_line, macd_signal, macd_hist = macd(closes)
    _, _, prior_macd_hist = macd(closes[:-1])

    buy = 0
    sell = 0
    reasons_up, reasons_down, notes, blockers = [], [], [], []

    # 1. Multi-timeframe trend agreement.
    trends = [t1, t5, t15]
    up_count, down_count = trends.count("UP"), trends.count("DOWN")
    buy += up_count * 10
    sell += down_count * 10

    if up_count >= 2:
        reasons_up.append("توافق اتجاهي صاعد في الفريمات")
    if down_count >= 2:
        reasons_down.append("توافق اتجاهي هابط في الفريمات")
    if up_count == 3:
        buy += 5
        reasons_up.append("الفريمات الثلاثة صاعدة")
    if down_count == 3:
        sell += 5
        reasons_down.append("الفريمات الثلاثة هابطة")

    # 2. EMA alignment and fresh cross.
    if all(x[-1] is not None and x[-2] is not None for x in (e9, e21, e50)):
        if e9[-1] > e21[-1] > e50[-1]:
            buy += 12
            reasons_up.append("ترتيب المتوسطات إيجابي 9 > 21 > 50")
        elif e9[-1] < e21[-1] < e50[-1]:
            sell += 12
            reasons_down.append("ترتيب المتوسطات سلبي 9 < 21 < 50")

        if e9[-2] <= e21[-2] and e9[-1] > e21[-1]:
            buy += 5
            reasons_up.append("تقاطع صاعد EMA9/21")
        elif e9[-2] >= e21[-2] and e9[-1] < e21[-1]:
            sell += 5
            reasons_down.append("تقاطع هابط EMA9/21")

    # 3. RSI direction, not level alone.
    if 50 <= r <= 68 and r > r_previous:
        buy += 10
        reasons_up.append(f"زخم RSI صاعد ({r:.1f})")
    elif 32 <= r <= 50 and r < r_previous:
        sell += 10
        reasons_down.append(f"زخم RSI هابط ({r:.1f})")

    if r >= 75:
        buy -= 5
        notes.append(f"تشبع شرائي محتمل RSI={r:.1f}")
    if r <= 25:
        sell -= 5
        notes.append(f"تشبع بيعي محتمل RSI={r:.1f}")

    # 4. MACD direction and momentum.
    if macd_hist > 0:
        buy += 10
        reasons_up.append("MACD إيجابي")
        if macd_hist > prior_macd_hist:
            buy += 3
            reasons_up.append("تسارع الزخم الصاعد")
    elif macd_hist < 0:
        sell += 10
        reasons_down.append("MACD سلبي")
        if macd_hist < prior_macd_hist:
            sell += 3
            reasons_down.append("تسارع الزخم الهابط")

    # 5. ADX strength plus DI direction.
    if dx >= 20:
        if plus_di > minus_di:
            buy += 12
            reasons_up.append(f"المشترون مسيطرون +DI={plus_di:.1f}")
        elif minus_di > plus_di:
            sell += 12
            reasons_down.append(f"البائعون مسيطرون -DI={minus_di:.1f}")
    else:
        notes.append(f"قوة الاتجاه محدودة ADX={dx:.1f}")

    # 6. Candlestick evidence.
    if patterns["bullish"] and not patterns["bearish"]:
        buy += 12
        reasons_up.extend(patterns["patterns"])
    elif patterns["bearish"] and not patterns["bullish"]:
        sell += 12
        reasons_down.extend(patterns["patterns"])
    elif patterns["bullish"] and patterns["bearish"]:
        notes.append("إشارات شموع متعارضة")

    # 7. RSI divergence is supporting evidence, not a standalone trigger.
    if divergence == "BULLISH":
        buy += 10
        sell -= 10
        reasons_up.append("انفراج إيجابي بين السعر وRSI")
    elif divergence == "BEARISH":
        sell += 10
        buy -= 10
        reasons_down.append("انفراج سلبي بين السعر وRSI")

    # 8. Nearby swing support/resistance.
    support = structure["support"]
    resistance = structure["resistance"]
    near_support = support is not None and abs(live_price - support) <= a * 0.35
    near_resistance = resistance is not None and abs(resistance - live_price) <= a * 0.35

    if near_support:
        buy += 5
        sell -= 8
        reasons_up.append("السعر قريب من دعم سابق")
        notes.append("تحذير: البيع قرب منطقة دعم")
    if near_resistance:
        sell += 5
        buy -= 8
        reasons_down.append("السعر قريب من مقاومة سابقة")
        notes.append("تحذير: الشراء قرب منطقة مقاومة")

    # 9. Avoid chasing an extended move.
    extension = abs(live_price - e9[-1]) / a if e9[-1] is not None else 0
    if extension > 1.5:
        blockers.append("السعر ممتد كثيراً عن EMA9؛ احتمال دخول متأخر")
    elif extension > 1.0:
        notes.append("امتداد سعري يحتاج الحذر")

    # 10. Live-price movement against the last completed candle.
    live_difference = (live_price - current["close"]) / a
    if abs(live_difference) > 0.80:
        blockers.append("السعر اللحظي ابتعد كثيراً عن إغلاق آخر شمعة مكتملة")
    elif live_difference > 0.30:
        sell -= 5
        notes.append("ارتداد لحظي صاعد مقابل إشارة البيع")
    elif live_difference < -0.30:
        buy -= 5
        notes.append("ضغط لحظي هابط مقابل إشارة الشراء")

    # 11. Flexible multi-timeframe filter.
    # A strong reversal setup may trade against the higher-timeframe trend,
    # but it must have several independent confirmations.
    buy_confirmations = sum([
        t1 == "UP", t5 == "UP", t15 == "UP",
        e9[-1] > e21[-1] if e9[-1] is not None and e21[-1] is not None else False,
        r > r_previous and 48 <= r <= 72,
        macd_hist > 0,
        dx >= 18 and plus_di > minus_di,
        patterns["bullish"], divergence == "BULLISH", near_support
    ])
    sell_confirmations = sum([
        t1 == "DOWN", t5 == "DOWN", t15 == "DOWN",
        e9[-1] < e21[-1] if e9[-1] is not None and e21[-1] is not None else False,
        r < r_previous and 28 <= r <= 52,
        macd_hist < 0,
        dx >= 18 and minus_di > plus_di,
        patterns["bearish"], divergence == "BEARISH", near_resistance
    ])

    bullish_reversal = (
        (patterns["bullish"] and dx >= 18 and plus_di > minus_di)
        or (divergence == "BULLISH" and patterns["bullish"])
    )
    bearish_reversal = (
        (patterns["bearish"] and dx >= 18 and minus_di > plus_di)
        or (divergence == "BEARISH" and patterns["bearish"])
    )

    if t5 == "DOWN" and t15 == "DOWN" and not bullish_reversal:
        blockers.append("الفريمان 5د و15د هابطان ولا توجد أدلة انعكاس صاعدة كافية")
    if t5 == "UP" and t15 == "UP" and not bearish_reversal:
        blockers.append("الفريمان 5د و15د صاعدان ولا توجد أدلة انعكاس هابطة كافية")

    # 12. Conflicting candle signals.
    if patterns["bullish"] and patterns["bearish"]:
        blockers.append("الشمعة تحمل إشارات انعكاس متعارضة")

    # 13. Do not issue a signal at the very end of a candle period.
    candle_start, elapsed, remaining = candle_clock(interval)
    if elapsed > SECONDS[interval] * 0.90:
        blockers.append("الفترة الحالية قريبة جداً من الإغلاق")

    buy = max(0, min(100, int(round(buy))))
    sell = max(0, min(100, int(round(sell))))

    direction, score, reasons = "WAIT", 0, []

    if not blockers:
        if (
            buy >= MIN_ALIGNMENT_SCORE
            and buy - sell >= MIN_SCORE_GAP
            and buy_confirmations >= MIN_DIRECTION_CONFIRMATIONS
            and not near_resistance
        ):
            direction, score, reasons = "UP", buy, reasons_up
        elif (
            sell >= MIN_ALIGNMENT_SCORE
            and sell - buy >= MIN_SCORE_GAP
            and sell_confirmations >= MIN_DIRECTION_CONFIRMATIONS
            and not near_support
        ):
            direction, score, reasons = "DOWN", sell, reasons_down

    if direction == "WAIT":
        blockers.append(
            f"التوافق غير كافٍ: شراء {buy}/100 مقابل بيع {sell}/100"
        )

    return {
        "direction": direction,
        "price": live_price,
        "candle_close": current["close"],
        "rsi": r,
        "adx": dx,
        "plus_di": plus_di,
        "minus_di": minus_di,
        "macd": macd_line,
        "macd_signal": macd_signal,
        "macd_hist": macd_hist,
        "atr": a,
        "trend1": t1,
        "trend5": t5,
        "trend15": t15,
        "support": support,
        "resistance": resistance,
        "divergence": divergence,
        "patterns": patterns["patterns"],
        "buy_score": buy,
        "sell_score": sell,
        "buy_confirmations": buy_confirmations,
        "sell_confirmations": sell_confirmations,
        "score": score,
        "quality": quality_label(score) if direction != "WAIT" else "—",
        "reasons": reasons,
        "notes": notes,
        "blockers": blockers,
        "expiry": interval,
        "candle_start": candle_start,
        "elapsed": elapsed,
        "remaining": remaining,
    }


# =========================================================
# Historical test (simple next-candle diagnostic only)
# =========================================================

def backtest(symbol, interval):
    """
    Diagnostic test only: checks next completed candle close direction.
    It is NOT a faithful binary-options payout simulation and ignores spreads,
    execution latency, ties and platform-specific settlement rules.
    """
    candles = get_candles(symbol, interval, limit=500)
    if len(candles) < 120:
        raise ValueError("لا توجد بيانات كافية للاختبار التاريخي.")

    wins = losses = ties = trades = 0
    for i in range(100, len(candles) - 1):
        history = candles[:i + 1]
        close_values = [x["close"] for x in history]
        e9, e21, e50 = ema(close_values, 9), ema(close_values, 21), ema(close_values, 50)
        r = rsi(close_values)
        dx_data = adx_details(history)
        c = history[-1]
        p = candle_patterns(history)

        if dx_data["adx"] < 20:
            continue
        if p["bullish"] and p["bearish"]:
            continue

        direction = None
        if (
            e9[-1] is not None and e9[-1] > e21[-1] > e50[-1]
            and 50 <= r <= 68 and dx_data["plus_di"] > dx_data["minus_di"]
            and not p["bearish"]
        ):
            direction = "UP"
        elif (
            e9[-1] is not None and e9[-1] < e21[-1] < e50[-1]
            and 32 <= r <= 50 and dx_data["minus_di"] > dx_data["plus_di"]
            and not p["bullish"]
        ):
            direction = "DOWN"

        if not direction:
            continue

        trades += 1
        next_close = candles[i + 1]["close"]
        if next_close == c["close"]:
            ties += 1
        elif (direction == "UP" and next_close > c["close"]) or (
            direction == "DOWN" and next_close < c["close"]
        ):
            wins += 1
        else:
            losses += 1

    decided = wins + losses
    return {
        "trades": trades,
        "wins": wins,
        "losses": losses,
        "ties": ties,
        "winrate": wins / decided * 100 if decided else 0,
    }


# =========================================================
# Telegram UI
# =========================================================

def main_keyboard():
    rows = []
    for i in range(0, len(MARKETS), 2):
        row = [InlineKeyboardButton(MARKETS[i][0], callback_data=f"M|{MARKETS[i][1]}")]
        if i + 1 < len(MARKETS):
            row.append(InlineKeyboardButton(
                MARKETS[i + 1][0], callback_data=f"M|{MARKETS[i + 1][1]}"
            ))
        rows.append(row)

    rows.extend([
        [InlineKeyboardButton("🔍 رئيسية [1د و5د] | 4م–8م", callback_data="SCAN1S")],
        [InlineKeyboardButton("🔍 سلع ومتقاطعات [1د و5د] | 4م–8م", callback_data="SCAN2S")],
        [InlineKeyboardButton("🔍 رقمية [1د و5د] | 24/7", callback_data="SCAN3S")],
        [InlineKeyboardButton("⭐ رئيسية [5د و15د] | 4م–8م", callback_data="SCAN1L")],
        [InlineKeyboardButton("⭐ سلع ومتقاطعات [5د و15د] | 4م–8م", callback_data="SCAN2L")],
        [InlineKeyboardButton("⭐ رقمية [5د و15د] | 24/7", callback_data="SCAN3L")],
        [InlineKeyboardButton("➕ 🔍 دولار ويورو وباوند [1د و5د]", callback_data="SCAN4S")],
        [InlineKeyboardButton("➕ ⭐ دولار ويورو وباوند [5د و15د]", callback_data="SCAN4L")],
        [InlineKeyboardButton("➕ 🔍 أزواج الين [1د و5د]", callback_data="SCAN5S")],
        [InlineKeyboardButton("➕ ⭐ أزواج الين [5د و15د]", callback_data="SCAN5L")],
        [InlineKeyboardButton("➕ 🔍 الذهب والفضة [1د و5د]", callback_data="SCAN6S")],
        [InlineKeyboardButton("➕ ⭐ الذهب والفضة [5د و15د]", callback_data="SCAN6L")],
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


def signal_message(name, symbol, interval, res, signal_id):
    direction_text = "🟢 إشارة صعود" if res["direction"] == "UP" else "🔴 إشارة هبوط"
    support_text = f"{res['support']:.8g}" if res["support"] is not None else "غير محدد"
    resistance_text = f"{res['resistance']:.8g}" if res["resistance"] is not None else "غير محددة"
    pattern_text = "، ".join(res["patterns"]) if res["patterns"] else "لا يوجد نمط بارز"
    reasons_text = "\n".join("• " + x for x in res["reasons"]) or "• توافق المؤشرات"
    notes_text = (
        "\nملاحظات:\n" + "\n".join("• " + x for x in res["notes"])
        if res["notes"] else ""
    )
    start_utc = datetime.fromtimestamp(
        res["candle_start"], timezone.utc
    ).strftime("%H:%M:%S")

    return (
        f"{direction_text}\n"
        f"السوق: {name}\n"
        f"الفريم: {INTERVAL_LABELS[interval]}\n"
        f"التوافق الفني: {res['quality']} ({res['score']}/100)\n"
        f"السعر: {res['price']:.8g}\n"
        f"إغلاق آخر شمعة مكتملة: {res['candle_close']:.8g}\n\n"
        f"اتجاه 1د: {res['trend1']} | 5د: {res['trend5']} | 15د: {res['trend15']}\n"
        f"RSI: {res['rsi']:.1f} | ADX: {res['adx']:.1f}\n"
        f"DI+ : {res['plus_di']:.1f} | DI- : {res['minus_di']:.1f}\n"
        f"MACD histogram: {res['macd_hist']:.8g}\n"
        f"ATR: {res['atr']:.8g}\n"
        f"الدعم الأقرب: {support_text}\n"
        f"المقاومة الأقرب: {resistance_text}\n"
        f"الانفراج RSI: {res['divergence']}\n"
        f"قراءة الشمعة: {pattern_text}\n\n"
        f"أسباب القبول:\n{reasons_text}"
        f"{notes_text}\n\n"
        f"افتتاح الشمعة UTC: {start_utc}\n"
        f"المنقضي: {fmt_duration(res['elapsed'])}\n"
        f"المتبقي للإغلاق: {fmt_duration(res['remaining'])}\n\n"
        f"رقم الإشارة: {signal_id}\n"
        f"مدة الصفقة المختارة: {INTERVAL_LABELS[interval]}\n\n"
        "تنبيه: درجة التوافق الفني ليست احتمال ربح مضمون."
    )


def wait_message(symbol, interval, res):
    start_utc = datetime.fromtimestamp(
        res["candle_start"], timezone.utc
    ).strftime("%H:%M:%S")
    reasons = "\n".join("• " + x for x in res["blockers"]) or "• الشروط غير مكتملة"
    return (
        f"⚪ انتظار — لا دخول\n"
        f"السوق: {symbol}\n"
        f"الفريم: {INTERVAL_LABELS[interval]}\n"
        f"السعر: {res['price']:.8g}\n"
        f"اتجاه 1د: {res['trend1']} | 5د: {res['trend5']} | 15د: {res['trend15']}\n"
        f"RSI: {res['rsi']:.1f} | ADX: {res['adx']:.1f}\n"
        f"DI+ : {res['plus_di']:.1f} | DI- : {res['minus_di']:.1f}\n"
        f"MACD histogram: {res['macd_hist']:.8g}\n"
        f"توافق الشراء: {res['buy_score']}/100\n"
        f"توافق البيع: {res['sell_score']}/100\n"
        f"تأكيدات الشراء: {res['buy_confirmations']} | تأكيدات البيع: {res['sell_confirmations']}\n"
        f"الدعم: {res['support'] if res['support'] is not None else 'غير محدد'}\n"
        f"المقاومة: {res['resistance'] if res['resistance'] is not None else 'غير محددة'}\n\n"
        f"أسباب الانتظار:\n{reasons}\n\n"
        f"افتتاح الشمعة UTC: {start_utc}\n"
        f"المنقضي: {fmt_duration(res['elapsed'])}\n"
        f"المتبقي: {fmt_duration(res['remaining'])}"
    )


# =========================================================
# Telegram commands
# =========================================================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(
        "🤖 EO SmartBot V2 — فحص يدوي فقط\n"
        "الفريمات: 1 و5 و15 دقيقة.\n"
        "المحرك يحلل الاتجاه والشموع والزخم وDI والدعم والمقاومة.\n"
        "لا ينفذ أي صفقة تلقائياً.\n\n"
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
        "/backtest EUR/USD 1min — اختبار تشخيصي مبسط\n"
        "/compare EUR/USD 1.08500 — مقارنة السعر مع EO\n"
        "/timer ID — الوقت المتبقي للصفقة\n\n"
        "الفريمات: 1min, 5min, 15min.\n"
        "ملاحظة: الاختبار التاريخي التشخيصي لا يحاكي تسوية EO الفعلية."
    )


async def compare_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if len(context.args) != 2:
        await update.effective_message.reply_text("الصيغة: /compare EUR/USD 1.08500")
        return
    try:
        symbol = context.args[0].upper()
        eo_price = float(context.args[1])
        if eo_price <= 0:
            raise ValueError("السعر يجب أن يكون أكبر من صفر.")
        market_price = await asyncio.to_thread(get_price, symbol)
        diff = market_price - eo_price
        pct = abs(diff) / eo_price * 100
        await update.effective_message.reply_text(
            f"السوق: {symbol}\n"
            f"سعر EO: {eo_price:.8g}\n"
            f"Twelve Data: {market_price:.8g}\n"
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
            f"تم تسجيل الإشارة {sid}: {result}"
            if ok else "الإشارة غير موجودة أو سبق تسجيل نتيجتها."
        )
    except ValueError as e:
        await update.effective_message.reply_text(str(e))


async def stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    stats = await asyncio.to_thread(get_stats)
    wins, losses = stats.get("WIN", 0), stats.get("LOSS", 0)
    decided = wins + losses
    rate = wins / decided * 100 if decided else 0
    await update.effective_message.reply_text(
        f"📊 سجل الإشارات\n\n"
        f"فوز: {wins}\nخسارة: {losses}\n"
        f"تعادل: {stats.get('TIE', 0)}\n"
        f"معلقة: {stats.get('PENDING', 0)}\n"
        f"نسبة الفوز بين المحسومة: {rate:.1f}%"
    )


async def backtest_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if len(context.args) != 2:
        await update.effective_message.reply_text("الصيغة: /backtest EUR/USD 1min")
        return
    symbol, interval = context.args[0].upper(), context.args[1]
    if interval not in SECONDS:
        await update.effective_message.reply_text("الفريم غير مدعوم. المتاح: 1min, 5min, 15min.")
        return
    await update.effective_message.reply_text("⏳ جاري الاختبار التشخيصي...")
    try:
        res = await asyncio.to_thread(backtest, symbol, interval)
        await update.effective_message.reply_text(
            f"📈 اختبار تشخيصي: {symbol} [{INTERVAL_LABELS[interval]}]\n\n"
            f"الإشارات المختبرة: {res['trades']}\n"
            f"فوز اتجاهي: {res['wins']}\n"
            f"خسارة اتجاهية: {res['losses']}\n"
            f"تعادل: {res['ties']}\n"
            f"نسبة الاتجاهات الصحيحة: {res['winrate']:.1f}%\n\n"
            "هذا الاختبار يقارن إغلاق الشمعة التالية فقط، ولا يمثل ربحية صفقة EO."
        )
    except Exception as e:
        await update.effective_message.reply_text(f"تعذر الاختبار: {str(e)[:250]}")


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
            await update.effective_message.reply_text(
                "لم يبدأ عداد الصفقة. اضغط «بدأت الصفقة الآن»."
            )
            return
        duration = row[8] or SECONDS[row[2]]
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


# =========================================================
# Manual scanning
# =========================================================

async def execute_scan(query, markets, intervals, group_title):
    interval_text = "، ".join(INTERVAL_LABELS[x] for x in intervals)
    await query.edit_message_text(
        f"🔍 بدأ الفحص — EO SmartBot V2\n\n"
        f"المجموعة: {group_title}\n"
        f"الفريمات: {interval_text}\n\n"
        "⏳ يجري فحص الأسواق..."
    )

    found = []
    errors = 0

    for name, symbol in markets:
        for interval in intervals:
            try:
                res = await asyncio.to_thread(analyze, symbol, interval)
                if res["direction"] not in ("UP", "DOWN"):
                    continue
                sid = await asyncio.to_thread(
                    save_signal, symbol, interval, res["direction"],
                    res["price"], res["score"]
                )
                found.append((
                    signal_message(name, symbol, interval, res, sid),
                    signal_keyboard(sid, symbol, interval)
                ))
            except Exception as e:
                errors += 1
                logger.warning("Scan failed %s %s: %s", symbol, interval, e)

    summary = (
        "🔎 انتهى الفحص — EO SmartBot V2\n\n"
        f"المجموعة: {group_title}\n"
        f"عدد الأسواق: {len(markets)}\n"
        f"الفريمات: {interval_text}\n"
        f"الإشارات المقبولة: {len(found)}\n"
        f"الأخطاء أو البيانات غير المتاحة: {errors}\n\n"
        + (
            "👇 تفاصيل كل إشارة في رسالة مستقلة."
            if found else "لم تظهر فرصة تحقق شروط التوافق حالياً."
        )
    )

    await query.edit_message_text(
        summary,
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("⬅️ الأسواق", callback_data="BACK")
        ]])
    )

    for message, keyboard in found:
        try:
            await query.message.reply_text(message, reply_markup=keyboard)
        except Exception as e:
            logger.error("Could not send signal message: %s", e)


# =========================================================
# Callback buttons
# =========================================================

async def buttons(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data

    if data == "BACK":
        await query.edit_message_text("اختر السوق:", reply_markup=main_keyboard())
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
            await query.message.reply_text(
                candle_timing_text(symbol, interval),
                reply_markup=clock_keyboard(symbol, interval)
            )
        except Exception as e:
            logger.exception("Clock update failed")
            await query.message.reply_text(f"تعذر تحديث التوقيت: {str(e)[:200]}")
        return

    if data == "STATS":
        stats = await asyncio.to_thread(get_stats)
        wins, losses = stats.get("WIN", 0), stats.get("LOSS", 0)
        decided = wins + losses
        rate = wins / decided * 100 if decided else 0
        await query.edit_message_text(
            f"📊 النتائج\n"
            f"فوز: {wins}\nخسارة: {losses}\n"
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
        markets, intervals, title = scan_config[data]
        await execute_scan(query, markets, intervals, title)
        return

    if data.startswith("TRADE|"):
        try:
            sid = int(data.split("|", 1)[1])
        except ValueError:
            await query.message.reply_text("رقم الإشارة غير صحيح.")
            return

        ok = await asyncio.to_thread(start_trade, sid)
        if not ok:
            await query.message.reply_text(
                "لم يبدأ العداد: الإشارة غير موجودة أو بدأ عدادها سابقاً أو سُجلت نتيجتها."
            )
            return

        row = await asyncio.to_thread(get_signal, sid)
        if not row:
            return
        duration = row[8] or SECONDS[row[2]]
        now_sa = datetime.now(SAUDI_TZ).strftime("%H:%M:%S")
        await query.message.reply_text(
            f"▶️ بدأ عداد الصفقة رقم {sid}\n"
            f"السوق: {row[1]}\n"
            f"المدة: {INTERVAL_LABELS[row[2]]}\n"
            f"وقت البداية (السعودية): {now_sa}\n"
            f"مدة الصفقة: {fmt_duration(duration)}\n"
            f"المتبقي: {fmt_duration(duration)}\n"
            f"استخدم /timer {sid} للتحقق من الوقت."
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

    parts = data.split("|")
    if len(parts) != 3:
        await query.edit_message_text("بيانات الطلب غير مكتملة.")
        return

    _, symbol, interval = parts
    if interval not in SECONDS:
        await query.edit_message_text("الفريم غير مدعوم.")
        return

    await query.edit_message_text("⏳ يجري تحليل الشموع المكتملة والفريمات الأكبر...")
    try:
        res = await asyncio.to_thread(analyze, symbol, interval)
        if res["direction"] == "WAIT":
            message = wait_message(symbol, interval, res)
            markup = InlineKeyboardMarkup([
                [InlineKeyboardButton(
                    "🔄 تحديث توقيت الشمعة",
                    callback_data=f"CLOCK|{symbol}|{interval}"
                )],
                [InlineKeyboardButton("⬅️ الأسواق", callback_data="BACK")]
            ])
        else:
            sid = await asyncio.to_thread(
                save_signal, symbol, interval, res["direction"],
                res["price"], res["score"]
            )
            name = next((n for n, s in MARKETS if s == symbol), symbol)
            message = signal_message(name, symbol, interval, res, sid)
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
# Error handling and startup
# =========================================================

async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    logger.error("Telegram update error", exc_info=context.error)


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
    app.add_handler(CallbackQueryHandler(buttons))
    app.add_error_handler(error_handler)

    logger.info("EO SmartBot V2 started (manual scan mode).")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
