
#!/usr/bin/env python3
# ============================================================
# MARKET CYCLE DETECTOR v2.0
# Kraken Futures | GOLD + BTC
# M5 Analysis + M15 Confirmation
# PAPER ANALYSIS ONLY - NO ORDERS
# ============================================================

import os
import json
import logging
from pathlib import Path
from datetime import datetime, timezone

import requests
import pandas as pd

import matplotlib
matplotlib.use("Agg")

import matplotlib.pyplot as plt
import matplotlib.dates as mdates
from matplotlib.patches import Rectangle


# ============================================================
# CONFIG
# ============================================================

BASE_URL = "https://futures.kraken.com/api/charts/v1/trade"

MARKETS = {
    "PF_XAUTUSD": "GOLD",
    "PF_XBTUSD": "BTC",
}

TIMEFRAME = "5m"
CONFIRM_TF = "15m"

CANDLE_COUNT = 300

PIVOT_LEFT = 3
PIVOT_RIGHT = 3

STATE_FILE = Path("market_cycle_state.json")
CHART_DIR = Path("market_cycle_charts")

HEARTBEAT_SECONDS = 6 * 60 * 60

CHART_DIR.mkdir(parents=True, exist_ok=True)

TELEGRAM_TOKEN = (
    os.getenv("TELEGRAM_BOT_TOKEN")
    or os.getenv("TELEGRAM_TOKEN")
)

TELEGRAM_CHAT = (
    os.getenv("TELEGRAM_CHAT_ID")
    or os.getenv("TELEGRAM_CHAT")
)

FORCE_TELEGRAM = (
    os.getenv("FORCE_TELEGRAM", "").lower() == "true"
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s UTC | %(levelname)s | %(message)s"
)

log = logging.getLogger("MarketCycleDetector")


# ============================================================
# FETCH KRAKEN CANDLES
# ============================================================

def fetch_candles(symbol, resolution):

    url = f"{BASE_URL}/{symbol}/{resolution}"

    response = requests.get(
        url,
        timeout=25,
        headers={
            "User-Agent": "MarketCycleDetector/2.0"
        }
    )

    response.raise_for_status()

    payload = response.json()

    candles = payload.get("candles")

    if candles is None and isinstance(payload.get("data"), dict):
        candles = payload["data"].get("candles")

    if not isinstance(candles, list) or not candles:
        raise RuntimeError(
            f"{symbol} {resolution}: Kraken returned no candles"
        )

    rows = []

    for candle in candles:

        try:

            stamp = float(
                candle.get("time", candle.get("timestamp"))
            )

            if stamp > 10_000_000_000:
                stamp /= 1000

            rows.append({
                "time": pd.to_datetime(
                    stamp,
                    unit="s",
                    utc=True
                ),
                "open": float(candle["open"]),
                "high": float(candle["high"]),
                "low": float(candle["low"]),
                "close": float(candle["close"]),
                "volume": float(
                    candle.get("volume", 0) or 0
                ),
            })

        except (KeyError, TypeError, ValueError):
            continue

    df = pd.DataFrame(rows)

    if df.empty:
        raise RuntimeError(
            f"{symbol}: no valid candle data"
        )

    df = (
        df.drop_duplicates("time")
        .sort_values("time")
        .reset_index(drop=True)
    )

    if len(df) < 50:
        raise RuntimeError(
            f"{symbol}: insufficient candles: {len(df)}"
        )

    return df.tail(CANDLE_COUNT).reset_index(drop=True)


# ============================================================
# PIVOT DETECTION
# ============================================================

def find_pivots(df):

    highs = []
    lows = []

    for i in range(
        PIVOT_LEFT,
        len(df) - PIVOT_RIGHT
    ):

        window = df.iloc[
            i - PIVOT_LEFT:
            i + PIVOT_RIGHT + 1
        ]

        high = float(df.iloc[i]["high"])
        low = float(df.iloc[i]["low"])

        if high >= float(window["high"].max()):

            highs.append({
                "i": i,
                "price": high,
                "time": df.iloc[i]["time"],
                "type": "H",
            })

        if low <= float(window["low"].min()):

            lows.append({
                "i": i,
                "price": low,
                "time": df.iloc[i]["time"],
                "type": "L",
            })

    return highs, lows


def combine_pivots(highs, lows):

    pivots = highs + lows

    pivots.sort(key=lambda x: x["i"])

    return pivots


