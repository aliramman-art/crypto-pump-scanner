
import os
import time
import json
import logging
from pathlib import Path

import requests
import pandas as pd
import numpy as np

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.dates as mdates
from matplotlib.patches import Rectangle


# ============================================================
# NDS POSITIVE / NEGATIVE HOOK CYCLE MONITOR
# BTC: XBTUSDT - Kraken Spot
# GOLD: PF_XAUUSD - Kraken Futures
# TIMEFRAMES: 5M / 15M / 1H
# PAPER / ANALYSIS ONLY - NO ORDERS
# ============================================================

VERSION = "2.1.0"

CANDLE_COUNT = 500
PLOT_CANDLES = 220

PIVOT_LEFT = 3
PIVOT_RIGHT = 3

RETRACE_LEVEL = 0.864
RETRACE_TOLERANCE = 0.025

STATE_FILE = Path("nds_signal_state.json")

TIMEFRAMES = {
    "5M": {
        "minutes": 5,
        "spot_interval": 5,
        "futures_resolution": "5m"
    },
    "15M": {
        "minutes": 15,
        "spot_interval": 15,
        "futures_resolution": "15m"
    },
    "1H": {
        "minutes": 60,
        "spot_interval": 60,
        "futures_resolution": "1h"
    }
}

OUTPUT_DIR = Path("charts")
OUTPUT_DIR.mkdir(exist_ok=True)

MARKETS = {
    "BTC": {
        "symbol": "XBTUSDT",
        "source": "SPOT"
    },
    "XAUUSD": {
        "symbol": "PF_XAUUSD",
        "source": "FUTURES"
    }
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

log = logging.getLogger("NDS")

SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": "NDS-Hook-Cycle-Monitor/2.1"
})


# ============================================================
# SIGNAL STATE
# ============================================================

def load_signal_state():

    if not STATE_FILE.exists():
        return {}

    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)

        return data if isinstance(data, dict) else {}

    except Exception:
        log.exception("Could not read signal state.")
        return {}


def save_signal_state(state):

    temp_file = STATE_FILE.with_suffix(".tmp")

    with open(temp_file, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)

    temp_file.replace(STATE_FILE)


def signal_key(market, timeframe, signal):

    return (
        f"{market}|{timeframe}|"
        f"{signal['hook_type']}|"
        f"{signal['direction']}|"
        f"{signal['pivot']['time']}"
    )


# ============================================================
# DATA
# ============================================================

def clean_data(df, timeframe_minutes):

    cols = [
        "time", "open", "high",
        "low", "close", "volume"
    ]

    df = df[cols].copy()

    df["time"] = pd.to_datetime(
        df["time"], utc=True, errors="coerce"
    )

    for col in [
        "open", "high", "low", "close", "volume"
    ]:
        df[col] = pd.to_numeric(
            df[col], errors="coerce"
        )

    df = df.dropna(
        subset=["time", "open", "high", "low", "close"]
    )

    df = df.sort_values("time")
    df = df.drop_duplicates("time")

    current_bucket = pd.Timestamp.now(
        tz="UTC"
    ).floor(f"{timeframe_minutes}min")

    # فقط کندل‌های بسته‌شده
    df = df[df["time"] < current_bucket]

    return df.tail(CANDLE_COUNT).reset_index(drop=True)


def fetch_btc(timeframe_minutes):

    url = "https://api.kraken.com/0/public/OHLC"

    r = SESSION.get(
        url,
        params={
            "pair": "XBTUSDT",
            "interval": timeframe_minutes
        },
        timeout=30
    )

    r.raise_for_status()
    data = r.json()

    if data.get("error"):
        raise RuntimeError(str(data["error"]))

    result = data["result"]

    pair_key = next(
        k for k in result if k != "last"
    )

    df = pd.DataFrame(
        result[pair_key],
        columns=[
            "time", "open", "high", "low",
            "close", "vwap", "volume", "count"
        ]
    )

    df["time"] = pd.to_datetime(
        df["time"], unit="s", utc=True
    )

    return clean_data(df, timeframe_minutes)


