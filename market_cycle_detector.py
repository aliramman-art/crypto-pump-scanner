
#!/usr/bin/env python3
# Market Cycle Detector
# Kraken Futures: GOLD + BTC
# M5 analysis / M15 confirmation
# Paper analysis only. No orders are placed.

import os
import time
import sqlite3
from datetime import datetime, timezone

import requests
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.patches as patches


# =========================================================
# SETTINGS
# =========================================================

SYMBOLS = {
    "GOLD": "PF_XAUTUSD",
    "BTC": "PF_XBTUSD",
}

TIMEFRAME = os.getenv("KRAKEN_TIMEFRAME", "5m")
CONFIRM_TIMEFRAME = os.getenv("KRAKEN_CONFIRM_TIMEFRAME", "15m")

CANDLE_LIMIT = int(os.getenv("CANDLE_LIMIT", "300"))
PIVOT_WINDOW = int(os.getenv("PIVOT_WINDOW", "3"))

DB_FILE = os.getenv("DB_FILE", "market_cycle_state.db")
API_BASE = "https://futures.kraken.com/api/charts/v1/trade"

BOT_TOKEN = (
    os.getenv("TELEGRAM_BOT_TOKEN")
    or os.getenv("TELEGRAM_TOKEN")
)

CHAT_ID = (
    os.getenv("TELEGRAM_CHAT_ID")
    or os.getenv("TELEGRAM_CHAT")
)

HEARTBEAT_SECONDS = 6 * 60 * 60

# Pattern thresholds
LVS_RANGE_MULTIPLIER = 1.5
LVS_VOLUME_RATIO = 0.60
SELLER_VOLUME_RATIO = 1.30
PIVOT_EQUAL_TOLERANCE = 0.012


# =========================================================
# KRAKEN DATA
# =========================================================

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
            f"No candles returned for {symbol} {resolution}"
        )

    rows = []

    for item in candles:
        try:
            stamp = float(
                item.get("time", item.get("timestamp"))
            )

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
        raise RuntimeError(
            f"Too few candles received for {symbol}: {len(rows)}"
        )

    return rows[-CANDLE_LIMIT:]


# =========================================================
# PIVOTS
# =========================================================

def find_pivots(candles, window):

    pivots = []

    for i in range(window, len(candles) - window):

        high = candles[i]["high"]
        low = candles[i]["low"]

        left = candles[i-window:i]
        right = candles[i+1:i+window+1]

        is_high = all(
            high >= c["high"] for c in left + right
        )

        is_low = all(
            low <= c["low"] for c in left + right
        )

        if is_high and not is_low:
            pivots.append({
                "i": i,
                "type": "H",
                "price": high
            })

        elif is_low and not is_high:
            pivots.append({
                "i": i,
                "type": "L",
                "price": low
            })

    compact = []

    for p in pivots:

        if not compact or compact[-1]["type"] != p["type"]:
            compact.append(p)

        elif p["type"] == "H" and p["price"] > compact[-1]["price"]:
            compact[-1] = p

        elif p["type"] == "L" and p["price"] < compact[-1]["price"]:
            compact[-1] = p

    return compact


# =========================================================
# HELPERS
# =========================================================

def relative_difference(a, b):

    denominator = max(abs(a), abs(b), 1e-12)

    return abs(a - b) / denominator


def average(values):

    return sum(values) / len(values) if values else 0


def candle_metrics(candles, i):

    candle = candles[i]

    start = max(0, i - 20)
    previous = candles[start:i]

    if len(previous) < 5:
        return None

    avg_range = average([
        c["high"] - c["low"] for c in previous
    ])

    avg_volume = average([
        c["volume"] for c in previous
    ])

    current_range = candle["high"] - candle["low"]

    range_ratio = (
        current_range / avg_range
        if avg_range > 0 else 0
    )

    volume_ratio = (
        candle["volume"] / avg_volume
        if avg_volume > 0 else 0
    )

    return {
        "range_ratio": range_ratio,
        "volume_ratio": volume_ratio,
        "avg_range": avg_range,
        "avg_volume": avg_volume,
    }