# ============================================================
# BASIC STRUCTURE FUNCTIONS
# ============================================================

def rising(values):

    return (
        len(values) >= 2
        and values[-1] > values[-2]
    )


def falling(values):

    return (
        len(values) >= 2
        and values[-1] < values[-2]
    )


def near_equal(a, b, tolerance=0.0025):

    return abs(a - b) <= (
        max(abs(a), abs(b), 1e-12) * tolerance
    )


def market_bias(df):

    closes = df["close"].tail(12)

    if len(closes) < 12:
        return "UNKNOWN"

    fast = closes.tail(4).mean()
    slow = closes.mean()

    if fast > slow * 1.001:
        return "BULLISH"

    if fast < slow * 0.999:
        return "BEARISH"

    return "NEUTRAL"


# ============================================================
# LOW VOLUME SPIKE
# Large candle + low volume
# ============================================================

def detect_low_volume_spike(df):

    markers = []

    if len(df) < 25:
        return markers

    for i in range(20, len(df)):

        candle = df.iloc[i]

        previous = df.iloc[i-20:i]

        candle_range = (
            float(candle["high"])
            - float(candle["low"])
        )

        average_range = (
            previous["high"] - previous["low"]
        ).mean()

        average_volume = previous["volume"].median()

        if average_range <= 0 or average_volume <= 0:
            continue

        large_candle = (
            candle_range >= average_range * 1.5
        )

        low_volume = (
            float(candle["volume"])
            <= average_volume * 0.60
        )

        if large_candle and low_volume:

            if candle["close"] >= candle["open"]:
                label = "BULLISH LVS"
            else:
                label = "BEARISH LVS"

            markers.append({
                "i": i,
                "price": float(candle["high"]),
                "label": label,
                "kind": "LVS",
            })

    return markers


# ============================================================
# SELLERS MOVE IN
# Bearish candle with elevated volume near recent high
# ============================================================

def detect_sellers_move_in(df, highs):

    markers = []

    if len(df) < 25:
        return markers

    recent_highs = highs[-3:]

    if not recent_highs:
        return markers

    reference_high = max(
        x["price"] for x in recent_highs
    )

    for i in range(20, len(df)):

        candle = df.iloc[i]

        previous = df.iloc[i-20:i]

        average_volume = previous["volume"].median()

        if average_volume <= 0:
            continue

        bearish = (
            float(candle["close"])
            < float(candle["open"])
        )

        elevated_volume = (
            float(candle["volume"])
            >= average_volume * 1.5
        )

        near_high = (
            float(candle["high"])
            >= reference_high * 0.997
        )

        if bearish and elevated_volume and near_high:

            markers.append({
                "i": i,
                "price": float(candle["high"]),
                "label": "SELLERS MOVE IN",
                "kind": "SELLERS",
            })

    return markers


# ============================================================
# HOOK / RALLY / U-FLAG PATTERN MARKERS
# ============================================================