def fetch_gold(timeframe_minutes, resolution):

    now = int(time.time())

    start = (
        now
        - CANDLE_COUNT * timeframe_minutes * 60
        - 600
    )

    url = (
        "https://futures.kraken.com/"
        f"api/charts/v1/trade/PF_XAUUSD/{resolution}"
    )

    r = SESSION.get(
        url,
        params={
            "from": start,
            "to": now
        },
        timeout=30
    )

    r.raise_for_status()

    data = r.json()
    candles = data.get("candles", [])

    if not candles:
        raise RuntimeError(
            "No gold candles returned: " + str(data)
        )

    df = pd.DataFrame(candles)

    if "time" not in df.columns:
        raise RuntimeError(
            "Gold candle response has no time field."
        )

    df["time"] = pd.to_datetime(
        df["time"], unit="ms", utc=True
    )

    for col in [
        "open", "high", "low", "close", "volume"
    ]:
        if col not in df.columns:
            df[col] = 0

    return clean_data(df, timeframe_minutes)


# ============================================================
# PIVOTS / NODES
# ============================================================

def find_pivots(df):

    raw = []

    for i in range(
        PIVOT_LEFT,
        len(df) - PIVOT_RIGHT
    ):

        hw = df["high"].iloc[
            i-PIVOT_LEFT:i+PIVOT_RIGHT+1
        ]

        lw = df["low"].iloc[
            i-PIVOT_LEFT:i+PIVOT_RIGHT+1
        ]

        h = float(df.iloc[i]["high"])
        l = float(df.iloc[i]["low"])

        if (
            h == hw.max()
            and (hw == h).sum() == 1
        ):
            raw.append({
                "i": i,
                "price": h,
                "kind": "H",
                "time": df.iloc[i]["time"]
            })

        if (
            l == lw.min()
            and (lw == l).sum() == 1
        ):
            raw.append({
                "i": i,
                "price": l,
                "kind": "L",
                "time": df.iloc[i]["time"]
            })

    raw.sort(key=lambda p: p["i"])

    pivots = []

    for p in raw:

        if not pivots:
            pivots.append(p)
            continue

        prev = pivots[-1]

        if prev["kind"] == p["kind"]:

            if p["kind"] == "H":
                if p["price"] > prev["price"]:
                    pivots[-1] = p

            else:
                if p["price"] < prev["price"]:
                    pivots[-1] = p

        else:
            pivots.append(p)

    for n, p in enumerate(pivots, start=1):
        p["node"] = n

    return pivots


# ============================================================
# RETRACEMENT
# ============================================================

def retracement_price(start, peak):

    return peak - (
        (peak - start) * RETRACE_LEVEL
    )


def negative_retracement_price(start_high, trough):

    return trough + (
        (start_high - trough) * RETRACE_LEVEL
    )


# ============================================================
# HOOK DETECTION
# ============================================================

def detect_hook_candidates(pivots, hook_type):

    """
    Positive:
        Anchor = starting low.
        Three highs should rise.
        Three lows should descend.

    Negative:
        Anchor = starting high.
        Three lows should descend.
        Three highs should rise.

    The signal is generated as soon as the third
    high or third low is confirmed.

    H3 = SELL
    L3 = BUY

    86.4% is NOT a signal condition.
    """

    hooks = []

    anchor_kind = "L" if hook_type == "POSITIVE" else "H"

    for start_index in range(len(pivots)):

        anchor = pivots[start_index]

        if anchor["kind"] != anchor_kind:
            continue

        following = pivots[start_index + 1:]

        if len(following) < 4:
            continue

        highs = []
        lows = []
        selected = []

        terminal = None

        for p in following:

            selected.append(p)

            if p["kind"] == "H":
                highs.append(p)
            else:
                lows.append(p)

            # اولین پیوت سوم
            if len(highs) >= 3:
                terminal = highs[2]
                break

            if len(lows) >= 3:
                terminal = lows[2]
                break

        if terminal is None:
            continue

        # برای ارزیابی هندسه، حداقل دو پیوت از نوع مقابل
        if len(highs) < 2 or len(lows) < 2:
            continue

        high_prices = [p["price"] for p in highs]
        low_prices = [p["price"] for p in lows]

        if hook_type == "POSITIVE":

            # قله‌ها صعودی و دره‌ها نزولی
            peaks_ok = all(
                high_prices[i] < high_prices[i + 1]
                for i in range(len(high_prices) - 1)
            )

            troughs_ok = all(
                low_prices[i] > low_prices[i + 1]
                for i in range(len(low_prices) - 1)
            )

            anchor_ok = all(
                p["price"] > anchor["price"]
                for p in selected
            )

        else:

            # هوک منفی: تصویر آینه‌ای هوک مثبت
            troughs_ok = all(
                low_prices[i] > low_prices[i + 1]
                for i in range(len(low_prices) - 1)
            )

            peaks_ok = all(
                high_prices[i] < high_prices[i + 1]
                for i in range(len(high_prices) - 1)
            )

            anchor_ok = all(
                p["price"] < anchor["price"]
                for p in selected
            )

        if not (peaks_ok and troughs_ok and anchor_ok):
            continue

        direction = (
            "SELL" if terminal["kind"] == "H"
            else "BUY"
        )

        if hook_type == "POSITIVE":

            target = (
                retracement_price(
                    anchor["price"],
                    highs[2]["price"]
                )
                if len(highs) >= 3
                else None
            )

        else:

            target = (
                negative_retracement_price(
                    anchor["price"],
                    lows[2]["price"]
                )
                if len(lows) >= 3
                else None
            )

        points = [anchor] + selected

        # سیگنال به پیوت سوم وابسته است، نه به 86.4
        hooks.append({
            "type": hook_type,
            "points": points,
            "start": anchor,
            "highs": highs,
            "lows": lows,
            "terminal": terminal,
            "direction": direction,
            "target": target,
            "completed": (
                len(highs) >= 3 and len(lows) >= 3
            )
        })

    # حذف کاندیداهای تکراری با پیوت پایانی یکسان
    unique = {}
    for hook in hooks:
        key = (
            hook["type"],
            hook["terminal"]["i"],
            hook["direction"]
        )
        unique[key] = hook

    return list(unique.values())


