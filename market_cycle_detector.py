
#!/usr/bin/env python3
# MARKET CYCLE DETECTOR v2.2
# Kraken Futures: GOLD + BTC
# OHLC Candlestick + Market Cycle Markers
# Paper analysis only. No orders are executed.

import os
import json
import logging
from datetime import datetime, timezone
from pathlib import Path

import requests
import pandas as pd
import matplotlib

matplotlib.use("Agg")

import matplotlib.pyplot as plt
import matplotlib.dates as mdates
import matplotlib.patches as patches
from matplotlib.gridspec import GridSpec


# ============================================================
# CONFIGURATION
# ============================================================

BASE_URL = "https://futures.kraken.com/api/charts/v1/trade"

MARKETS = {
    "PF_XAUTUSD": "GOLD",
    "PF_XBTUSD": "BTC",
}

TIMEFRAME = "5m"
CONFIRM_TF = "15m"

PIVOT_LEFT = 3
PIVOT_RIGHT = 3
CANDLE_COUNT = 300

CHART_CANDLES = 120

STATE_FILE = Path("market_cycle_state.json")
CHART_DIR = Path("market_cycle_charts")

CHART_DIR.mkdir(exist_ok=True)

BOT_TOKEN = (
    os.getenv("TELEGRAM_BOT_TOKEN")
    or os.getenv("TELEGRAM_TOKEN")
)

CHAT_ID = (
    os.getenv("TELEGRAM_CHAT_ID")
    or os.getenv("TELEGRAM_CHAT")
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s UTC | %(levelname)s | %(message)s",
)

log = logging.getLogger("market-cycle")


# ============================================================
# DATA
# ============================================================

