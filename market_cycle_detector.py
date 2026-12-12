#!/usr/bin/env python3
# Experimental market-cycle stage detector for Kraken Futures.
# No orders are placed. All stages are heuristic estimates, not trading signals.

import json
import os
import sqlite3
import time
from datetime import datetime, timezone

import requests
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.dates import DateFormatter

SYMBOL = os.getenv("KRAKEN_SYMBOL", "PF_XAUTUSD")
TIMEFRAME = os.getenv("KRAKEN_TIMEFRAME", "5m")
CONFIRM_TIMEFRAME = os.getenv("KRAKEN_CONFIRM_TIMEFRAME", "15m")
CANDLE_LIMIT = int(os.getenv("CANDLE_LIMIT", "240"))
PIVOT_WINDOW = int(os.getenv("PIVOT_WINDOW", "3"))
DB_FILE = os.getenv("DB_FILE", "market_cycle_state.db")
CHART_FILE = os.getenv("CHART_FILE", "market_cycle.png")
API_BASE = "https://futures.kraken.com/api/charts/v1/trade"

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("TELEGRAM_TOKEN")
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID") or os.getenv("TELEGRAM_CHAT")


def fetch_candles(symbol, resolution):
    url = f"{API_BASE}/{symbol}/{resolution}"
    response = requests.get(url, timeout=25)
    response.raise_for_status()
    payload = response.json()
    candles = payload.get("candles")
    if candles is None and isinstance(payload.get("data"), dict):
        candles = payload["data"].get("candles")
    if not isinstance(candles, list) or not candles:
        raise RuntimeError(
            f"Kraken returned no candles for {symbol} {resolution}: "
            f"{json.dumps(payload)[:500]}"
        )

    rows = []
    for item in candles:
        try:
            stamp = float(item.get("time", item.get("timestamp")))
            # Kraken chart timestamps may be milliseconds or seconds.
            if stamp > 10_000_000_000:
                stamp /= 1000.0
            rows.append({
                "time": stamp,
                "open": float(item["open"]),
                "high": float(item["high"]),
                "low": float(item["low"]),
                "close": float(item["close"]),
                "volume": float(item.get("volume", 0) or 0),
            })
        except (TypeError, ValueError, KeyError):
            continue

    rows.sort(key=lambda x: x["time"])
    if len(rows) < 40:
        raise RuntimeError(f"Too few valid candles received: {len(rows)}")
    return rows[-CANDLE_LIMIT:]


def find_pivots(candles, window):
    pivots = []
    for i in range(window, len(candles) - window):
        high = candles[i]["high"]
        low = candles[i]["low"]
        left = candles[i-window:i]
        right = candles[i+1:i+window+1]

        is_high = all(high >= c["high"] for c in left + right)
        is_low = all(low <= c["low"] for c in left + right)

        if is_high and not is_low:
            pivots.append({"i": i, "type": "H", "price": high})
        elif is_low and not is_high:
            pivots.append({"i": i, "type": "L", "price": low})

    # Remove consecutive pivots of the same type, retaining the more extreme one.
    compact = []
    for p in pivots:
        if not compact or compact[-1]["type"] != p["type"]:
            compact.append(p)
        elif p["type"] == "H" and p["price"] > compact[-1]["price"]:
            compact[-1] = p
        elif p["type"] == "L" and p["price"] < compact[-1]["price"]:
            compact[-1] = p
    return compact


def classify(candles, pivots, confirm_candles):
    last = candles[-1]
    close = last["close"]
    recent = pivots[-6:]
    highs = [p for p in pivots if p["type"] == "H"]
    lows = [p for p in pivots if p["type"] == "L"]

    if len(highs) >= 2 and len(lows) >= 2:
        hh = highs[-1]["price"] > highs[-2]["price"]
        hl = lows[-1]["price"] > lows[-2]["price"]
        lh = highs[-1]["price"] < highs[-2]["price"]
        ll = lows[-1]["price"] < lows[-2]["price"]
    else:
        hh = hl = lh = ll = False

    last_low = lows[-1]["price"] if lows else min(c["low"] for c in candles[-30:])
    last_high = highs[-1]["price"] if highs else max(c["high"] for c in candles[-30:])

    avg_volume = sum(c["volume"] for c in candles[-21:-1]) / 20
    volume_spike = avg_volume > 0 and last["volume"] >= avg_volume * 1.8
    bearish_candle = last["close"] < last["open"]

    # 15m confirmation is intentionally simple and only contextual.
    m15_bearish = (
        len(confirm_candles) >= 3
        and confirm_candles[-1]["close"] < confirm_candles[-2]["close"]
        and confirm_candles[-1]["close"] < confirm_candles[-1]["open"]
    )

    if close < last_low and len(lows) >= 2:
        stage = "BREAKDOWN"
        explanation = "قیمت زیر آخرین کف پیوت بسته شده است."
        confidence = 82 if m15_bearish else 70
    elif volume_spike and bearish_candle and close < last_high:
        stage = "SELLERS_MOVE_IN"
        explanation = "کندل نزولی با حجم بالاتر از میانگین دیده شده است."
        confidence = 72 if m15_bearish else 60
    elif len(highs) >= 2 and len(lows) >= 2 and (lh or not hh) and close < last_high:
        stage = "DISTRIBUTION_TOP"
        explanation = "شتاب صعودی ضعیف شده و سقف‌های اخیر پیشروی روشنی ندارند."
        confidence = 66
    elif hh and hl:
        stage = "RALLY_2"
        explanation = "ساختار سقف بالاتر و کف بالاتر تشکیل شده است."
        confidence = 78
    elif hh:
        stage = "RALLY_1"
        explanation = "سقف بالاتر ثبت شده، اما کف بالاتر هنوز تأیید نشده است."
        confidence = 64
    elif hl:
        stage = "HOOK_2"
        explanation = "کف بالاتر نسبت به کف پیوت قبلی شکل گرفته است."
        confidence = 60
    elif len(recent) >= 3 and recent[-1]["type"] == "L":
        stage = "HOOK_1"
        explanation = "قیمت در محدوده کف‌های اخیر در حال ساخت پیوت است."
        confidence = 52
    else:
        stage = "UNDEFINED"
        explanation = "توالی پیوت‌ها هنوز با مراحل تعریف‌شده تطبیق کافی ندارد."
        confidence = 35

    return {
        "stage": stage,
        "explanation": explanation,
        "confidence": confidence,
        "close": close,
        "last_high": last_high,
        "last_low": last_low,
        "volume_spike": volume_spike,
        "m15_bearish": m15_bearish,
        "pivots": pivots,
    }