def detect_structure_markers(highs, lows, pivots):

    markers = []

    # --------------------------------------------------------
    # POSITIVE HOOKS: two higher lows
    # --------------------------------------------------------

    if len(lows) >= 2:

        last_lows = lows[-2:]

        if last_lows[1]["price"] > last_lows[0]["price"]:

            markers.append({
                "i": last_lows[0]["i"],
                "price": last_lows[0]["price"],
                "label": "HOOK 1",
                "kind": "HOOK",
            })

            markers.append({
                "i": last_lows[1]["i"],
                "price": last_lows[1]["price"],
                "label": "HOOK 2",
                "kind": "HOOK",
            })

    # --------------------------------------------------------
    # POSITIVE RALLIES: two higher highs
    # --------------------------------------------------------

    if len(highs) >= 2:

        last_highs = highs[-2:]

        if last_highs[1]["price"] > last_highs[0]["price"]:

            markers.append({
                "i": last_highs[0]["i"],
                "price": last_highs[0]["price"],
                "label": "RALLY 1",
                "kind": "RALLY",
            })

            markers.append({
                "i": last_highs[1]["i"],
                "price": last_highs[1]["price"],
                "label": "RALLY 2",
                "kind": "RALLY",
            })

    # --------------------------------------------------------
    # NEGATIVE HOOKS: two lower highs
    # --------------------------------------------------------

    if len(highs) >= 2:

        last_highs = highs[-2:]

        if last_highs[1]["price"] < last_highs[0]["price"]:

            markers.append({
                "i": last_highs[0]["i"],
                "price": last_highs[0]["price"],
                "label": "NEG HOOK 1",
                "kind": "NEG_HOOK",
            })

            markers.append({
                "i": last_highs[1]["i"],
                "price": last_highs[1]["price"],
                "label": "NEG HOOK 2",
                "kind": "NEG_HOOK",
            })

    # --------------------------------------------------------
    # DOWNWARD RALLIES: two lower lows
    # --------------------------------------------------------

    if len(lows) >= 2:

        last_lows = lows[-2:]

        if last_lows[1]["price"] < last_lows[0]["price"]:

            markers.append({
                "i": last_lows[0]["i"],
                "price": last_lows[0]["price"],
                "label": "DOWN RALLY 1",
                "kind": "DOWN_RALLY",
            })

            markers.append({
                "i": last_lows[1]["i"],
                "price": last_lows[1]["price"],
                "label": "DOWN RALLY 2",
                "kind": "DOWN_RALLY",
            })

    # --------------------------------------------------------
    # U FLAG AT TOP: H-L-H with approximately equal highs
    # --------------------------------------------------------

    for i in range(len(pivots) - 2):

        p1, p2, p3 = pivots[i:i+3]

        if (
            p1["type"] == "H"
            and p2["type"] == "L"
            and p3["type"] == "H"
        ):

            if near_equal(
                p1["price"],
                p3["price"],
                0.004
            ):

                markers.append({
                    "i": p3["i"],
                    "price": p3["price"],
                    "label": "U FLAG",
                    "kind": "U_FLAG",
                })

    # --------------------------------------------------------
    # INVERTED U AT BOTTOM: L-H-L
    # --------------------------------------------------------

    for i in range(len(pivots) - 2):

        p1, p2, p3 = pivots[i:i+3]

        if (
            p1["type"] == "L"
            and p2["type"] == "H"
            and p3["type"] == "L"
        ):

            if near_equal(
                p1["price"],
                p3["price"],
                0.004
            ):

                markers.append({
                    "i": p3["i"],
                    "price": p3["price"],
                    "label": "INVERTED U",
                    "kind": "INVERTED_U",
                })

    # --------------------------------------------------------
    # FINAL TOP / FINAL BOTTOM
    # These are candidate structural points, not confirmations.
    # --------------------------------------------------------

    if highs:

        last = highs[-1]

        markers.append({
            "i": last["i"],
            "price": last["price"],
            "label": "FINAL TOP",
            "kind": "FINAL_TOP",
        })

    if lows:

        last = lows[-1]

        markers.append({
            "i": last["i"],
            "price": last["price"],
            "label": "FINAL BOTTOM",
            "kind": "FINAL_BOTTOM",
        })

    return markers


# ============================================================
# MARKET CYCLE CLASSIFICATION
# ============================================================