# =========================================================
# LOW VOLUME SPIKE
# Large candle + unusually low volume
# =========================================================

def detect_lvs(candles):

    events = []

    for i in range(20, len(candles)):

        metrics = candle_metrics(candles, i)

        if metrics is None:
            continue

        large_candle = (
            metrics["range_ratio"] >= LVS_RANGE_MULTIPLIER
        )

        low_volume = (
            metrics["volume_ratio"] <= LVS_VOLUME_RATIO
        )

        if large_candle and low_volume:

            direction = (
                "BULLISH"
                if candles[i]["close"] > candles[i]["open"]
                else "BEARISH"
            )

            events.append({
                "i": i,
                "type": "LVS",
                "direction": direction,
                "range_ratio": metrics["range_ratio"],
                "volume_ratio": metrics["volume_ratio"],
                "label": (
                    "Bullish LVS"
                    if direction == "BULLISH"
                    else "Bearish LVS"
                )
            })

    return events


# =========================================================
# SELLERS MOVE IN
# Bearish candle + elevated volume near recent highs
# =========================================================

def detect_sellers_move_in(candles):

    events = []

    for i in range(20, len(candles)):

        c = candles[i]
        metrics = candle_metrics(candles, i)

        if metrics is None:
            continue

        recent = candles[max(0, i - 20):i]

        recent_high = max(x["high"] for x in recent)
        recent_low = min(x["low"] for x in recent)

        total_range = recent_high - recent_low

        if total_range <= 0:
            continue

        near_top = (
            c["high"] >= recent_low + total_range * 0.70
        )

        bearish = c["close"] < c["open"]

        body = abs(c["close"] - c["open"])
        candle_range = max(c["high"] - c["low"], 1e-12)

        strong_close_near_low = (
            (c["close"] - c["low"]) / candle_range <= 0.35
        )

        volume_increase = (
            metrics["volume_ratio"] >= SELLER_VOLUME_RATIO
        )

        if (
            near_top
            and bearish
            and strong_close_near_low
            and volume_increase
        ):

            events.append({
                "i": i,
                "type": "SELLERS_MOVE_IN",
                "label": "SELLERS MOVE IN",
                "volume_ratio": metrics["volume_ratio"],
                "body": body
            })

    return events


# =========================================================
# BULLISH AND BEARISH STRUCTURE
# =========================================================

