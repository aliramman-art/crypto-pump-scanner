
import os
import json
import time
import requests
from datetime import datetime, timezone

# =========================================================
# FVG M5 SCANNER v1.0
# 30 COINS | 5M FVG | 1H EMA DIRECTION
# KRAKEN FUTURES | TELEGRAM | SIGNAL ONLY
# =========================================================

VERSION = "1.0.0"

BASE_URL = "https://futures.kraken.com/api/charts/v1"

TIMEFRAME_ENTRY = "5m"
TIMEFRAME_TREND = "1h"

FVG_MAX_AGE = 20
RISK_REWARD = 2.0

STATE_FILE = "fvg_scanner_state.json"

# ------------------- COIN UNIVERSE -----------------------

SYMBOLS = [
    "PF_XBTUSD",
    "PF_ETHUSD",
    "PF_SOLUSD",
    "PF_XRPUSD",
    "PF_DOGEUSD",
    "PF_ADAUSD",
    "PF_AVAXUSD",
    "PF_LINKUSD",
    "PF_DOTUSD",
    "PF_LTCUSD",
    "PF_BCHUSD",
    "PF_TRXUSD",
    "PF_UNIUSD",
    "PF_ATOMUSD",
    "PF_FILUSD",
    "PF_APTUSD",
    "PF_ARUSD",
    "PF_NEARUSD",
    "PF_INJUSD",
    "PF_OPUSD",
    "PF_ARBUSD",
    "PF_SUIUSD",
    "PF_SEIUSD",
    "PF_TIAUSD",
    "PF_FETUSD",
    "PF_RNDRUSD",
    "PF_AAVEUSD",
    "PF_ETCUSD",
    "PF_ICPUSD",
    "PF_SHIBUSD",
    "PF_PEPEUSD",
]

# ------------------- TELEGRAM ----------------------------

TELEGRAM_BOT_TOKEN = (
    os.getenv("TELEGRAM_BOT_TOKEN")
    or os.getenv("TELEGRAM_TOKEN")
)

TELEGRAM_CHAT_ID = (
    os.getenv("TELEGRAM_CHAT_ID")
    or os.getenv("TELEGRAM_CHAT")
)

# ------------------- HTTP -------------------------------

SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": "FVG-M5-Scanner/1.0"
})


def get_candles(symbol, resolution, count=200):

    url = f"{BASE_URL}/trade/{symbol}/{resolution}"

    params = {
        "count": count
    }

    response = SESSION.get(
        url,
        params=params,
        timeout=20
    )

    response.raise_for_status()

    data = response.json()

    candles = data.get("candles", [])

    if not candles:
        raise ValueError("No candle data")

    candles.sort(key=lambda x: x["time"])

    result = []

    for c in candles:

        result.append({
            "time": int(c["time"]),
            "open": float(c["open"]),
            "high": float(c["high"]),
            "low": float(c["low"]),
            "close": float(c["close"]),
            "volume": float(c.get("volume", 0))
        })

    # Remove duplicate candle timestamps
    unique = {}

    for c in result:
        unique[c["time"]] = c

    result = list(unique.values())
    result.sort(key=lambda x: x["time"])

    # Remove currently forming candle
    now_ms = int(time.time() * 1000)

    interval_ms = (
        5 * 60 * 1000
        if resolution == "5m"
        else 60 * 60 * 1000
    )

    result = [
        c for c in result
        if c["time"] + interval_ms <= now_ms
    ]

    return result


# ------------------- EMA -------------------------------

def calculate_ema(values, period):

    if len(values) < period:
        return None

    multiplier = 2 / (period + 1)

    ema = sum(values[:period]) / period

    for price in values[period:]:

        ema = (
            price * multiplier
            + ema * (1 - multiplier)
        )

    return ema


# ------------------- 1H MARKET DIRECTION ----------------

def market_direction(candles):

    if len(candles) < 60:
        return "NEUTRAL"

    closes = [
        c["close"] for c in candles
    ]

    ema20 = calculate_ema(closes, 20)
    ema50 = calculate_ema(closes, 50)

    last_close = closes[-1]

    if (
        ema20 is not None
        and ema50 is not None
        and ema20 > ema50
        and last_close > ema50
    ):
        return "LONG"

    if (
        ema20 is not None
        and ema50 is not None
        and ema20 < ema50
        and last_close < ema50
    ):
        return "SHORT"

    return "NEUTRAL"


