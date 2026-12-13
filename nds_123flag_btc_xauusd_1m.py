
import os
import time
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
# NDS POSITIVE CYCLE MONITOR
# BTC: XBTUSDT - Kraken Spot
# GOLD: PF_XAUUSD - Kraken Futures
# TIMEFRAMES: 5 MINUTES / 15 MINUTES / 1 HOUR
# RUN: EVERY 5 MINUTES
# PAPER / ANALYSIS ONLY - NO ORDERS
# ============================================================

VERSION = "2.0.0"

CANDLE_COUNT = 500
PLOT_CANDLES = 220

PIVOT_LEFT = 3
PIVOT_RIGHT = 3

RETRACE_LEVEL = 0.864
RETRACE_TOLERANCE = 0.025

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
    "User-Agent": "NDS-Positive-Cycle-Monitor/2.0"
})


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

    # فقط کندل‌های بسته‌شده
    current_bucket = pd.Timestamp.now(
        tz="UTC"
    ).floor(f"{timeframe_minutes}min")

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
    start = now - CANDLE_COUNT * timeframe_minutes * 60 - 600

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

    # API زمان را بر حسب میلی‌ثانیه برمی‌گرداند.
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

    # حذف پیوت‌های متوالی هم‌نوع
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

    # شماره‌گذاری نودهای شناسایی‌شده
    for n, p in enumerate(pivots, start=1):
        p["node"] = n

    return pivots


# ============================================================
# POSITIVE HOOK TYPE A
# ============================================================

def retracement_price(start, peak):

    return peak - (
        (peak - start) * RETRACE_LEVEL
    )


def find_positive_hooks(pivots):

    hooks = []

    for start in range(len(pivots)):

        seq = pivots[start:start+7]

        if len(seq) < 7:
            continue

        kinds = "".join(
            p["kind"] for p in seq
        )

        if kinds != "LHLHLHL":
            continue

        prices = [p["price"] for p in seq]

        start_low = prices[0]

        h1 = prices[1]
        l1 = prices[2]
        h2 = prices[3]
        l2 = prices[4]
        h3 = prices[5]
        l3 = prices[6]

        # سه قله صعودی
        peaks_ok = h1 < h2 < h3

        # سه دره نزولی
        troughs_ok = l1 > l2 > l3

        if not (peaks_ok and troughs_ok):
            continue

        target = retracement_price(
            start_low, h3
        )

        tolerance = abs(
            h3 - start_low
        ) * RETRACE_TOLERANCE

        completed = (
            abs(l3 - target) <= tolerance
        )

        hooks.append({
            "points": seq,
            "start": seq[0],
            "peak3": seq[5],
            "end": seq[6],
            "target": target,
            "completed": completed
        })

    return hooks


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

            candidate = kinds[:len(pattern)]

            if candidate != pattern:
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

    completed_hooks = [
        h for h in hooks if h["completed"]
    ]

    if hooks:
        result["hook1"] = hooks[0]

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
            result["notes"].append(
                "Positive Hook Type A is incomplete."
            )
        return result

    if not result["hook2"]:
        result["stage"] = (
            "HOOK 1 COMPLETED | WAITING FOR HOOK 2"
        )
        return result

    h2 = result["hook2"]
    hook2_end_i = h2["end"]["i"]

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

    # Rally 1 candidate: upward movement after Hook 2.
    rally_start = h2["end"]
    rally_end = highs[0]

    if rally_end["price"] > rally_start["price"]:

        result["rally1"] = (
            rally_start, rally_end
        )

        result["stage"] = (
            "RALLY 1 CANDIDATE"
        )

    # Correction candidate after Rally 1.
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

    result["stage"] = (
        "RALLY 1 | CORRECTION FORMING"
    )

    # Rally 2 candidate after correction.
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

        result["stage"] = (
            "RALLY 2 CANDIDATE"
        )

    # Flag candidate after Rally 2.
    flag_lows = [
        p for p in lows
        if p["i"] > rally2_end["i"]
    ]

    if flag_lows:

        flag_low = flag_lows[-1]

        result["flag"] = (
            rally2_end, flag_low
        )

        result["stage"] = (
            "FLAG CANDIDATE | CYCLE F PHASE"
        )

    # 86.4% correction measured from start of Rally 1.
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
            result["stage"] = (
                "86.4% RETRACEMENT AREA"
            )

    return result


# ============================================================
# CHART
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
        zorder=10
    )