def detect_structure(pivots):

    events = []
    highs = [p for p in pivots if p["type"] == "H"]
    lows = [p for p in pivots if p["type"] == "L"]

    bullish = False
    bearish = False

    # ---------------------------------------------
    # Bullish hooks: two higher pivot lows
    # ---------------------------------------------

    if len(lows) >= 2:

        l1 = lows[-2]
        l2 = lows[-1]

        if l2["price"] > l1["price"]:

            bullish = True

            events.append({
                "i": l1["i"],
                "type": "HOOK1",
                "label": "HOOK 1",
                "direction": "BULLISH"
            })

            events.append({
                "i": l2["i"],
                "type": "HOOK2",
                "label": "HOOK 2",
                "direction": "BULLISH"
            })

    # ---------------------------------------------
    # Bullish rallies: two higher pivot highs
    # ---------------------------------------------

    if len(highs) >= 2:

        h1 = highs[-2]
        h2 = highs[-1]

        if h2["price"] > h1["price"]:

            bullish = True

            events.append({
                "i": h1["i"],
                "type": "RALLY1",
                "label": "RALLY 1",
                "direction": "BULLISH"
            })

            events.append({
                "i": h2["i"],
                "type": "RALLY2",
                "label": "RALLY 2",
                "direction": "BULLISH"
            })

    # ---------------------------------------------
    # Bearish hooks: two lower pivot highs
    # ---------------------------------------------

    if len(highs) >= 2:

        h1 = highs[-2]
        h2 = highs[-1]

        if h2["price"] < h1["price"]:

            bearish = True

            events.append({
                "i": h1["i"],
                "type": "NEG_HOOK1",
                "label": "NEG HOOK 1",
                "direction": "BEARISH"
            })

            events.append({
                "i": h2["i"],
                "type": "NEG_HOOK2",
                "label": "NEG HOOK 2",
                "direction": "BEARISH"
            })

    # ---------------------------------------------
    # Bearish rallies: two lower pivot lows
    # ---------------------------------------------

    if len(lows) >= 2:

        l1 = lows[-2]
        l2 = lows[-1]

        if l2["price"] < l1["price"]:

            bearish = True

            events.append({
                "i": l1["i"],
                "type": "DOWN_RALLY1",
                "label": "DOWN RALLY 1",
                "direction": "BEARISH"
            })

            events.append({
                "i": l2["i"],
                "type": "DOWN_RALLY2",
                "label": "DOWN RALLY 2",
                "direction": "BEARISH"
            })

    # ---------------------------------------------
    # U-shaped flag at the top: H-L-H
    # Two highs approximately equal
    # ---------------------------------------------

    if len(pivots) >= 3:

        a, b, c = pivots[-3:]

        if (
            a["type"] == "H"
            and b["type"] == "L"
            and c["type"] == "H"
            and relative_difference(a["price"], c["price"])
            <= PIVOT_EQUAL_TOLERANCE
        ):

            events.append({
                "i": b["i"],
                "type": "U_FLAG",
                "label": "U FLAG",
                "direction": "BULLISH"
            })

    # ---------------------------------------------
    # Inverted U at the bottom: L-H-L
    # Two lows approximately equal
    # ---------------------------------------------

    if len(pivots) >= 3:

        a, b, c = pivots[-3:]

        if (
            a["type"] == "L"
            and b["type"] == "H"
            and c["type"] == "L"
            and relative_difference(a["price"], c["price"])
            <= PIVOT_EQUAL_TOLERANCE
        ):

            events.append({
                "i": b["i"],
                "type": "INVERTED_U",
                "label": "INVERTED U",
                "direction": "BEARISH"
            })

    # ---------------------------------------------
    # Final Top / Final Bottom
    # ---------------------------------------------

    if highs:

        last_high = highs[-1]

        recent_highs = highs[-4:]

        if len(recent_highs) >= 2:

            top_reference = max(
                p["price"] for p in recent_highs
            )

            if relative_difference(
                last_high["price"],
                top_reference
            ) <= PIVOT_EQUAL_TOLERANCE:

                events.append({
                    "i": last_high["i"],
                    "type": "FINAL_TOP",
                    "label": "FINAL TOP",
                    "direction": "BEARISH"
                })

    if lows:

        last_low = lows[-1]

        recent_lows = lows[-4:]

        if len(recent_lows) >= 2:

            bottom_reference = min(
                p["price"] for p in recent_lows
            )

            if relative_difference(
                last_low["price"],
                bottom_reference
            ) <= PIVOT_EQUAL_TOLERANCE:

                events.append({
                    "i": last_low["i"],
                    "type": "FINAL_BOTTOM",
                    "label": "FINAL F",
                    "direction": "BULLISH"
                })

    return {
        "events": events,
        "bullish": bullish,
        "bearish": bearish
    }


# =========================================================
# MARKET CLASSIFICATION
# =========================================================