def classify(m5, m15):

    highs, lows = find_pivots(m5)

    pivots = combine_pivots(highs, lows)

    price = float(m5["close"].iloc[-1])

    bias15 = market_bias(m15)

    if len(highs) < 2 or len(lows) < 2:

        return {
            "stage": "INSUFFICIENT_STRUCTURE",
            "score": 0,
            "note": "تعداد پیوت‌های تأییدشده برای تشخیص چرخه کافی نیست.",
            "price": price,
            "pivot_high": highs[-1]["price"] if highs else None,
            "pivot_low": lows[-1]["price"] if lows else None,
            "bias15": bias15,
            "volume_spike": False,
            "highs": highs,
            "lows": lows,
            "pivots": pivots,
            "markers": [],
        }

    h = [x["price"] for x in highs[-3:]]
    l = [x["price"] for x in lows[-3:]]

    last_high = h[-1]
    last_low = l[-1]

    hh = rising(h[-2:])
    lh = falling(h[-2:])

    hl = rising(l[-2:])
    ll = falling(l[-2:])

    equal_highs = near_equal(h[-1], h[-2])
    equal_lows = near_equal(l[-1], l[-2])

    volume = m5["volume"].tail(30)

    volume_base = (
        volume.iloc[:-1].median()
        if len(volume) > 2
        else 0
    )

    volume_spike = bool(
        volume_base > 0
        and volume.iloc[-1] > volume_base * 1.8
    )

    recent_high = max(h[-2:])
    recent_low = min(l[-2:])

    closes = m5["close"].tail(3)

    breakdown = (
        float(closes.iloc[-1]) < recent_low
        and float(closes.iloc[-2]) < recent_low
    )

    breakout = (
        float(closes.iloc[-1]) > recent_high
        and float(closes.iloc[-2]) > recent_high
    )

    bull_points = 12 if bias15 == "BULLISH" else 0
    bear_points = 12 if bias15 == "BEARISH" else 0

    if breakout:

        stage = "MARKUP_BREAKOUT"
        score = min(92, 72 + bull_points)

        note = (
            "بسته‌شدن دو کندل زیرساختی بالای سقف اخیر؛ "
            "شکست صعودی در حال تأیید است."
        )

    elif breakdown:

        stage = "MARKDOWN_BREAKDOWN"
        score = min(92, 72 + bear_points)

        note = (
            "بسته‌شدن دو کندل زیر کف ساختاری؛ "
            "شکست نزولی در حال تأیید است."
        )

    elif hh and hl:

        stage = "MARKUP"
        score = min(88, 65 + bull_points)

        note = (
            "سقف بالاتر و کف بالاتر؛ "
            "ساختار کوتاه‌مدت صعودی است."
        )

    elif lh and ll:

        stage = "MARKDOWN"
        score = min(88, 65 + bear_points)

        note = (
            "سقف پایین‌تر و کف پایین‌تر؛ "
            "ساختار کوتاه‌مدت نزولی است."
        )

    elif (equal_highs or lh) and bias15 != "BEARISH":

        stage = "DISTRIBUTION_TOP"

        score = (
            62
            + (8 if equal_highs else 0)
            + (5 if volume_spike else 0)
        )

        note = (
            "پیشروی سقف‌ها متوقف یا ضعیف شده؛ "
            "توزیع احتمالی است، اما شکست نزولی تأیید نشده."
        )

    elif (equal_lows or hl) and bias15 != "BULLISH":

        stage = "ACCUMULATION_BOTTOM"

        score = (
            62
            + (8 if equal_lows else 0)
            + (5 if volume_spike else 0)
        )

        note = (
            "فشار نزولی در کف ضعیف شده؛ "
            "انباشت احتمالی است، اما شکست صعودی تأیید نشده."
        )

    else:

        stage = "TRANSITION"
        score = 52

        note = (
            "ساختار بینابینی است و جهت روشن یا شکست تأییدشده‌ای دیده نمی‌شود."
        )

    if bias15 == "BEARISH" and stage in (
        "DISTRIBUTION_TOP",
        "MARKUP"
    ):

        note += " زمینه تایم‌فریم ۱۵ دقیقه نزولی است."

    elif bias15 == "BULLISH" and stage in (
        "ACCUMULATION_BOTTOM",
        "MARKDOWN"
    ):

        note += " زمینه تایم‌فریم ۱۵ دقیقه صعودی است."

    markers = detect_structure_markers(
        highs,
        lows,
        pivots
    )

    markers.extend(
        detect_low_volume_spike(m5)
    )

    markers.extend(
        detect_sellers_move_in(m5, highs)
    )

    return {
        "stage": stage,
        "score": min(95, int(score)),
        "note": note,
        "price": price,
        "pivot_high": last_high,
        "pivot_low": last_low,
        "bias15": bias15,
        "volume_spike": volume_spike,
        "highs": highs,
        "lows": lows,
        "pivots": pivots,
        "markers": markers,
    }


# ============================================================
# JSON STATE
# No SQLite and no old database schema.
# ============================================================

def load_state():

    try:

        if not STATE_FILE.exists():
            return {}

        data = json.loads(
            STATE_FILE.read_text(encoding="utf-8")
        )

        if isinstance(data, dict):
            return data

        return {}

    except Exception as exc:

        log.warning(
            "Could not read state file. Starting fresh: %s",
            exc
        )

        return {}


def save_state(state):

    temporary_file = STATE_FILE.with_suffix(".tmp")

    temporary_file.write_text(
        json.dumps(
            state,
            ensure_ascii=False,
            indent=2
        ),
        encoding="utf-8"
    )

    temporary_file.replace(STATE_FILE)