def create_chart(
    name,
    symbol,
    timeframe,
    df,
    pivots,
    hooks,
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
        raise RuntimeError("Not enough candles to plot.")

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

        volume = float(row["volume"])

        vol_ax.bar(
            x[i],
            volume,
            width=candle_width,
            color=color,
            alpha=0.75
        )

    # Visible pivots and node labels
    visible = [
        p for p in pivots
        if p["i"] >= offset
    ]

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

    for p in visible:

        xi = x[p["i"] - offset]

        is_special = (
            p["node"] in special_nodes
        )

        node_fontsize = 24 if is_special else 8

        marker_size = 70

        if p["kind"] == "H":

            ax.scatter(
                xi,
                p["price"],
                marker="v",
                s=marker_size,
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
                s=marker_size,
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

    # Hook drawing
    hook_colors = [
        "#00e5a8",
        "#d58cff",
        "#ffb74d"
    ]

    for hook_index, hook in enumerate(hooks[-3:]):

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
            p["price"] for p in pts
        ]

        color = hook_colors[
            hook_index % len(hook_colors)
        ]

        ax.plot(
            xx,
            yy,
            color=color,
            linewidth=2.5,
            marker="o",
            markersize=5,
            zorder=9,
            label=f"Positive Hook {hook_index+1}"
        )

        labels = [
            "T",
            "P1",
            "T1",
            "P2",
            "T2",
            "P3",
            "T3"
        ]

        for p, label in zip(pts, labels):

            xi = x[p["i"] - offset]

            draw_text(
                ax,
                xi,
                p["price"],
                label,
                color=color,
                offset=(0, 30 if p["kind"] == "H" else -32),
                fontsize=8,
                box_color="#25213b"
            )

        # 86.4% level for this hook
        target = hook["target"]

        ax.axhline(
            target,
            color=color,
            linestyle=":",
            linewidth=1.5,
            alpha=0.9
        )

    # Cycle component drawing
    def draw_leg(leg, label, color, linestyle="-"):

        if not leg:
            return

        a, b = leg

        if a["i"] < offset and b["i"] < offset:
            return

        if a["i"] >= offset:
            xa = x[a["i"] - offset]
        else:
            xa = x[0]

        if b["i"] >= offset:
            xb = x[b["i"] - offset]
        else:
            xb = x[-1]

        ax.plot(
            [xa, xb],
            [a["price"], b["price"]],
            color=color,
            linewidth=3,
            linestyle=linestyle,
            zorder=7
        )

        xm = (xa + xb) / 2
        ym = (a["price"] + b["price"]) / 2

        draw_text(
            ax,
            xm,
            ym,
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

    # 86.4% correction from Rally 1 start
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

    # Current price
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

    # Header
    ax.set_title(
        f"{name} | {symbol} | NDS POSITIVE CYCLE | {timeframe}\n"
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

    # Information panel
    info = [
        "NDS POSITIVE CYCLE PROGRESS",
        f"Hook 1: {'COMPLETED' if cycle['hook1'] and cycle['hook1']['completed'] else 'NOT CONFIRMED'}",
        f"Hook 2: {'COMPLETED' if cycle['hook2'] and cycle['hook2']['completed'] else 'WAITING'}",
        f"Rally 1: {'CANDIDATE' if cycle['rally1'] else 'WAITING'}",
        f"Correction: {'CANDIDATE' if cycle['correction'] else 'WAITING'}",
        f"Rally 2: {'CANDIDATE' if cycle['rally2'] else 'WAITING'}",
        f"Flag F: {'CANDIDATE' if cycle['flag'] else 'WAITING'}",
        f"86.4%: {cycle['retracement']:,.4f}" if cycle["retracement"] else "86.4%: NOT CALCULATED"
    ]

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
    cycle
):

    last = float(df.iloc[-1]["close"])

    last_time = df.iloc[-1]["time"].strftime(
        "%Y-%m-%d %H:%M UTC"
    )

    lines = [
        f"NDS POSITIVE CYCLE | {name} | {symbol}",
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
        "POSITIVE HOOK TYPE A:"
    ]

    if hooks:

        for i, hook in enumerate(hooks[-3:], start=1):

            lines.append(
                f"Hook candidate {i}: "
                f"{'COMPLETED' if hook['completed'] else '86.4% NOT CONFIRMED'}"
            )

            lines.append(
                f"Start: {hook['start']['price']:,.4f}"
            )

            lines.append(
                f"Peak 3: {hook['peak3']['price']:,.4f}"
            )

            lines.append(
                f"Trough 3: {hook['end']['price']:,.4f}"
            )

            lines.append(
                f"86.4% target: {hook['target']:,.4f}"
            )

    else:
        partial = find_partial_hook(pivots)

        if partial:
            lines.append(
                f"Hook forming: {len(partial)}/7 nodes"
            )
        else:
            lines.append("No positive Hook A sequence found.")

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
        "Node numbers are detected pivot numbering.",
        "Rally / Correction / Flag are heuristic candidates.",
        "No live orders. Analysis only."
    ]

    return "\n".join(lines)


# ============================================================
# PROCESS
# ============================================================

def process_market(name, config, timeframe_name, timeframe_config):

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

    hooks = find_positive_hooks(pivots)

    cycle = detect_cycle(
        pivots,
        hooks,
        float(df.iloc[-1]["close"])
    )

    filename = OUTPUT_DIR / (
        f"{name.lower()}_{timeframe_name.lower()}_nds_positive_cycle.png"
    )

    create_chart(
        name,
        symbol,
        timeframe_name,
        df,
        pivots,
        hooks,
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
        cycle
    )

    print("\n" + "=" * 70)
    print(report)

    telegram_photo(
        str(filename),
        report
    )

    log.info(
        "%s | %s completed | %s",
        name,
        timeframe_name,
        cycle["stage"]
    )


# ============================================================
# MAIN
# ============================================================

def main():

    errors = []

    for name, config in MARKETS.items():

        for timeframe_name, timeframe_config in TIMEFRAMES.items():

            try:

                process_market(
                    name,
                    config,
                    timeframe_name,
                    timeframe_config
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