# ------------------- FVG DETECTION ----------------------

def find_latest_fvg(candles, direction):

    if len(candles) < 4:
        return None

    # Search recent FVG formations
    start_index = max(
        2,
        len(candles) - FVG_MAX_AGE - 2
    )

    latest_candle = candles[-1]

    for i in range(
        len(candles) - 2,
        start_index - 1,
        -1
    ):

        # FVG formation uses candle 1 and candle 3
        # Candle 2 is the displacement candle

        candle1 = candles[i - 2]
        candle2 = candles[i - 1]
        candle3 = candles[i]

        # The formation candle must precede
        # the current retest candle

        if i >= len(candles) - 1:
            continue

        displacement = abs(
            candle2["close"] - candle2["open"]
        )

        if direction == "LONG":

            # Bullish FVG:
            # Candle 3 low > Candle 1 high

            if candle3["low"] > candle1["high"]:

                zone_low = candle1["high"]
                zone_high = candle3["low"]

                # Require bullish displacement
                if candle2["close"] <= candle2["open"]:
                    continue

                # Current candle must intersect the zone
                touched = (
                    latest_candle["low"] <= zone_high
                    and latest_candle["high"] >= zone_low
                )

                # Confirm candle close within zone
                # or above zone low
                confirmation = (
                    latest_candle["close"] > latest_candle["open"]
                    and latest_candle["close"] >= zone_low
                    and latest_candle["close"] <= zone_high
                )

                if touched and confirmation:

                    return {
                        "direction": "LONG",
                        "zone_low": zone_low,
                        "zone_high": zone_high,
                        "formation_time": candle3["time"],
                        "entry": latest_candle["close"],
                        "stop": latest_candle["low"],
                        "candle_time": latest_candle["time"]
                    }

        elif direction == "SHORT":

            # Bearish FVG:
            # Candle 3 high < Candle 1 low

            if candle3["high"] < candle1["low"]:

                zone_low = candle3["high"]
                zone_high = candle1["low"]

                # Require bearish displacement
                if candle2["close"] >= candle2["open"]:
                    continue

                touched = (
                    latest_candle["high"] >= zone_low
                    and latest_candle["low"] <= zone_high
                )

                confirmation = (
                    latest_candle["close"] < latest_candle["open"]
                    and latest_candle["close"] >= zone_low
                    and latest_candle["close"] <= zone_high
                )

                if touched and confirmation:

                    return {
                        "direction": "SHORT",
                        "zone_low": zone_low,
                        "zone_high": zone_high,
                        "formation_time": candle3["time"],
                        "entry": latest_candle["close"],
                        "stop": latest_candle["high"],
                        "candle_time": latest_candle["time"]
                    }

    return None


# ------------------- SL / TP ---------------------------

def calculate_trade(signal):

    entry = signal["entry"]
    stop = signal["stop"]
    direction = signal["direction"]

    if direction == "LONG":

        risk = entry - stop

        if risk <= 0:
            return None

        target = entry + (
            risk * RISK_REWARD
        )

    else:

        risk = stop - entry

        if risk <= 0:
            return None

        target = entry - (
            risk * RISK_REWARD
        )

    signal["risk"] = risk
    signal["target"] = target

    return signal


# ------------------- STATE ------------------------------

def load_state():

    if not os.path.exists(STATE_FILE):
        return {}

    try:

        with open(
            STATE_FILE,
            "r",
            encoding="utf-8"
        ) as f:

            return json.load(f)

    except Exception:

        return {}


def save_state(state):

    with open(
        STATE_FILE,
        "w",
        encoding="utf-8"
    ) as f:

        json.dump(
            state,
            f,
            indent=2
        )


# ------------------- TELEGRAM ---------------------------