def should_send_alert(state, symbol, stage, now):

    previous = state.get(symbol, {})

    previous_stage = previous.get("stage")

    previous_sent = float(
        previous.get("sent_at", 0)
    )

    changed = previous_stage != stage

    heartbeat_due = (
        now.timestamp() - previous_sent
        >= HEARTBEAT_SECONDS
    )

    return changed or heartbeat_due or FORCE_TELEGRAM


# ============================================================
# CHART DRAWING
# ============================================================

def make_chart(symbol, label, df, result):

    path = CHART_DIR / (
        f"{label.lower()}_market_cycle.png"
    )

    view = df.tail(100).copy()

    fig, ax = plt.subplots(figsize=(16, 9))

    # --------------------------------------------------------
    # Candlesticks
    # --------------------------------------------------------

    for _, candle in view.iterrows():

        x = mdates.date2num(candle["time"])

        bullish = (
            candle["close"] >= candle["open"]
        )

        body_color = (
            "green" if bullish else "red"
        )

        ax.plot(
            [x, x],
            [candle["low"], candle["high"]],
            color=body_color,
            linewidth=1
        )

        body_low = min(
            candle["open"],
            candle["close"]
        )

        body_height = abs(
            candle["close"] - candle["open"]
        )

        if body_height == 0:
            body_height = max(
                abs(candle["close"]) * 0.00005,
                0.00001
            )

        rectangle = Rectangle(
            (x - 0.0012, body_low),
            0.0024,
            body_height,
            facecolor=body_color,
            edgecolor=body_color,
            alpha=0.75
        )

        ax.add_patch(rectangle)

    # --------------------------------------------------------
    # Last pivot levels
    # --------------------------------------------------------

    if result.get("pivot_high") is not None:

        ax.axhline(
            result["pivot_high"],
            linestyle="--",
            linewidth=1,
            color="darkred",
            alpha=0.7,
            label="Last Pivot High"
        )

    if result.get("pivot_low") is not None:

        ax.axhline(
            result["pivot_low"],
            linestyle="--",
            linewidth=1,
            color="darkgreen",
            alpha=0.7,
            label="Last Pivot Low"
        )

    # --------------------------------------------------------
    # Pivot points
    # --------------------------------------------------------

    for pivot in result.get("pivots", []):

        if pivot["i"] < view.index.min():
            continue

        color = (
            "red" if pivot["type"] == "H"
            else "green"
        )

        marker = (
            "^" if pivot["type"] == "H"
            else "v"
        )

        ax.scatter(
            pivot["time"],
            pivot["price"],
            color=color,
            marker=marker,
            s=35,
            zorder=5
        )

    # --------------------------------------------------------
    # Pattern markers
    # --------------------------------------------------------

    marker_colors = {
        "HOOK": "blue",
        "RALLY": "green",
        "NEG_HOOK": "red",
        "DOWN_RALLY": "darkred",
        "U_FLAG": "purple",
        "INVERTED_U": "orange",
        "FINAL_TOP": "darkred",
        "FINAL_BOTTOM": "darkgreen",
        "SELLERS": "black",
        "LVS": "magenta",
    }

    for marker in result.get("markers", []):

        i = marker["i"]

        if i not in df.index:
            continue

        if i < view.index.min():
            continue

        candle_time = df.loc[i, "time"]

        color = marker_colors.get(
            marker["kind"],
            "black"
        )

        ax.scatter(
            candle_time,
            marker["price"],
            color=color,
            s=65,
            zorder=8
        )

        ax.annotate(
            marker["label"],
            (candle_time, marker["price"]),
            xytext=(0, 12),
            textcoords="offset points",
            ha="center",
            fontsize=7,
            color=color,
            fontweight="bold",
            bbox={
                "boxstyle": "round,pad=0.2",
                "fc": "white",
                "ec": color,
                "alpha": 0.8
            }
        )

    # --------------------------------------------------------
    # Chart titles
    # --------------------------------------------------------

    ax.set_title(
        f"{label} | {symbol} | "
        f"{result['stage']} | "
        f"Score {result['score']}/100",
        fontsize=13,
        fontweight="bold"
    )

    ax.set_xlabel("UTC")
    ax.set_ylabel("Price")

    ax.grid(alpha=0.25)

    ax.xaxis_date()

    ax.xaxis.set_major_formatter(
        mdates.DateFormatter(
            "%m-%d %H:%M",
            tz=timezone.utc
        )
    )

    ax.legend(loc="best")

    fig.autofmt_xdate()

    fig.tight_layout()

    fig.savefig(
        path,
        dpi=150,
        bbox_inches="tight"
    )

    plt.close(fig)

    return path