def find_positive_hooks(pivots):

    return detect_hook_candidates(
        pivots,
        "POSITIVE"
    )


def find_negative_hooks(pivots):

    return detect_hook_candidates(
        pivots,
        "NEGATIVE"
    )


def find_all_hooks(pivots):

    return (
        find_positive_hooks(pivots)
        + find_negative_hooks(pivots)
    )


def find_hook_signals(hooks):

    signals = []

    for hook in hooks:

        p = hook["terminal"]

        signals.append({
            "hook_type": hook["type"],
            "direction": hook["direction"],
            "pivot": p,
            "price": p["price"],
            "time": p["time"],
            "node": p["node"],
            "target": hook["target"]
        })

    signals.sort(
        key=lambda s: s["pivot"]["i"]
    )

    return signals


# ============================================================
# PARTIAL HOOK PROGRESS
# ============================================================

def find_partial_hook(pivots):

    patterns = [
        ("L", "H"),
        ("L", "H", "L"),
        ("L", "H", "L", "H"),
        ("L", "H", "L", "H", "L"),
        ("L", "H", "L", "H", "L", "H"),
        ("L", "H", "L", "H", "L", "H", "L")
    ]

    best = None

    for start in range(len(pivots)):

        seq = pivots[start:]

        if not seq:
            continue

        kinds = tuple(
            p["kind"] for p in seq
        )

        for pattern in patterns:

            if len(kinds) < len(pattern):
                continue

            if kinds[:len(pattern)] != pattern:
                continue

            pts = seq[:len(pattern)]
            prices = [p["price"] for p in pts]

            valid = True

            if len(pts) >= 4:
                valid = valid and prices[1] < prices[3]

            if len(pts) >= 5:
                valid = valid and prices[2] > prices[4]

            if len(pts) >= 6:
                valid = valid and prices[3] < prices[5]

            if len(pts) >= 7:
                valid = valid and prices[4] > prices[6]

            if valid:
                if best is None or len(pts) > len(best):
                    best = pts

    return best


# ============================================================
# POSITIVE CYCLE STAGES
# ============================================================