def fetch_candles(symbol, resolution):

    url = f"{BASE_URL}/{symbol}/{resolution}"

    response = requests.get(
        url,
        timeout=25,
        headers={
            "User-Agent": "MarketCycleDetector/2.2"
        },
    )

    response.raise_for_status()

    payload = response.json()
    candles = payload.get("candles")

    if not isinstance(candles, list) or not candles:
        raise RuntimeError(
            f"{symbol}: Kraken returned no candles"
        )

    rows = []

    for candle in candles:

        try:

            rows.append({
                "time": pd.to_datetime(
                    int(candle["time"]),
                    unit="ms",
                    utc=True,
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
            f"{symbol}: no valid candles"
        )

    df = (
        df.drop_duplicates("time")
        .sort_values("time")
        .reset_index(drop=True)
    )

    if len(df) < 50:
        raise RuntimeError(
            f"{symbol}: too few candles ({len(df)})"
        )

    return df.tail(CANDLE_COUNT).reset_index(drop=True)


# ============================================================
# PIVOTS
# ============================================================

def find_pivots(df):

    highs = []
    lows = []

    for i in range(
        PIVOT_LEFT,
        len(df) - PIVOT_RIGHT
    ):

        high = float(df.loc[i, "high"])
        low = float(df.loc[i, "low"])

        high_window = df.loc[
            i-PIVOT_LEFT:i+PIVOT_RIGHT,
            "high",
        ]

        low_window = df.loc[
            i-PIVOT_LEFT:i+PIVOT_RIGHT,
            "low",
        ]

        if (
            high == high_window.max()
            and (high_window == high).sum() == 1
        ):

            highs.append({
                "i": i,
                "price": high,
                "type": "H",
            })

        if (
            low == low_window.min()
            and (low_window == low).sum() == 1
        ):

            lows.append({
                "i": i,
                "price": low,
                "type": "L",
            })

    return highs, lows


def combine_pivots(highs, lows):

    points = sorted(
        highs + lows,
        key=lambda x: x["i"],
    )

    result = []

    for point in points:

        if not result:

            result.append(point)
            continue

        previous = result[-1]

        if point["type"] == previous["type"]:

            if point["type"] == "H":

                if point["price"] > previous["price"]:
                    result[-1] = point

            else:

                if point["price"] < previous["price"]:
                    result[-1] = point

        else:

            result.append(point)

    return result


# ============================================================
# BASIC HELPERS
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
        max(abs(a), abs(b), 1e-12)
        * tolerance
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
# ============================================================

def detect_lvs(df):

    markers = []

    for i in range(20, len(df)):

        candle = df.iloc[i]

        previous = df.iloc[i-20:i]

        candle_range = (
            candle["high"] - candle["low"]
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
            candle["volume"] <= average_volume * 0.60
        )

        if large_candle and low_volume:

            if candle["close"] > candle["open"]:

                markers.append({
                    "i": i,
                    "price": candle["low"],
                    "label": "BLVS",
                    "kind": "bullish_lvs",
                })

            elif candle["close"] < candle["open"]:

                markers.append({
                    "i": i,
                    "price": candle["high"],
                    "label": "SLVS",
                    "kind": "bearish_lvs",
                })

    return markers


# ============================================================
# SELLERS MOVE IN
# ============================================================

def detect_sellers_move_in(df, highs):

    markers = []

    if len(highs) < 1:
        return markers

    recent_highs = highs[-5:]

    for i in range(20, len(df)):

        candle = df.iloc[i]

        previous = df.iloc[i-20:i]

        average_volume = previous["volume"].median()

        if average_volume <= 0:
            continue

        bearish = candle["close"] < candle["open"]

        high_volume = (
            candle["volume"] >= average_volume * 1.5
        )

        near_pivot = any(
            abs(candle["high"] - p["price"])
            <= p["price"] * 0.003
            for p in recent_highs
        )

        if bearish and high_volume and near_pivot:

            markers.append({
                "i": i,
                "price": candle["high"],
                "label": "SMI",
                "kind": "sellers_move_in",
            })

    return markers


# ============================================================
# MARKET CYCLE SEQUENCE
# ============================================================

def detect_cycle_markers(df, pivots):

    markers = []

    if len(pivots) < 3:
        return markers

    # Work with the latest confirmed pivot sequence.
    recent = pivots[-12:]

    # --------------------------------------------------------
    # BULLISH CYCLE
    # --------------------------------------------------------

    bullish_lows = [
        p for p in recent if p["type"] == "L"
    ]

    bullish_highs = [
        p for p in recent if p["type"] == "H"
    ]

    if len(bullish_lows) >= 2:

        hook1 = bullish_lows[-2]
        hook2 = bullish_lows[-1]

        if hook1["i"] < hook2["i"]:

            markers.append({
                "i": hook1["i"],
                "price": hook1["price"],
                "label": "H1",
                "kind": "hook",
            })

            markers.append({
                "i": hook2["i"],
                "price": hook2["price"],
                "label": "H2",
                "kind": "hook",
            })

    if len(bullish_highs) >= 2:

        rally1 = bullish_highs[-2]
        rally2 = bullish_highs[-1]

        if rally1["i"] < rally2["i"]:

            markers.append({
                "i": rally1["i"],
                "price": rally1["price"],
                "label": "R1",
                "kind": "rally",
            })

            markers.append({
                "i": rally2["i"],
                "price": rally2["price"],
                "label": "R2",
                "kind": "rally",
            })

    # U-shaped flag:
    # High -> Low -> High sequence.
    for j in range(len(recent) - 2):

        a, b, c = recent[j:j+3]

        if (
            a["type"] == "H"
            and b["type"] == "L"
            and c["type"] == "H"
            and a["i"] < b["i"] < c["i"]
        ):

            if (
                b["price"] < a["price"]
                and b["price"] < c["price"]
            ):

                markers.append({
                    "i": b["i"],
                    "price": b["price"],
                    "label": "U-F",
                    "kind": "bullish_flag",
                })

    # Final Bottom:
    # Lowest confirmed pivot low in recent structure.
    if bullish_lows:

        final_bottom = min(
            bullish_lows,
            key=lambda p: p["price"],
        )

        markers.append({
            "i": final_bottom["i"],
            "price": final_bottom["price"],
            "label": "FB",
            "kind": "final_bottom",
        })

    # --------------------------------------------------------
    # BEARISH CYCLE
    # --------------------------------------------------------

    bearish_highs = [
        p for p in recent if p["type"] == "H"
    ]

    bearish_lows = [
        p for p in recent if p["type"] == "L"
    ]

    if len(bearish_highs) >= 2:

        hook1 = bearish_highs[-2]
        hook2 = bearish_highs[-1]

        if hook1["i"] < hook2["i"]:

            markers.append({
                "i": hook1["i"],
                "price": hook1["price"],
                "label": "H1-",
                "kind": "negative_hook",
            })

            markers.append({
                "i": hook2["i"],
                "price": hook2["price"],
                "label": "H2-",
                "kind": "negative_hook",
            })

    if len(bearish_lows) >= 2:

        rally1 = bearish_lows[-2]
        rally2 = bearish_lows[-1]

        if rally1["i"] < rally2["i"]:

            markers.append({
                "i": rally1["i"],
                "price": rally1["price"],
                "label": "R1-",
                "kind": "negative_rally",
            })

            markers.append({
                "i": rally2["i"],
                "price": rally2["price"],
                "label": "R2-",
                "kind": "negative_rally",
            })

    # Inverted U:
    # Low -> High -> Low sequence.
    for j in range(len(recent) - 2):

        a, b, c = recent[j:j+3]

        if (
            a["type"] == "L"
            and b["type"] == "H"
            and c["type"] == "L"
            and a["i"] < b["i"] < c["i"]
        ):

            if (
                b["price"] > a["price"]
                and b["price"] > c["price"]
            ):

                markers.append({
                    "i": b["i"],
                    "price": b["price"],
                    "label": "IU-F",
                    "kind": "bearish_flag",
                })

    # Final Top:
    if bearish_highs:

        final_top = max(
            bearish_highs,
            key=lambda p: p["price"],
        )

        markers.append({
            "i": final_top["i"],
            "price": final_top["price"],
            "label": "FT",
            "kind": "final_top",
        })

    return markers


# ============================================================
# CLASSIFICATION
# ============================================================

def classify(m5, m15):

    highs, lows = find_pivots(m5)

    pivots = combine_pivots(highs, lows)

    price = float(m5.close.iloc[-1])

    bias15 = market_bias(m15)

    if len(highs) < 2 or len(lows) < 2:

        return {
            "stage": "INSUFFICIENT_STRUCTURE",
            "score": 0,
            "note": "پیوت‌های تأییدشده کافی نیست.",
            "price": price,
            "pivot_high": highs[-1]["price"] if highs else None,
            "pivot_low": lows[-1]["price"] if lows else None,
            "bias15": bias15,
            "volume_spike": False,
            "markers": [],
            "pivots": pivots,
        }

    h = [p["price"] for p in highs[-3:]]
    l = [p["price"] for p in lows[-3:]]

    last_high = h[-1]
    last_low = l[-1]

    hh = rising(h[-2:])
    lh = falling(h[-2:])

    hl = rising(l[-2:])
    ll = falling(l[-2:])

    equal_highs = near_equal(h[-1], h[-2])
    equal_lows = near_equal(l[-1], l[-2])

    vol = m5["volume"].tail(30)

    vol_base = (
        vol.iloc[:-1].median()
        if len(vol) > 2
        else 0
    )

    volume_spike = bool(
        vol_base > 0
        and vol.iloc[-1] > vol_base * 1.8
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

    bull_pts = 12 if bias15 == "BULLISH" else 0
    bear_pts = 12 if bias15 == "BEARISH" else 0

    if breakout:

        stage = "MARKUP_BREAKOUT"
        score = min(92, 72 + bull_pts)

        note = "شکست صعودی سقف ساختاری در حال تأیید است."

    elif breakdown:

        stage = "MARKDOWN_BREAKDOWN"
        score = min(92, 72 + bear_pts)

        note = "شکست نزولی کف ساختاری در حال تأیید است."

    elif hh and hl:

        stage = "MARKUP"
        score = min(88, 65 + bull_pts)

        note = "سقف بالاتر و کف بالاتر؛ ساختار صعودی."

    elif lh and ll:

        stage = "MARKDOWN"
        score = min(88, 65 + bear_pts)

        note = "سقف پایین‌تر و کف پایین‌تر؛ ساختار نزولی."

    elif (equal_highs or lh) and bias15 != "BEARISH":

        stage = "DISTRIBUTION_TOP"

        score = (
            62
            + (8 if equal_highs else 0)
            + (5 if volume_spike else 0)
        )

        note = "توزیع احتمالی در سقف؛ شکست نزولی تأیید نشده."

    elif (equal_lows or hl) and bias15 != "BULLISH":

        stage = "ACCUMULATION_BOTTOM"

        score = (
            62
            + (8 if equal_lows else 0)
            + (5 if volume_spike else 0)
        )

        note = "انباشت احتمالی در کف؛ شکست صعودی تأیید نشده."

    else:

        stage = "TRANSITION"
        score = 52

        note = "ساختار بینابینی و بدون جهت روشن."

    # All chart markers.
    markers = detect_cycle_markers(m5, pivots)

    markers.extend(
        detect_lvs(m5)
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
        "markers": markers,
        "pivots": pivots,
    }


# ============================================================
# CANDLESTICK CHART
# ============================================================

def make_chart(symbol, df, result):

    path = CHART_DIR / (
        f"{symbol.lower()}_market_cycle.png"
    )

    view = df.tail(CHART_CANDLES).copy()

    offset = len(df) - len(view)

    view = view.reset_index(drop=True)

    fig = plt.figure(
        figsize=(17, 10),
        facecolor="#101820",
    )

    gs = GridSpec(
        5,
        1,
        figure=fig,
        height_ratios=[4, 0.05, 1, 0.05, 0.05],
    )

    ax = fig.add_subplot(gs[0])
    volume_ax = fig.add_subplot(
        gs[2],
        sharex=ax,
    )

    for axis in (ax, volume_ax):

        axis.set_facecolor("#101820")

        axis.tick_params(
            colors="white",
            labelsize=8,
        )

        for spine in axis.spines.values():
            spine.set_color("#52616b")

        axis.grid(
            True,
            alpha=0.15,
            color="white",
        )

    # --------------------------------------------------------
    # REAL OHLC CANDLESTICKS
    # --------------------------------------------------------

    dates = mdates.date2num(
        view["time"].dt.to_pydatetime()
    )

    if len(dates) > 1:

        candle_width = (
            dates[1] - dates[0]
        ) * 0.70

    else:

        candle_width = 0.002

    for i, candle in view.iterrows():

        x = dates[i]

        o = candle["open"]
        h = candle["high"]
        l = candle["low"]
        c = candle["close"]

        bullish = c >= o

        if bullish:

            color = "#00d084"

        else:

            color = "#ff4d5a"

        # Wick.
        ax.vlines(
            x,
            l,
            h,
            color=color,
            linewidth=1.0,
            zorder=2,
        )

        # Body.
        body_bottom = min(o, c)

        body_height = abs(c - o)

        if body_height == 0:
            body_height = max(
                abs(c) * 0.00001,
                0.000001,
            )

        rectangle = patches.Rectangle(
            (
                x - candle_width / 2,
                body_bottom,
            ),
            candle_width,
            body_height,
            facecolor=color,
            edgecolor=color,
            linewidth=0.7,
            zorder=3,
        )

        ax.add_patch(rectangle)

        # Volume bars.
        volume_ax.bar(
            x,
            candle["volume"],
            width=candle_width,
            color=color,
            alpha=0.75,
        )

    # --------------------------------------------------------
    # PIVOT LEVELS
    # --------------------------------------------------------

    if result["pivot_high"] is not None:

        ax.axhline(
            result["pivot_high"],
            color="#ff9f43",
            linestyle="--",
            linewidth=1.1,
            alpha=0.8,
            label="Last Pivot High",
        )

    if result["pivot_low"] is not None:

        ax.axhline(
            result["pivot_low"],
            color="#54a0ff",
            linestyle="--",
            linewidth=1.1,
            alpha=0.8,
            label="Last Pivot Low",
        )

    # --------------------------------------------------------
    # MARKET CYCLE MARKERS
    # --------------------------------------------------------

    marker_styles = {

        "hook": {
            "color": "#00d084",
            "offset": -18,
        },

        "rally": {
            "color": "#54a0ff",
            "offset": 18,
        },

        "negative_hook": {
            "color": "#ff9f43",
            "offset": 18,
        },

        "negative_rally": {
            "color": "#ff4d5a",
            "offset": -18,
        },

        "bullish_flag": {
            "color": "#feca57",
            "offset": -30,
        },

        "bearish_flag": {
            "color": "#c56cf0",
            "offset": 30,
        },

        "final_top": {
            "color": "#ff4757",
            "offset": 38,
        },

        "final_bottom": {
            "color": "#1dd1a1",
            "offset": -38,
        },

        "bullish_lvs": {
            "color": "#00e6a0",
            "offset": -28,
        },

        "bearish_lvs": {
            "color": "#ff6b81",
            "offset": 28,
        },

        "sellers_move_in": {
            "color": "#ff9f43",
            "offset": 35,
        },
    }

    for marker in result["markers"]:

        original_i = marker["i"]

        chart_i = original_i - offset

        if not (0 <= chart_i < len(view)):
            continue

        x = dates[chart_i]
        price = marker["price"]

        style = marker_styles.get(
            marker["kind"],
            {
                "color": "white",
                "offset": 20,
            },
        )

        color = style["color"]
        y_offset = style["offset"]

        ax.scatter(
            x,
            price,
            color=color,
            s=35,
            zorder=6,
            edgecolors="white",
            linewidths=0.35,
        )

        ax.annotate(
            marker["label"],
            xy=(x, price),
            xytext=(0, y_offset),
            textcoords="offset points",
            ha="center",
            va="center",
            fontsize=7,
            fontweight="bold",
            color="white",
            bbox={
                "boxstyle": "round,pad=0.25",
                "facecolor": color,
                "edgecolor": "none",
                "alpha": 0.90,
            },
            arrowprops={
                "arrowstyle": "-",
                "color": color,
                "lw": 0.6,
            },
            zorder=7,
        )

    # --------------------------------------------------------
    # CHART TITLE AND AXES
    # --------------------------------------------------------

    label = MARKETS.get(symbol, symbol)

    ax.set_title(
        f"{label} | {TIMEFRAME} | "
        f"{result['stage']} | "
        f"Score {result['score']}/100",
        color="white",
        fontsize=13,
        fontweight="bold",
        pad=14,
    )

    ax.set_ylabel(
        "Price",
        color="white",
    )

    volume_ax.set_ylabel(
        "Volume",
        color="white",
    )

    volume_ax.xaxis.set_major_formatter(
        mdates.DateFormatter(
            "%m-%d %H:%M",
            tz=timezone.utc,
        )
    )

    plt.setp(
        ax.get_xticklabels(),
        visible=False,
    )

    ax.legend(
        loc="upper left",
        fontsize=8,
        facecolor="#263238",
        edgecolor="#52616b",
        labelcolor="white",
    )

    volume_ax.set_xlabel(
        "Time UTC",
        color="white",
    )

    fig.autofmt_xdate()

    fig.tight_layout()

    fig.savefig(
        path,
        dpi=160,
        facecolor=fig.get_facecolor(),
    )

    plt.close(fig)

    return path


# ============================================================
# STATE
# ============================================================

def load_state():

    try:

        data = json.loads(
            STATE_FILE.read_text(
                encoding="utf-8"
            )
        )

        return data if isinstance(data, dict) else {}

    except Exception:

        return {}


def save_state(state):

    STATE_FILE.write_text(
        json.dumps(
            state,
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )


# ============================================================
# TELEGRAM
# ============================================================

def telegram_send(message, photo_path=None):

    if not BOT_TOKEN or not CHAT_ID:

        log.error(
            "Telegram secrets are missing."
        )

        return False

    base = (
        f"https://api.telegram.org/bot{BOT_TOKEN}"
    )

    # First attempt: image + caption.
    if photo_path and Path(photo_path).exists():

        try:

            with open(photo_path, "rb") as photo:

                response = requests.post(
                    base + "/sendPhoto",
                    data={
                        "chat_id": CHAT_ID,
                        "caption": message[:1024],
                    },
                    files={
                        "photo": photo,
                    },
                    timeout=40,
                )

            response.raise_for_status()

            result = response.json()

            if result.get("ok") is True:

                log.info(
                    "Telegram chart sent successfully."
                )

                return True

            raise RuntimeError(
                str(result)
            )

        except Exception as exc:

            log.exception(
                "Telegram photo failed: %s",
                exc,
            )

    # Fallback to text.
    try:

        response = requests.post(
            base + "/sendMessage",
            data={
                "chat_id": CHAT_ID,
                "text": message[:4000],
                "disable_web_page_preview": True,
            },
            timeout=30,
        )

        response.raise_for_status()

        result = response.json()

        if result.get("ok") is True:

            log.info(
                "Telegram text report sent."
            )

            return True

        log.error(
            "Telegram rejected text: %s",
            result,
        )

        return False

    except Exception as exc:

        log.exception(
            "Telegram text failed: %s",
            exc,
        )

        return False


# ============================================================
# REPORT
# ============================================================

def format_report(symbol, result, updated):

    label = MARKETS.get(symbol, symbol)

    markers = result.get("markers", [])

    marker_counts = {}

    for marker in markers:

        name = marker["label"]

        marker_counts[name] = (
            marker_counts.get(name, 0) + 1
        )

    marker_summary = ", ".join(
        f"{name}: {count}"
        for name, count in marker_counts.items()
    )

    if not marker_summary:
        marker_summary = "No markers"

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
        f"Detected markers: {len(markers)}\n"
        f"Markers: {marker_summary[:350]}\n"
        f"Note: {result['note']}\n"
        f"Updated: {updated}\n"
        f"Paper analysis only. No orders executed."
    )


# ============================================================
# MAIN
# ============================================================

def main():

    log.info(
        "Starting Market Cycle Detector v2.2"
    )

    log.info(
        "Markets: %s",
        list(MARKETS.keys()),
    )

    state = load_state()

    now = datetime.now(timezone.utc)

    updated = now.strftime(
        "%Y-%m-%d %H:%M UTC"
    )

    successful_markets = 0
    successful_telegram = 0

    for symbol, label in MARKETS.items():

        log.info(
            "Analyzing %s (%s)",
            label,
            symbol,
        )

        try:

            m5 = fetch_candles(
                symbol,
                TIMEFRAME,
            )

            m15 = fetch_candles(
                symbol,
                CONFIRM_TF,
            )

            result = classify(
                m5,
                m15,
            )

            chart = make_chart(
                symbol,
                m5,
                result,
            )

            report = format_report(
                symbol,
                result,
                updated,
            )

            print("\n" + report)

            successful_markets += 1

            sent = telegram_send(
                report,
                chart,
            )

            if sent:

                successful_telegram += 1

                state[symbol] = {
                    "stage": result["stage"],
                    "sent_at": now.timestamp(),
                    "price": result["price"],
                    "telegram_status": "sent",
                }

            else:

                state[symbol] = {
                    "stage": result["stage"],
                    "sent_at": state.get(
                        symbol, {}
                    ).get("sent_at", 0),
                    "price": result["price"],
                    "telegram_status": "failed",
                }

                log.error(
                    "%s Telegram delivery failed.",
                    label,
                )

        except Exception as exc:

            log.exception(
                "%s analysis failed: %s",
                label,
                exc,
            )

            telegram_send(
                f"MARKET CYCLE ERROR | {label}\n"
                f"{type(exc).__name__}: {exc}"
            )

    save_state(state)

    log.info(
        "Analysis completed: %d/%d",
        successful_markets,
        len(MARKETS),
    )

    log.info(
        "Telegram reports delivered: %d/%d",
        successful_telegram,
        successful_markets,
    )

    if successful_markets == 0:

        raise SystemExit(
            "No markets successfully analyzed."
        )

    log.info(
        "Market Cycle Detector v2.2 completed."
    )


if __name__ == "__main__":

    main()