# ============================================================
# TELEGRAM
# ============================================================

def telegram_send(message, photo_path=None):

    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT:

        log.warning(
            "Telegram secrets are missing."
        )

        return False

    base_url = (
        f"https://api.telegram.org/bot{TELEGRAM_TOKEN}"
    )

    try:

        if photo_path and Path(photo_path).exists():

            with open(photo_path, "rb") as photo:

                response = requests.post(
                    base_url + "/sendPhoto",
                    data={
                        "chat_id": TELEGRAM_CHAT,
                        "caption": message[:1024],
                    },
                    files={
                        "photo": photo
                    },
                    timeout=35
                )

        else:

            response = requests.post(
                base_url + "/sendMessage",
                data={
                    "chat_id": TELEGRAM_CHAT,
                    "text": message,
                    "disable_web_page_preview": True,
                },
                timeout=25
            )

        response.raise_for_status()

        data = response.json()

        if not data.get("ok"):

            log.error(
                "Telegram rejected message: %s",
                data
            )

            return False

        return True

    except Exception as exc:

        log.exception(
            "Telegram send failed: %s",
            exc
        )

        return False


# ============================================================
# REPORT
# ============================================================

def format_report(symbol, label, result, updated):

    return (
        f"MARKET CYCLE DETECTOR | {label}\n"
        f"Symbol: {symbol}\n"
        f"Stage: {result['stage']}\n"
        f"Price: {result['price']:.4f}\n"
        f"Heuristic score: {result['score']}/100\n"
        f"15m context: {result['bias15']}\n"
        f"Last pivot high: {result['pivot_high']}\n"
        f"Last pivot low: {result['pivot_low']}\n"
        f"Volume spike: "
        f"{'YES' if result['volume_spike'] else 'NO'}\n"
        f"Detected markers: "
        f"{len(result.get('markers', []))}\n"
        f"Note: {result['note']}\n"
        f"Updated: {updated}\n"
        f"Paper analysis only. No orders executed."
    )


# ============================================================
# MAIN
# ============================================================

def main():

    log.info("Starting Market Cycle Detector v2.0")

    log.info(
        "Markets: %s",
        list(MARKETS.keys())
    )

    state = load_state()

    now = datetime.now(timezone.utc)

    updated = now.strftime(
        "%Y-%m-%d %H:%M UTC"
    )

    successful = 0

    for symbol, label in MARKETS.items():

        try:

            log.info(
                "Analyzing %s (%s)",
                label,
                symbol
            )

            # M5 main analysis
            m5 = fetch_candles(
                symbol,
                TIMEFRAME
            )

            # M15 confirmation
            m15 = fetch_candles(
                symbol,
                CONFIRM_TF
            )

            result = classify(
                m5,
                m15
            )

            chart = make_chart(
                symbol,
                label,
                m5,
                result
            )

            report = format_report(
                symbol,
                label,
                result,
                updated
            )

            print("\n" + report)

            alert_due = should_send_alert(
                state,
                symbol,
                result["stage"],
                now
            )

            if alert_due:

                sent = telegram_send(
                    report,
                    chart
                )

                if sent:

                    state[symbol] = {
                        "stage": result["stage"],
                        "sent_at": now.timestamp(),
                        "price": result["price"],
                    }

            else:

                previous = state.get(
                    symbol,
                    {}
                )

                state[symbol] = {
                    "stage": result["stage"],
                    "sent_at": previous.get(
                        "sent_at",
                        now.timestamp()
                    ),
                    "price": result["price"],
                }

            successful += 1

        except Exception as exc:

            log.exception(
                "%s analysis failed",
                symbol
            )

            error_message = (
                f"MARKET CYCLE ERROR\n"
                f"Asset: {label}\n"
                f"Symbol: {symbol}\n"
                f"Error: {type(exc).__name__}: {exc}"
            )

            print(error_message)

            telegram_send(error_message)

    save_state(state)

    if successful == 0:

        raise SystemExit(
            "No markets were successfully analyzed."
        )

    log.info(
        "Completed: %d/%d markets",
        successful,
        len(MARKETS)
    )


if __name__ == "__main__":

    main()