def detect_cycle(pivots, hooks, last_price):

    result = {
        "hook1": None,
        "hook2": None,
        "rally1": None,
        "correction": None,
        "rally2": None,
        "flag": None,
        "retracement": None,
        "next_hook": None,
        "stage": "WAITING FOR POSITIVE HOOK 1",
        "notes": []
    }

    positive_hooks = [
        h for h in hooks
        if h["type"] == "POSITIVE"
    ]

    completed_hooks = [
        h for h in positive_hooks
        if h["completed"] and h["target"] is not None
    ]

    if positive_hooks:
        result["hook1"] = positive_hooks[0]

    if len(completed_hooks) >= 2:
        result["hook1"] = completed_hooks[-2]
        result["hook2"] = completed_hooks[-1]

    elif len(completed_hooks) == 1:
        result["hook1"] = completed_hooks[0]

    if not result["hook1"]:

        partial = find_partial_hook(pivots)

        if partial:
            result["stage"] = (
                f"POSITIVE HOOK 1 FORMING "
                f"({len(partial)}/7 NODES)"
            )

        return result

    if not result["hook2"]:
        result["stage"] = (
            "HOOK 1 COMPLETED | WAITING FOR HOOK 2"
        )
        return result

    h2 = result["hook2"]
    hook2_end_i = h2["terminal"]["i"]

    later = [
        p for p in pivots
        if p["i"] > hook2_end_i
    ]

    highs = [p for p in later if p["kind"] == "H"]
    lows = [p for p in later if p["kind"] == "L"]

    if not highs:
        result["stage"] = (
            "TWO HOOKS COMPLETED | WAITING FOR RALLY 1"
        )
        return result

    rally_start = h2["terminal"]
    rally_end = highs[0]

    if rally_end["price"] > rally_start["price"]:

        result["rally1"] = (
            rally_start, rally_end
        )

        result["stage"] = "RALLY 1 CANDIDATE"

    correction_lows = [
        p for p in lows
        if p["i"] > rally_end["i"]
    ]

    if not correction_lows:
        return result

    correction_low = correction_lows[-1]

    result["correction"] = (
        rally_end, correction_low
    )

    result["stage"] = "RALLY 1 | CORRECTION FORMING"

    rally2_highs = [
        p for p in highs
        if p["i"] > correction_low["i"]
    ]

    if not rally2_highs:
        return result

    rally2_end = rally2_highs[-1]

    if rally2_end["price"] > correction_low["price"]:

        result["rally2"] = (
            correction_low, rally2_end
        )

        result["stage"] = "RALLY 2 CANDIDATE"

    flag_lows = [
        p for p in lows
        if p["i"] > rally2_end["i"]
    ]

    if flag_lows:

        flag_low = flag_lows[-1]

        result["flag"] = (
            rally2_end, flag_low
        )

        result["stage"] = "FLAG CANDIDATE | CYCLE F PHASE"

    if result["rally1"]:

        start_rally1 = result["rally1"][0]
        end_rally1 = result["rally1"][1]

        target = retracement_price(
            start_rally1["price"],
            end_rally1["price"]
        )

        result["retracement"] = target

        if last_price <= target * (
            1 + RETRACE_TOLERANCE
        ):
            result["stage"] = "86.4% RETRACEMENT AREA"

    return result


# ============================================================
# CHART HELPERS
# ============================================================

def draw_text(
    ax, x, y, text,
    color="white",
    offset=(0, 12),
    fontsize=8,
    box_color="#111827"
):

    ax.annotate(
        text,
        (x, y),
        xytext=offset,
        textcoords="offset points",
        ha="center",
        va="center",
        color=color,
        fontsize=fontsize,
        fontweight="bold",
        bbox=dict(
            boxstyle="round,pad=0.25",
            facecolor=box_color,
            edgecolor=color,
            alpha=0.94
        ),
        zorder=15
    )