def send_telegram(message):

    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:

        print("Telegram credentials not configured")
        print(message)

        return False

    url = (
        "https://api.telegram.org/bot"
        + TELEGRAM_BOT_TOKEN
        + "/sendMessage"
    )

    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": message,
        "parse_mode": "HTML",
        "disable_web_page_preview": True
    }

    try:

        response = SESSION.post(
            url,
            json=payload,
            timeout=20
        )

        response.raise_for_status()

        result = response.json()

        if not result.get("ok"):
            print("Telegram API returned not-ok:", result)
            return False

        return True

    except Exception as e:

        print("Telegram error:", e)

        return False


# ------------------- FORMAT SIGNAL ----------------------

def format_signal(symbol, signal, trend):

    direction = signal["direction"]

    if direction == "LONG":

        emoji = "🟢"
        side = "LONG"

    else:

        emoji = "🔴"
        side = "SHORT"

    entry = signal["entry"]
    stop = signal["stop"]
    target = signal["target"]

    risk_percent = (
        abs(entry - stop) / entry * 100
    )

    target_percent = (
        abs(target - entry) / entry * 100
    )

    timestamp = datetime.now(
        timezone.utc
    ).strftime("%Y-%m-%d %H:%M UTC")

    message = (
        f"{emoji} <b>FVG {side} SIGNAL</b>\n"
        f"━━━━━━━━━━━━━━\n"
        f"🪙 <b>{symbol}</b>\n"
        f"📊 1H Direction: <b>{trend}</b>\n"
        f"⏱ Entry TF: 5M\n"
        f"📍 Entry: <code>{entry}</code>\n"
        f"🛑 SL: <code>{stop}</code>\n"
        f"🎯 TP: <code>{target}</code>\n"
        f"📦 FVG: {signal['zone_low']} - {signal['zone_high']}\n"
        f"⚠️ Risk: {risk_percent:.2f}%\n"
        f"💰 Potential: {target_percent:.2f}%\n"
        f"⚖️ R:R = 1:{RISK_REWARD:.1f}\n"
        f"🕒 {timestamp}\n"
        f"━━━━━━━━━━━━━━\n"
        f"<i>Signal only. No live orders.</i>"
    )

    return message


# ------------------- SCAN ------------------------------

def scan_symbol(symbol, state):

    print(f"Scanning {symbol}...")

    try:

        candles_1h = get_candles(
            symbol,
            TIMEFRAME_TREND,
            120
        )

        candles_5m = get_candles(
            symbol,
            TIMEFRAME_ENTRY,
            200
        )

        if len(candles_1h) < 60 or len(candles_5m) < 30:

            print("Insufficient data:", symbol)

            return

        trend = market_direction(candles_1h)

        if trend == "NEUTRAL":

            print("Neutral 1H:", symbol)

            return

        signal = find_latest_fvg(
            candles_5m,
            trend
        )

        if signal is None:

            print("No FVG retest:", symbol)

            return

        signal = calculate_trade(signal)

        if signal is None:

            print("Invalid risk:", symbol)

            return

        # Unique signal key
        signal_key = (
            symbol
            + "_"
            + signal["direction"]
            + "_"
            + str(signal["formation_time"])
            + "_"
            + str(signal["candle_time"])
        )

        if signal_key in state:

            print("Duplicate signal:", symbol)

            return

        message = format_signal(
            symbol,
            signal,
            trend
        )

        sent = send_telegram(message)

        if sent:

            state[signal_key] = int(time.time())

            print("Signal sent:", symbol)

        else:

            print("Signal not sent:", symbol)

    except Exception as e:

        print(
            f"Error scanning {symbol}: {e}"
        )


# ------------------- MAIN ------------------------------

def main():

    print("=" * 50)

    print(
        f"FVG M5 SCANNER v{VERSION}"
    )

    print(
        "Started:",
        datetime.now(timezone.utc).isoformat()
    )

    print(
        "Coins:",
        len(SYMBOLS)
    )

    print("=" * 50)

    state = load_state()

    for symbol in SYMBOLS:

        scan_symbol(
            symbol,
            state
        )

        # Avoid hammering the API
        time.sleep(0.35)

    # Keep state bounded
    if len(state) > 3000:

        state = dict(
            sorted(
                state.items(),
                key=lambda x: x[1]
            )[-2000:]
        )

    save_state(state)

    print("=" * 50)

    print("Scan completed")

    print("=" * 50)


if __name__ == "__main__":
    main()