def make_chart(candles, result):
    dates = [datetime.fromtimestamp(c["time"], tz=timezone.utc) for c in candles]
    closes = [c["close"] for c in candles]
    fig, ax = plt.subplots(figsize=(13, 6))
    ax.plot(dates, closes, linewidth=1.2, label=f"{SYMBOL} {TIMEFRAME}")
    for p in result["pivots"][-30:]:
        dt = dates[p["i"]]
        marker = "^" if p["type"] == "H" else "v"
        ax.scatter(dt, p["price"], marker=marker, s=35)
        ax.annotate(p["type"], (dt, p["price"]), xytext=(0, 7),
                    textcoords="offset points", ha="center", fontsize=8)
    ax.axhline(result["last_high"], linestyle="--", linewidth=0.8, alpha=0.6,
               label="Last pivot high")
    ax.axhline(result["last_low"], linestyle="--", linewidth=0.8, alpha=0.6,
               label="Last pivot low")
    ax.set_title(
        f"{SYMBOL} | Stage: {result['stage']} | Heuristic score: "
        f"{result['confidence']}/100 (not a probability)"
    )
    ax.set_ylabel("Price")
    ax.grid(True, alpha=0.25)
    ax.legend(loc="best")
    ax.xaxis.set_major_formatter(DateFormatter("%m-%d %H:%M", tz=timezone.utc))
    fig.autofmt_xdate()
    fig.tight_layout()
    fig.savefig(CHART_FILE, dpi=140)
    plt.close(fig)


def telegram_send(message):
    if not BOT_TOKEN or not CHAT_ID:
        print("Telegram secrets are not configured; skipping notification.")
        return
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    response = requests.post(url, json={
        "chat_id": CHAT_ID,
        "text": message,
        "disable_web_page_preview": True,
    }, timeout=20)
    response.raise_for_status()


def telegram_photo(caption):
    if not BOT_TOKEN or not CHAT_ID:
        return
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto"
    with open(CHART_FILE, "rb") as photo:
        response = requests.post(
            url,
            data={"chat_id": CHAT_ID, "caption": caption[:1000]},
            files={"photo": photo},
            timeout=30,
        )
    response.raise_for_status()


def save_and_check_notification(result):
    con = sqlite3.connect(DB_FILE)
    con.execute("""
        CREATE TABLE IF NOT EXISTS cycle_state (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            stage TEXT NOT NULL,
            last_alert INTEGER NOT NULL
        )
    """)
    row = con.execute(
        "SELECT stage, last_alert FROM cycle_state WHERE id=1"
    ).fetchone()
    now = int(time.time())
    changed = row is None or row[0] != result["stage"]
    heartbeat_due = row is None or now - row[1] >= 6 * 60 * 60

    con.execute("""
        INSERT INTO cycle_state(id, stage, last_alert)
        VALUES(1, ?, ?)
        ON CONFLICT(id) DO UPDATE SET stage=excluded.stage,
                                      last_alert=excluded.last_alert
    """, (result["stage"], now if changed or heartbeat_due else row[1]))
    con.commit()
    con.close()
    return changed or heartbeat_due


def main():
    print(f"Fetching Kraken Futures candles for {SYMBOL}...")
    candles = fetch_candles(SYMBOL, TIMEFRAME)
    confirm = fetch_candles(SYMBOL, CONFIRM_TIMEFRAME)
    pivots = find_pivots(candles, PIVOT_WINDOW)
    result = classify(candles, pivots, confirm)
    make_chart(candles, result)

    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    message = (
        f"Market Cycle Detector | {SYMBOL}\n"
        f"Stage: {result['stage']}\n"
        f"Price: {result['close']}\n"
        f"Heuristic score: {result['confidence']}/100 (not a probability)\n"
        f"Last pivot high: {result['last_high']}\n"
        f"Last pivot low: {result['last_low']}\n"
        f"15m bearish context: {'Yes' if result['m15_bearish'] else 'No'}\n"
        f"Volume spike: {'Yes' if result['volume_spike'] else 'No'}\n"
        f"Note: {result['explanation']}\n"
        f"Updated: {timestamp}\n"
        "Paper analysis only. No trades are executed."
    )
    print(message)
    if save_and_check_notification(result):
        telegram_send(message)
        telegram_photo(message)


if __name__ == "__main__":
    main()