def create_chart(
    name,
    symbol,
    timeframe,
    df,
    pivots,
    hooks,
    signals,
    cycle,
    filename
):

    view = df.tail(
        PLOT_CANDLES
    ).copy().reset_index(drop=True)

    offset = len(df) - len(view)

    fig = plt.figure(
        figsize=(22, 13),
        facecolor="#101722"
    )

    gs = fig.add_gridspec(
        5, 1,
        height_ratios=[8, 1.5, 0.15, 0.15, 0.15],
        hspace=0.05
    )

    ax = fig.add_subplot(gs[0])
    vol_ax = fig.add_subplot(
        gs[1], sharex=ax
    )

    for a in [ax, vol_ax]:

        a.set_facecolor("#101722")

        a.grid(
            True,
            color="#475569",
            alpha=0.30,
            linewidth=0.7
        )

        a.tick_params(
            colors="#cbd5e1",
            labelsize=9
        )

    x = mdates.date2num(
        view["time"]
        .dt.tz_convert(None)
        .dt.to_pydatetime()
    )

    if len(x) < 2:
        raise RuntimeError(
            "Not enough candles to plot."
        )

    candle_width = (
        (x[1] - x[0]) * 0.72
    )

    # Candlesticks
    for i, row in view.iterrows():

        o = float(row["open"])
        h = float(row["high"])
        l = float(row["low"])
        c = float(row["close"])

        color = (
            "#00d6a0"
            if c >= o
            else "#ff5364"
        )

        ax.vlines(
            x[i], l, h,
            color=color,
            linewidth=1.1,
            zorder=2
        )

        body_height = max(
            abs(c-o),
            (h-l) * 0.015,
            1e-8
        )

        rect = Rectangle(
            (x[i] - candle_width/2, min(o, c)),
            candle_width,
            body_height,
            facecolor=color,
            edgecolor=color,
            linewidth=0.7,
            zorder=3
        )

        ax.add_patch(rect)

        vol_ax.bar(
            x[i],
            float(row["volume"]),
            width=candle_width,
            color=color,
            alpha=0.75
        )

    # Special node detection
    special_nodes = set()

    for j in range(len(pivots) - 3):

        seq = pivots[j:j+4]

        kinds = "".join(
            p["kind"] for p in seq
        )

        if kinds != "HLHL":
            continue

        h1 = seq[0]["price"]
        l1 = seq[1]["price"]
        h2 = seq[2]["price"]
        l2 = seq[3]["price"]

        if h2 > h1 and l2 < l1:

            for p in seq:
                special_nodes.add(p["node"])

    visible = [
        p for p in pivots
        if p["i"] >= offset
    ]

    # Draw nodes
    for p in visible:

        xi = x[p["i"] - offset]

        node_fontsize = (
            24 if p["node"] in special_nodes else 8
        )

        if p["kind"] == "H":

            ax.scatter(
                xi,
                p["price"],
                marker="v",
                s=70,
                color="#ffca28",
                edgecolors="#111827",
                zorder=8
            )

            draw_text(
                ax,
                xi,
                p["price"],
                f"N{p['node']} H",
                color="#ffdf80",
                offset=(0, 19),
                fontsize=node_fontsize,
                box_color="#493b13"
            )

        else:

            ax.scatter(
                xi,
                p["price"],
                marker="^",
                s=70,
                color="#42a5f5",
                edgecolors="#111827",
                zorder=8
            )

            draw_text(
                ax,
                xi,
                p["price"],
                f"N{p['node']} L",
                color="#9bd1ff",
                offset=(0, -20),
                fontsize=node_fontsize,
                box_color="#123654"
            )

    # Draw positive and negative hooks
    hook_colors = {
        "POSITIVE": "#00e5a8",
        "NEGATIVE": "#d58cff"
    }

    for hook in hooks[-6:]:

        pts = [
            p for p in hook["points"]
            if p["i"] >= offset
        ]

        if len(pts) < 2:
            continue

        xx = [
            x[p["i"] - offset]
            for p in pts
        ]

        yy = [
            p["price"]
            for p in pts
        ]

        color = hook_colors[hook["type"]]

        ax.plot(
            xx,
            yy,
            color=color,
            linewidth=2.5,
            marker="o",
            markersize=5,
            zorder=9
        )

        ax.text(
            xx[0],
            yy[0],
            f" {hook['type']} START",
            color=color,
            fontsize=8,
            fontweight="bold"
        )

        # 86.4% display only
        if hook["target"] is not None:

            ax.axhline(
                hook["target"],
                color=color,
                linestyle=":",
                linewidth=1.3,
                alpha=0.7
            )

    # BUY / SELL signal labels
    for signal in signals:

        p = signal["pivot"]

        if p["i"] < offset:
            continue

        xi = x[p["i"] - offset]

        if signal["direction"] == "BUY":

            draw_text(
                ax,
                xi,
                p["price"],
                "BUY",
                color="#00ff7f",
                offset=(0, -48),
                fontsize=12,
                box_color="#064b32"
            )

        else:

            draw_text(
                ax,
                xi,
                p["price"],
                "SELL",
                color="#ff5252",
                offset=(0, 48),
                fontsize=12,
                box_color="#641c25"
            )

    # Cycle component drawing
    def draw_leg(leg, label, color, linestyle="-"):

        if not leg:
            return

        a, b = leg

        if a["i"] < offset and b["i"] < offset:
            return

        xa = (
            x[a["i"] - offset]
            if a["i"] >= offset
            else x[0]
        )

        xb = (
            x[b["i"] - offset]
            if b["i"] >= offset
            else x[-1]
        )

        ax.plot(
            [xa, xb],
            [a["price"], b["price"]],
            color=color,
            linewidth=3,
            linestyle=linestyle,
            zorder=7
        )

        draw_text(
            ax,
            (xa + xb) / 2,
            (a["price"] + b["price"]) / 2,
            label,
            color=color,
            offset=(0, 20),
            fontsize=9,
            box_color="#17202d"
        )

    draw_leg(
        cycle["rally1"],
        "RALLY 1",
        "#00e676"
    )

    draw_leg(
        cycle["correction"],
        "CORRECTION",
        "#ffca28",
        "--"
    )

    draw_leg(
        cycle["rally2"],
        "RALLY 2",
        "#40c4ff"
    )

    draw_leg(
        cycle["flag"],
        "FLAG / F",
        "#e879f9",
        "--"
    )

    # Rally 1 retracement
    if cycle["retracement"] is not None:

        target = cycle["retracement"]

        ax.axhline(
            target,
            color="#ff7043",
            linewidth=2,
            linestyle="--",
            alpha=0.95
        )

        ax.text(
            0.99,
            target,
            f"  86.4% RALLY 1 = {target:,.4f}",
            transform=ax.get_yaxis_transform(),
            ha="right",
            va="bottom",
            color="#ffab91",
            fontsize=9,
            fontweight="bold",
            bbox=dict(
                facecolor="#4a2118",
                edgecolor="#ff7043",
                alpha=0.9
            )
        )

    last_price = float(
        df.iloc[-1]["close"]
    )

    ax.axhline(
        last_price,
        color="white",
        linestyle=":",
        linewidth=1,
        alpha=0.55
    )

    ax.set_title(
        f"{name} | {symbol} | NDS HOOK CYCLE | {timeframe}\n"
        f"{cycle['stage']} | LAST PRICE: {last_price:,.4f}",
        color="white",
        fontsize=15,
        fontweight="bold",
        pad=18
    )

    ax.set_ylabel(
        "PRICE",
        color="#cbd5e1",
        fontsize=10
    )

    vol_ax.set_ylabel(
        "VOLUME",
        color="#cbd5e1",
        fontsize=9
    )

    vol_ax.set_xlabel(
        "TIME UTC",
        color="#cbd5e1",
        fontsize=9
    )

    ax.xaxis_date()

    ax.xaxis.set_major_formatter(
        mdates.DateFormatter("%H:%M")
    )

    plt.setp(
        ax.get_xticklabels(),
        visible=False
    )

    for a in [ax, vol_ax]:
        for spine in a.spines.values():
            spine.set_color("#475569")

    recent_signals = [
        s for s in signals
        if s["pivot"]["i"] >= offset
    ]

    signal_lines = []

    for s in recent_signals[-5:]:

        signal_lines.append(
            f"{s['direction']} | {s['hook_type']} | "
            f"N{s['node']} | {s['price']:,.4f}"
        )

    info = [
        "NDS HOOK CYCLE PROGRESS",
        f"Positive Hooks: {sum(h['type'] == 'POSITIVE' for h in hooks)}",
        f"Negative Hooks: {sum(h['type'] == 'NEGATIVE' for h in hooks)}",
        f"BUY/SELL signals: {len(signals)}",
        f"Hook 1: {'YES' if cycle['hook1'] else 'WAITING'}",
        f"Hook 2: {'YES' if cycle['hook2'] else 'WAITING'}",
        f"Rally 1: {'CANDIDATE' if cycle['rally1'] else 'WAITING'}",
        f"Correction: {'CANDIDATE' if cycle['correction'] else 'WAITING'}",
        f"Rally 2: {'CANDIDATE' if cycle['rally2'] else 'WAITING'}",
        f"Flag F: {'CANDIDATE' if cycle['flag'] else 'WAITING'}",
        (
            f"86.4%: {cycle['retracement']:,.4f}"
            if cycle["retracement"] is not None
            else "86.4%: NOT CALCULATED"
        )
    ]

    if signal_lines:
        info += ["", "RECENT SIGNALS:"] + signal_lines

    ax.text(
        0.012,
        0.985,
        "\n".join(info),
        transform=ax.transAxes,
        va="top",
        ha="left",
        color="white",
        fontsize=9,
        linespacing=1.5,
        bbox=dict(
            boxstyle="round,pad=0.55",
            facecolor="#172536",
            edgecolor="#64748b",
            alpha=0.94
        ),
        zorder=20
    )

    fig.subplots_adjust(
        left=0.07,
        right=0.98,
        top=0.91,
        bottom=0.08
    )

    fig.savefig(
        filename,
        dpi=180,
        facecolor=fig.get_facecolor()
    )

    plt.close(fig)