def classify(candles, confirm_candles, pivots, structure, lvs, sellers):

    last = candles[-1]

    highs = [p for p in pivots if p["type"] == "H"]
    lows = [p for p in pivots if p["type"] == "L"]

    last_high = (
        highs[-1]["price"]
        if highs else max(c["high"] for c in candles[-30:])
    )

    last_low = (
        lows[-1]["price"]
        if lows else min(c["low"] for c in candles[-30:])
    )

    m15_bearish = (
        len(confirm_candles) >= 3
        and confirm_candles[-1]["close"]
        < confirm_candles[-2]["close"]
        and confirm_candles[-1]["close"]
        < confirm_candles[-1]["open"]
    )

    m15_bullish = (
        len(confirm_candles) >= 3
        and confirm_candles[-1]["close"]
        > confirm_candles[-2]["close"]
        and confirm_candles[-1]["close"]
        > confirm_candles[-1]["open"]
    )

    if len(lows) >= 2 and last["close"] < last_low:

        stage = "BREAKDOWN"
        explanation = "قیمت زیر آخرین کف پیوت بسته شده است."

    elif len(highs) >= 2 and last["close"] > last_high:

        stage = "BREAKOUT"
        explanation = "قیمت بالاتر از آخرین سقف پیوت بسته شده است."

    elif sellers and sellers[-1]["i"] >= len(candles) - 3:

        stage = "SELLERS_MOVE_IN"
        explanation = "نشانه ورود فروشندگان با کندل نزولی و حجم بالاتر دیده شده است."

    elif structure["bearish"] and m15_bearish:

        stage = "BEARISH_STRUCTURE"
        explanation = "ساختار پیوت‌ها نزولی است و تایم‌فریم ۱۵ دقیقه نیز نزولی است."

    elif structure["bullish"] and m15_bullish:

        stage = "BULLISH_STRUCTURE"
        explanation = "ساختار پیوت‌ها صعودی است و تایم‌فریم ۱۵ دقیقه نیز صعودی است."

    elif structure["bearish"]:

        stage = "BEARISH_DEVELOPING"
        explanation = "نشانه‌هایی از ساختار نزولی دیده می‌شود."

    elif structure["bullish"]:

        stage = "BULLISH_DEVELOPING"
        explanation = "نشانه‌هایی از ساختار صعودی دیده می‌شود."

    else:

        stage = "TRANSITION_OR_UNCLEAR"
        explanation = "ساختار مشخصی تأیید نشده است."

    return {
        "stage": stage,
        "explanation": explanation,
        "close": last["close"],
        "last_high": last_high,
        "last_low": last_low,
        "m15_bearish": m15_bearish,
        "m15_bullish": m15_bullish,
        "lvs_count": len(lvs),
        "sellers_count": len(sellers)
    }


# =========================================================
# CHART
# =========================================================