# ============================================================
# TELEGRAM
# ============================================================

def telegram_credentials():

    token = (
        os.getenv("TELEGRAM_BOT_TOKEN")
        or os.getenv("TELEGRAM_TOKEN")
    )

    chat_id = (
        os.getenv("TELEGRAM_CHAT_ID")
        or os.getenv("TELEGRAM_CHAT")
    )

    return token, chat_id


def telegram_photo(filename, caption):

    token, chat_id = telegram_credentials()

    if not token or not chat_id:
        log.warning("Telegram secrets missing.")
        return

    url = (
        f"https://api.telegram.org/"
        f"bot{token}/sendPhoto"
    )

    with open(filename, "rb") as photo:

        r = requests.post(
            url,
            data={
                "chat_id": chat_id,
                "caption": caption[:1024]
            },
            files={"photo": photo},
            timeout=45
        )

    r.raise_for_status()

    result = r.json()

    if not result.get("ok"):
        raise RuntimeError(str(result))


def telegram_message(message):

    token, chat_id = telegram_credentials()

    if not token or not chat_id:
        return

    r = SESSION.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data={
            "chat_id": chat_id,
            "text": message[:4000]
        },
        timeout=30
    )

    r.raise_for_status()


# ============================================================
# REPORT
# ============================================================

def make_report(
    name,
    symbol,
    timeframe,
    df,
    pivots,
    hooks,
    signals,
    cycle,
    new_signals
):

    last = float(df.iloc[-1]["close"])

    last_time = df.iloc[-1]["time"].strftime(
        "%Y-%m-%d %H:%M UTC"
    )

    lines = [
        f"NDS HOOK CYCLE | {name} | {symbol}",
        f"Timeframe: {timeframe}",
        f"Version: {VERSION}",
        f"Price: {last:,.4f}",
        f"Last closed candle: {last_time}",
        "",
        f"STAGE: {cycle['stage']}",
        "",
        "NODE MAP:"
    ]

    for p in pivots[-18:]:

        lines.append(
            f"N{p['node']} | {p['kind']} | "
            f"{p['price']:,.4f} | "
            f"{p['time'].strftime('%H:%M UTC')}"
        )

    lines += [
        "",
        "HOOK STRUCTURES:"
    ]

    if hooks:

        for i, hook in enumerate(hooks[-8:], start=1):

            lines.append(
                f"{i}. {hook['type']} HOOK | "
                f"{hook['direction']} | "
                f"Terminal: N{hook['terminal']['node']} "
                f"{hook['terminal']['kind']}"
            )

            lines.append(
                f"Start: {hook['start']['price']:,.4f}"
            )

            lines.append(
                f"Terminal price: {hook['terminal']['price']:,.4f}"
            )

            lines.append(
                "86.4% target: "
                + (
                    f"{hook['target']:,.4f}"
                    if hook["target"] is not None
                    else "Not available yet"
                )
            )

    else:
        lines.append("No valid hook structure found.")

    lines += [
        "",
        "SIGNAL RULES:",
        "H3 = SELL",
        "L3 = BUY",
        "86.4% is not a signal condition.",
        "",
        "NEW SIGNALS:"
    ]

    if new_signals:

        for s in new_signals:

            lines.append(
                f"{s['direction']} | {s['hook_type']} HOOK | "
                f"N{s['node']} | {s['price']:,.4f} | "
                f"{s['time'].strftime('%Y-%m-%d %H:%M UTC')}"
            )

    else:
        lines.append("No new signals in this run.")

    lines += [
        "",
        "ALL DETECTED SIGNALS:"
    ]

    if signals:

        for s in signals[-10:]:

            lines.append(
                f"{s['direction']} | {s['hook_type']} | "
                f"N{s['node']} | {s['price']:,.4f}"
            )

    else:
        lines.append("No signals detected.")

    lines += [
        "",
        "CYCLE COMPONENTS:",
        f"Hook 1: {'YES' if cycle['hook1'] else 'WAITING'}",
        f"Hook 2: {'YES' if cycle['hook2'] else 'WAITING'}",
        f"Rally 1: {'CANDIDATE' if cycle['rally1'] else 'WAITING'}",
        f"Correction: {'CANDIDATE' if cycle['correction'] else 'WAITING'}",
        f"Rally 2: {'CANDIDATE' if cycle['rally2'] else 'WAITING'}",
        f"Flag F: {'CANDIDATE' if cycle['flag'] else 'WAITING'}",
        "",
        "86.4% correction from Rally 1:",
        (
            f"{cycle['retracement']:,.4f}"
            if cycle["retracement"] is not None
            else "Not calculated"
        ),
        "",
        "IMPORTANT:",
        "Pivot nodes are algorithmically detected.",
        "Hook geometry is a heuristic approximation.",
        "No live orders. Analysis only."
    ]

    return "\n".join(lines)