def make_chart(name, symbol, candles, pivots, result,
               structure, lvs, sellers):

    fig, ax = plt.subplots(figsize=(17, 9))

    width = 0.62

    # Candlesticks

    for i, c in enumerate(candles):

        bullish = c["close"] >= c["open"]

        candle_color = (
            "#16a34a" if bullish else "#dc2626"
        )

        ax.plot(
            [i, i],
            [c["low"], c["high"]],
            color=candle_color,
            linewidth=1
        )

        bottom = min(c["open"], c["close"])
        height = abs(c["close"] - c["open"])

        if height == 0:
            height = max(
                (c["high"] - c["low"]) * 0.01,
                1e-10
            )

        rect = patches.Rectangle(
            (i - width / 2, bottom),
            width,
            height,
            facecolor=candle_color,
            edgecolor=candle_color,
            linewidth=0.7
        )

        ax.add_patch(rect)

    # Pivot points and labels

    for p in pivots[-40:]:

        marker = "^" if p["type"] == "H" else "v"

        ax.scatter(
            p["i"],
            p["price"],
            marker=marker,
            color="#2563eb",
            s=35,
            zorder=5
        )

    # Structural labels

    for event in structure["events"]:

        i = event["i"]
        candle = candles[i]

        direction = event["direction"]

        color = (
            "#15803d" if direction == "BULLISH"
            else "#b91c1c"
        )

        if event["type"] in (
            "HOOK1", "HOOK2",
            "NEG_HOOK1", "NEG_HOOK2",
            "DOWN_RALLY1", "DOWN_RALLY2",
            "FINAL_BOTTOM"
        ):

            y = candle["low"]
            offset = -18

        else:

            y = candle["high"]
            offset = 12

        ax.annotate(
            event["label"],
            (i, y),
            xytext=(0, offset),
            textcoords="offset points",
            ha="center",
            fontsize=8,
            color=color,
            fontweight="bold",
            arrowprops={
                "arrowstyle": "-",
                "color": color,
                "lw": 0.7
            }
        )

    # Low Volume Spike

    for event in lvs[-20:]:

        i = event["i"]
        candle = candles[i]

        color = (
            "#0ea5e9"
            if event["direction"] == "BULLISH"
            else "#9333ea"
        )

        ax.annotate(
            event["label"],
            (i, candle["high"]),
            xytext=(0, 27),
            textcoords="offset points",
            ha="center",
            fontsize=8,
            color=color,
            fontweight="bold",
            arrowprops={
                "arrowstyle": "->",
                "color": color
            }
        )

    # Sellers Move In

    for event in sellers[-15:]:

        i = event["i"]
        candle = candles[i]

        ax.annotate(
            "SELLERS MOVE IN",
            (i, candle["high"]),
            xytext=(0, 35),
            textcoords="offset points",
            ha="center",
            fontsize=8,
            color="#dc2626",
            fontweight="bold",
            arrowprops={
                "arrowstyle": "->",
                "color": "#dc2626"
            }
        )

    # Last pivot levels

    ax.axhline(
        result["last_high"],
        linestyle="--",
        linewidth=0.9,
        color="#dc2626",
        alpha=0.6,
        label="Last Pivot High"
    )

    ax.axhline(
        result["last_low"],
        linestyle="--",
        linewidth=0.9,
        color="#16a34a",
        alpha=0.6,
        label="Last Pivot Low"
    )

    # Title

    ax.set_title(
        f"{name} | {symbol} | {TIMEFRAME}\n"
        f"Stage: {result['stage']} | "
        f"M15 Bullish: {result['m15_bullish']} | "
        f"M15 Bearish: {result['m15_bearish']}",
        fontsize=12
    )

    # X-axis time labels

    step = max(1, len(candles) // 12)

    positions = list(range(0, len(candles), step))

    labels = [
        datetime.fromtimestamp(
            candles[i]["time"],
            tz=timezone.utc
        ).strftime("%m-%d %H:%M")
        for i in positions
    ]

    ax.set_xticks(positions)
    ax.set_xticklabels(labels, rotation=35, ha="right")

    ax.set_ylabel("Price")
    ax.grid(True, alpha=0.22)
    ax.legend(loc="best")

    fig.tight_layout()

    chart_file = f"market_cycle_{name.lower()}.png"

    fig.savefig(chart_file, dpi=150)
    plt.close(fig)

    return chart_file


# =========================================================
# TELEGRAM
# =========================================================

def telegram_send(message):

    if not BOT_TOKEN or not CHAT_ID:
        print("Telegram secrets are not configured.")
        return

    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"

    response = requests.post(
        url,
        json={
            "chat_id": CHAT_ID,
            "text": message,
            "disable_web_page_preview": True
        },
        timeout=20
    )

    response.raise_for_status()


def telegram_photo(chart_file, caption):

    if not BOT_TOKEN or not CHAT_ID:
        return

    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto"

    with open(chart_file, "rb") as photo:

        response = requests.post(
            url,
            data={
                "chat_id": CHAT_ID,
                "caption": caption[:1000]
            },
            files={
                "photo": photo
            },
            timeout=30
        )

    response.raise_for_status()


# =========================================================
# DATABASE: INDEPENDENT STATE PER SYMBOL
# =========================================================

def save_and_check_notification(symbol, stage):

    con = sqlite3.connect(DB_FILE)

    con.execute("""
        CREATE TABLE IF NOT EXISTS cycle_state (
            symbol TEXT PRIMARY KEY,
            stage TEXT NOT NULL,
            last_alert INTEGER NOT NULL
        )
    """)

    row = con.execute(
        """
        SELECT stage, last_alert
        FROM cycle_state
        WHERE symbol = ?
        """,
        (symbol,)
    ).fetchone()

    now = int(time.time())

    changed = (
        row is None
        or row[0] != stage
    )

    heartbeat_due = (
        row is None
        or now - row[1] >= HEARTBEAT_SECONDS
    )

    should_alert = changed or heartbeat_due

    if row is None:

        con.execute(
            """
            INSERT INTO cycle_state
            (symbol, stage, last_alert)
            VALUES (?, ?, ?)
            """,
            (symbol, stage, now)
        )

    else:

        last_alert = now if should_alert else row[1]

        con.execute(
            """
            UPDATE cycle_state
            SET stage = ?, last_alert = ?
            WHERE symbol = ?
            """,
            (stage, last_alert, symbol)
        )

    con.commit()
    con.close()

    return should_alert


# =========================================================
# REPORT
# =========================================================

def build_message(name, symbol, result, structure, lvs, sellers):

    now = datetime.now(timezone.utc).strftime(
        "%Y-%m-%d %H:%M UTC"
    )

    event_names = [
        e["label"] for e in structure["events"]
    ]

    return (
        f"MARKET CYCLE DETECTOR\n"
        f"Asset: {name}\n"
        f"Symbol: {symbol}\n"
        f"Timeframe: {TIMEFRAME}\n"
        f"Confirmation: {CONFIRM_TIMEFRAME}\n"
        f"Stage: {result['stage']}\n"
        f"Price: {result['close']}\n"
        f"Last Pivot High: {result['last_high']}\n"
        f"Last Pivot Low: {result['last_low']}\n"
        f"M15 Bullish: {result['m15_bullish']}\n"
        f"M15 Bearish: {result['m15_bearish']}\n"
        f"Structural labels: "
        f"{', '.join(event_names) if event_names else 'None'}\n"
        f"Low Volume Spike count: {len(lvs)}\n"
        f"Sellers Move In count: {len(sellers)}\n"
        f"Note: {result['explanation']}\n"
        f"Updated: {now}\n"
        f"Paper analysis only. No trades executed."
    )


# =========================================================
# PROCESS ONE SYMBOL
# =========================================================

def process_symbol(name, symbol):

    print(f"\nProcessing {name}: {symbol}")

    candles = fetch_candles(symbol, TIMEFRAME)

    confirm = fetch_candles(
        symbol,
        CONFIRM_TIMEFRAME
    )

    pivots = find_pivots(
        candles,
        PIVOT_WINDOW
    )

    structure = detect_structure(pivots)

    lvs = detect_lvs(candles)

    sellers = detect_sellers_move_in(candles)

    result = classify(
        candles,
        confirm,
        pivots,
        structure,
        lvs,
        sellers
    )

    chart_file = make_chart(
        name,
        symbol,
        candles,
        pivots,
        result,
        structure,
        lvs,
        sellers
    )

    message = build_message(
        name,
        symbol,
        result,
        structure,
        lvs,
        sellers
    )

    print(message)

    if save_and_check_notification(
        symbol,
        result["stage"]
    ):

        telegram_send(message)

        telegram_photo(
            chart_file,
            message
        )

    else:

        print("No stage change or heartbeat alert.")

    return result


# =========================================================
# MAIN
# =========================================================

def main():

    print("MARKET CYCLE DETECTOR")
    print("Kraken Futures")
    print("GOLD + BTC")
    print("M5 analysis / M15 confirmation")
    print("Bullish + Bearish structures")
    print("Low Volume Spike detection")
    print("Paper analysis only")

    for name, symbol in SYMBOLS.items():

        try:

            process_symbol(
                name,
                symbol
            )

        except Exception as error:

            message = (
                f"MARKET CYCLE ERROR\n"
                f"Asset: {name}\n"
                f"Symbol: {symbol}\n"
                f"Error: {str(error)[:600]}"
            )

            print(message)

            try:
                telegram_send(message)
            except Exception as telegram_error:
                print(
                    f"Telegram error: {telegram_error}"
                )

    print("\nScan completed.")


if __name__ == "__main__":
    main()