# ============================================================
# SIGNAL PROCESSING
# ============================================================

def process_new_signals(
    market,
    timeframe,
    signals,
    state
):

    new_signals = []

    for signal in signals:

        key = signal_key(
            market,
            timeframe,
            signal
        )

        if key in state:
            continue

        state[key] = {
            "direction": signal["direction"],
            "hook_type": signal["hook_type"],
            "price": signal["price"],
            "time": str(signal["time"]),
            "node": signal["node"]
        }

        new_signals.append(signal)

    if new_signals:
        save_signal_state(state)

    return new_signals


def send_new_signal_alerts(
    market,
    symbol,
    timeframe,
    new_signals
):

    for s in new_signals:

        emoji = (
            "🟢" if s["direction"] == "BUY"
            else "🔴"
        )

        message = (
            f"{emoji} NDS {s['direction']} SIGNAL\n"
            f"Market: {market} | {symbol}\n"
            f"Timeframe: {timeframe}\n"
            f"Hook: {s['hook_type']}\n"
            f"Node: N{s['node']} ({s['pivot']['kind']})\n"
            f"Price: {s['price']:,.4f}\n"
            f"Time: {s['time']}\n\n"
            f"86.4% is not used as a signal condition.\n"
            f"Analysis only. No orders."
        )

        telegram_message(message)


# ============================================================
# PROCESS MARKET
# ============================================================

def process_market(
    name,
    config,
    timeframe_name,
    timeframe_config,
    state
):

    symbol = config["symbol"]
    timeframe_minutes = timeframe_config["minutes"]

    log.info(
        "Downloading %s | %s",
        symbol,
        timeframe_name
    )

    if config["source"] == "SPOT":

        df = fetch_btc(
            timeframe_config["spot_interval"]
        )

    else:

        df = fetch_gold(
            timeframe_minutes,
            timeframe_config["futures_resolution"]
        )

    if len(df) < 80:
        raise RuntimeError(
            f"Insufficient candles: {len(df)}"
        )

    pivots = find_pivots(df)

    positive_hooks = find_positive_hooks(pivots)
    negative_hooks = find_negative_hooks(pivots)

    hooks = positive_hooks + negative_hooks

    hooks.sort(
        key=lambda h: h["terminal"]["i"]
    )

    signals = find_hook_signals(hooks)

    new_signals = process_new_signals(
        name,
        timeframe_name,
        signals,
        state
    )

    # چرخه مثبت قبلی همچنان مستقل باقی می‌ماند.
    cycle = detect_cycle(
        pivots,
        positive_hooks,
        float(df.iloc[-1]["close"])
    )

    filename = OUTPUT_DIR / (
        f"{name.lower()}_{timeframe_name.lower()}_nds_hook_cycle.png"
    )

    create_chart(
        name,
        symbol,
        timeframe_name,
        df,
        pivots,
        hooks,
        signals,
        cycle,
        filename
    )

    report = make_report(
        name,
        symbol,
        timeframe_name,
        df,
        pivots,
        hooks,
        signals,
        cycle,
        new_signals
    )

    print("\n" + "=" * 70)
    print(report)

    telegram_photo(
        str(filename),
        report
    )

    send_new_signal_alerts(
        name,
        symbol,
        timeframe_name,
        new_signals
    )

    log.info(
        "%s | %s completed | %s | Signals: %s | New: %s",
        name,
        timeframe_name,
        cycle["stage"],
        len(signals),
        len(new_signals)
    )


# ============================================================
# MAIN
# ============================================================

def main():

    errors = []

    state = load_signal_state()

    for name, config in MARKETS.items():

        for timeframe_name, timeframe_config in TIMEFRAMES.items():

            try:

                process_market(
                    name,
                    config,
                    timeframe_name,
                    timeframe_config,
                    state
                )

            except Exception as exc:

                log.exception(
                    "Processing error: %s | %s",
                    name,
                    timeframe_name
                )

                errors.append(
                    f"{name} {timeframe_name}: {str(exc)}"
                )

    if errors:

        message = (
            "NDS MONITOR ERRORS\n\n"
            + "\n".join(errors)
        )

        telegram_message(message)

        raise RuntimeError(message)


if __name__ == "__main__":
    main()
