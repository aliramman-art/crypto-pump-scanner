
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
from matplotlib.patches import Rectangle

# ============================================================
# NDS POSITIVE CYCLE MONITOR V4
# BTC: XBTUSDT / GOLD: PF_XAUUSD
# TIMEFRAME: 1 MINUTE
# SCAN: EVERY 5 MINUTES
# ANALYSIS ONLY - NO ORDERS
# ============================================================

VERSION = "4.0.0"

CANDLE_COUNT = 300
PLOT_CANDLES = 220

PIVOT_LEFT = 2
PIVOT_RIGHT = 2

# Tolerances
HOOK_864_TOLERANCE = 0.045
MIN_SWING_PERCENT = 0.015
LOW_VOLUME_RATIO = 0.70

OUTPUT_DIR = Path("charts")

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

SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": "NDS-Positive-Cycle-Monitor/4.0"
})

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
log = logging.getLogger("NDS")


# ============================================================
# DATA
# ============================================================

def clean_data(df):
    required = [
        "time", "open", "high",
        "low", "close", "volume"
    ]

    df = df[required].copy()

    df["time"] = pd.to_datetime(
        df["time"],
        utc=True,
        errors="coerce"
    )

    for col in [
        "open", "high", "low",
        "close", "volume"
    ]:
        df[col] = pd.to_numeric(
            df[col],
            errors="coerce"
        )

    df = df.dropna(
        subset=[
            "time", "open", "high",
            "low", "close"
        ]
    )

    df["volume"] = df["volume"].fillna(0)

    df = df[
        (df["high"] >= df["low"]) &
        (df["high"] >= df[["open", "close"]].max(axis=1)) &
        (df["low"] <= df[["open", "close"]].min(axis=1))
    ]

    df = (
        df.sort_values("time")
        .drop_duplicates("time")
        .reset_index(drop=True)
    )

    # Ignore unfinished candle.
    current_minute = pd.Timestamp.now(
        tz="UTC"
    ).floor("min")

    df = df[
        df["time"] < current_minute
    ].reset_index(drop=True)

    if len(df) < 50:
        raise RuntimeError(
            f"Insufficient closed candles: {len(df)}"
        )

    return df.tail(CANDLE_COUNT).reset_index(drop=True)


def fetch_btc():
    url = "https://api.kraken.com/0/public/OHLC"

    response = SESSION.get(
        url,
        params={
            "pair": "XBTUSDT",
            "interval": 1
        },
        timeout=30
    )

    response.raise_for_status()
    payload = response.json()

    if payload.get("error"):
        raise RuntimeError(str(payload["error"]))

    result = payload["result"]

    pair_key = next(
        key for key in result
        if key != "last"
    )

    df = pd.DataFrame(
        result[pair_key],
        columns=[
            "time", "open", "high",
            "low", "close", "vwap",
            "volume", "count"
        ]
    )

    df["time"] = pd.to_datetime(
        df["time"],
        unit="s",
        utc=True
    )

    return clean_data(df)


def fetch_gold():
    now = int(time.time())
    start = now - (CANDLE_COUNT + 30) * 60

    url = (
        "https://futures.kraken.com/"
        "api/charts/v1/trade/PF_XAUUSD/1m"
    )

    response = SESSION.get(
        url,
        params={
            "from": start,
            "to": now
        },
        timeout=30
    )

    response.raise_for_status()
    payload = response.json()

    candles = payload.get("candles", [])

    if not candles:
        raise RuntimeError(
            "No PF_XAUUSD candles returned: " + str(payload)
        )

    rows = []

    for candle in candles:
        try:
            timestamp = int(float(candle["time"]))

            if timestamp < 10_000_000_000:
                timestamp *= 1000

            rows.append({
                "time": pd.to_datetime(
                    timestamp,
                    unit="ms",
                    utc=True
                ),
                "open": float(candle["open"]),
                "high": float(candle["high"]),
                "low": float(candle["low"]),
                "close": float(candle["close"]),
                "volume": float(
                    candle.get("volume", 0) or 0
                )
            })

        except (KeyError, ValueError, TypeError):
            continue

    if not rows:
        raise RuntimeError(
            "Could not parse PF_XAUUSD candles."
        )

    return clean_data(pd.DataFrame(rows))


# ============================================================
# PIVOTS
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

        high = float(df.iloc[i]["high"])
        low = float(df.iloc[i]["low"])

        is_high = (
            high == hw.max()
            and (hw == high).sum() == 1
        )

        is_low = (
            low == lw.min()
            and (lw == low).sum() == 1
        )

        if is_high and not is_low:
            raw.append({
                "i": i,
                "price": high,
                "kind": "H",
                "time": df.iloc[i]["time"]
            })

        elif is_low and not is_high:
            raw.append({
                "i": i,
                "price": low,
                "kind": "L",
                "time": df.iloc[i]["time"]
            })

    raw.sort(key=lambda p: p["i"])

    # Keep alternating pivots.
    pivots = []

    for p in raw:

        if not pivots:
            pivots.append(p)
            continue

        previous = pivots[-1]

        if p["kind"] == previous["kind"]:

            replace = (
                p["price"] > previous["price"]
                if p["kind"] == "H"
                else p["price"] < previous["price"]
            )

            if replace:
                pivots[-1] = p

            continue

        distance = (
            abs(p["price"] - previous["price"])
            / max(abs(previous["price"]), 1e-12)
        ) * 100

        if distance >= MIN_SWING_PERCENT:
            pivots.append(p)

    return pivots


# ============================================================
# POSITIVE HOOK TYPE A
# Based on NDS page 22:
# T -> H1 -> L1 -> H2 -> L2 -> H3 -> L3
# H1 < H2 < H3
# L1 > L2 > L3
# L3 approximately at 86.4% retracement of T -> H3
# ============================================================

def detect_positive_hooks(pivots):
    hooks = []

    for i in range(len(pivots) - 6):

        seq = pivots[i:i+7]

        kinds = "".join(
            p["kind"] for p in seq
        )

        if kinds != "LHLHLHL":
            continue

        t, h1, l1, h2, l2, h3, l3 = seq

        highs_ok = (
            h1["price"] < h2["price"] < h3["price"]
        )

        lows_ok = (
            l1["price"] > l2["price"] > l3["price"]
        )

        if not highs_ok or not lows_ok:
            continue

        total_leg = h3["price"] - t["price"]

        if total_leg <= 0:
            continue

        expected_l3 = (
            h3["price"] - 0.864 * total_leg
        )

        error = (
            abs(l3["price"] - expected_l3)
            / total_leg
        )

        if error > HOOK_864_TOLERANCE:
            continue

        hooks.append({
            "start": t,
            "h1": h1,
            "l1": l1,
            "h2": h2,
            "l2": l2,
            "h3": h3,
            "end": l3,
            "points": seq
        })

    return hooks


# ============================================================
# HELPERS
# ============================================================

def next_pivot(pivots, after_index, kind):
    for p in pivots:
        if p["i"] > after_index and p["kind"] == kind:
            return p
    return None


def add_stage(stages, name, point, status="FORMING"):
    if point is None:
        return

    stages.append({
        "name": name,
        "point": point,
        "status": status
    })


def find_two_high_two_low(pivots, after_index):
    """
    Search for:
    Low 1 -> High 1 -> Low 2 -> High 2
    This is a practical candidate representation of the
    corrective structure described in the NDS cycle text.
    """

    available = [
        p for p in pivots
        if p["i"] > after_index
    ]

    for i in range(len(available) - 3):

        seq = available[i:i+4]

        kinds = "".join(
            p["kind"] for p in seq
        )

        if kinds == "LHLH":

            if seq[2]["price"] > seq[0]["price"]:
                return seq

    return None


# ============================================================
# LOW VOLUME SPIKE
# ============================================================

def is_low_volume_spike(df, pivot):
    index = pivot["i"]

    if index < 20:
        return False

    row = df.iloc[index]

    avg_volume = float(
        df["volume"].iloc[index-20:index].mean()
    )

    volume = float(row["volume"])

    body = abs(
        float(row["close"]) -
        float(row["open"])
    )

    candle_range = (
        float(row["high"]) -
        float(row["low"])
    )

    bullish = (
        float(row["close"]) > float(row["open"])
    )

    sharp_move = (
        candle_range > body * 1.5
        or body > 0
    )

    return (
        bullish
        and sharp_move
        and avg_volume > 0
        and volume <= avg_volume * LOW_VOLUME_RATIO
    )


# ============================================================
# CYCLE ENGINE
# ============================================================

def detect_cycle(df, pivots):

    cycle = {
        "status": "WAITING FOR HOOK 1",
        "stages": [],
        "hooks": [],
        "rally1_start": None,
        "rally1_end": None,
        "rally2_end": None,
        "flag": None,
        "f": None,
        "target_864": None,
        "t": None,
        "correction": None
    }

    stages = cycle["stages"]

    hooks = detect_positive_hooks(pivots)

    if not hooks:
        cycle["status"] = (
            "WAITING FOR POSITIVE HOOK TYPE A"
        )
        return cycle

    hook1 = hooks[-1]

    cycle["hooks"].append(hook1)

    add_stage(
        stages,
        "R",
        hook1["start"],
        "HOOK 1 START"
    )

    for label, key in [
        ("H1", "h1"),
        ("L1", "l1"),
        ("H2", "h2"),
        ("L2", "l2"),
        ("H3", "h3"),
        ("HOOK 1", "end")
    ]:
        add_stage(
            stages,
            label,
            hook1[key],
            "HOOK 1"
        )

    # Search for Hook 2 after Hook 1.
    hook2 = None

    for candidate in hooks:

        if candidate["start"]["i"] <= hook1["end"]["i"]:
            continue

        if candidate["end"]["i"] <= hook1["end"]["i"]:
            continue

        hook2 = candidate

    if hook2 is None:
        cycle["status"] = (
            "HOOK 1 DETECTED / WAITING FOR HOOK 2"
        )
        return cycle

    cycle["hooks"].append(hook2)

    for label, key in [
        ("H1", "h1"),
        ("L1", "l1"),
        ("H2", "h2"),
        ("L2", "l2"),
        ("H3", "h3"),
        ("HOOK 2", "end")
    ]:
        add_stage(
            stages,
            label,
            hook2[key],
            "HOOK 2"
        )

    # Rally 1
    rally1_start = hook2["end"]

    rally1 = next_pivot(
        pivots,
        rally1_start["i"],
        "H"
    )

    if rally1 is None:
        cycle["status"] = (
            "TWO HOOKS DETECTED / WAITING FOR RALLY 1"
        )
        return cycle

    if rally1["price"] <= hook2["h3"]["price"]:
        cycle["status"] = (
            "TWO HOOKS DETECTED / RALLY 1 NOT CONFIRMED"
        )
        return cycle

    cycle["rally1_start"] = rally1_start
    cycle["rally1_end"] = rally1

    add_stage(
        stages,
        "RALLY 1",
        rally1,
        "CONFIRMED CANDIDATE"
    )

    # Corrective structure: two lows and two highs.
    correction = find_two_high_two_low(
        pivots,
        rally1["i"]
    )

    if correction is None:
        cycle["status"] = (
            "RALLY 1 DETECTED / WAITING FOR CORRECTION"
        )
        return cycle

    cycle["correction"] = correction

    for label, point in zip(
        [
            "CORRECTION LOW 1",
            "CORRECTION HIGH 1",
            "CORRECTION LOW 2",
            "CORRECTION HIGH 2"
        ],
        correction
    ):
        add_stage(
            stages,
            label,
            point,
            "CORRECTIVE WAVE"
        )

    # Rally 2 begins after second corrective low.
    rally2 = next_pivot(
        pivots,
        correction[-1]["i"],
        "H"
    )

    if rally2 is None:
        cycle["status"] = (
            "CORRECTION DETECTED / WAITING FOR RALLY 2"
        )
        return cycle

    if rally2["price"] <= rally1["price"]:
        cycle["status"] = (
            "RALLY 2 CANDIDATE / RALLY 1 HIGH NOT BROKEN"
        )
        return cycle

    cycle["rally2_end"] = rally2

    add_stage(
        stages,
        "RALLY 2",
        rally2,
        "CONFIRMED CANDIDATE"
    )

    # Sellers Move In: downward pivot after Rally 2.
    sellers = next_pivot(
        pivots,
        rally2["i"],
        "L"
    )

    if sellers is None:
        cycle["status"] = (
            "RALLY 2 DETECTED / WAITING FOR SELLERS MOVE IN"
        )
        return cycle

    add_stage(
        stages,
        "SELLERS MOVE IN",
        sellers,
        "SELLING LEG CANDIDATE"
    )

    # Low Volume Spike: sharp upward recovery with low volume.
    spike_candidates = [
        p for p in pivots
        if (
            p["i"] > sellers["i"]
            and p["kind"] == "H"
        )
    ]

    spike = None

    for p in spike_candidates:
        if is_low_volume_spike(df, p):
            spike = p

    if spike is None:
        cycle["status"] = (
            "SELLERS MOVE IN DETECTED / "
            "WAITING FOR LOW VOLUME SPIKE"
        )
        return cycle

    add_stage(
        stages,
        "LOW VOLUME SPIKE",
        spike,
        "LOW VOLUME CANDIDATE"
    )

    # F: structural high reached during the upward cycle.
    highs = [
        p for p in pivots
        if (
            rally1["i"] <= p["i"] <= spike["i"]
            and p["kind"] == "H"
        )
    ]

    if not highs:
        cycle["status"] = "WAITING FOR F"
        return cycle

    f_point = max(
        highs,
        key=lambda p: p["price"]
    )

    cycle["f"] = f_point

    add_stage(
        stages,
        "F",
        f_point,
        "CYCLE TOP CANDIDATE"
    )

    # 86.4% retracement from R to F.
    r_price = float(
        hook1["start"]["price"]
    )

    f_price = float(
        f_point["price"]
    )

    upward_leg = f_price - r_price

    if upward_leg <= 0:
        cycle["status"] = "INVALID R TO F LEG"
        return cycle

    target = (
        f_price -
        0.864 * upward_leg
    )

    cycle["target_864"] = target

    # T is reached when price falls to the 86.4% level.
    after_f = df.iloc[f_point["i"]+1:]

    reached = after_f[
        after_f["low"] <= target
    ]

    if not reached.empty:

        t_index = int(reached.index[0])
        t_row = df.iloc[t_index]

        t_point = {
            "i": t_index,
            "price": float(t_row["low"]),
            "kind": "L",
            "time": t_row["time"]
        }

        cycle["t"] = t_point

        add_stage(
            stages,
            "T",
            t_point,
            "86.4% REACHED"
        )

        cycle["status"] = (
            "POSITIVE CYCLE CLOSED AT 86.4%"
        )

    else:
        cycle["status"] = (
            "F DETECTED / WAITING FOR 86.4% RETRACEMENT"
        )

    return cycle


# ============================================================
# CHART STYLE
# ============================================================

COLORS = {
    "R": "#ffffff",
    "H1": "#c084fc",
    "H2": "#c084fc",
    "H3": "#c084fc",
    "L1": "#60a5fa",
    "L2": "#60a5fa",
    "HOOK 1": "#a78bfa",
    "HOOK 2": "#38bdf8",
    "RALLY 1": "#22c55e",
    "RALLY 2": "#4ade80",
    "CORRECTION LOW 1": "#facc15",
    "CORRECTION HIGH 1": "#facc15",
    "CORRECTION LOW 2": "#facc15",
    "CORRECTION HIGH 2": "#facc15",
    "SELLERS MOVE IN": "#fb7185",
    "LOW VOLUME SPIKE": "#f59e0b",
    "F": "#e879f9",
    "T": "#ffffff"
}


def create_chart(
    name,
    symbol,
    df,
    pivots,
    cycle,
    filename
):

    view = df.tail(
        PLOT_CANDLES
    ).copy().reset_index(drop=True)

    offset = len(df) - len(view)

    fig, (ax, volume_ax) = plt.subplots(
        2,
        1,
        figsize=(22, 13),
        sharex=True,
        gridspec_kw={
            "height_ratios": [5, 1],
            "hspace": 0.04
        }
    )

    background = "#111820"

    fig.patch.set_facecolor(background)

    for axis in [ax, volume_ax]:

        axis.set_facecolor(background)

        axis.grid(
            True,
            color="#64748b",
            alpha=0.28,
            linewidth=0.7
        )

        axis.tick_params(
            colors="#e2e8f0",
            labelsize=9
        )

        for spine in axis.spines.values():
            spine.set_color("#475569")

    x = np.arange(len(view))
    candle_width = 0.72

    # Candles
    for i, row in view.iterrows():

        o = float(row["open"])
        h = float(row["high"])
        l = float(row["low"])
        c = float(row["close"])

        color = (
            "#18c99a"
            if c >= o
            else "#f05260"
        )

        ax.vlines(
            x[i],
            l,
            h,
            color=color,
            linewidth=1.3,
            zorder=3
        )

        body_height = max(
            abs(c-o),
            (h-l)*0.012,
            1e-9
        )

        ax.add_patch(
            Rectangle(
                (
                    x[i]-candle_width/2,
                    min(o, c)
                ),
                candle_width,
                body_height,
                facecolor=color,
                edgecolor=color,
                linewidth=0.6,
                zorder=4
            )
        )

        volume_ax.bar(
            x[i],
            float(row["volume"]),
            width=candle_width,
            color=color,
            alpha=0.85
        )

    # Last price
    last_price = float(
        view.iloc[-1]["close"]
    )

    ax.axhline(
        last_price,
        color="#94a3b8",
        linestyle=":",
        linewidth=1.1,
        alpha=0.8
    )

    # Generic pivots, lightly marked.
    for p in pivots:

        if p["i"] < offset:
            continue

        xi = p["i"] - offset

        if p["kind"] == "H":
            marker = "v"
            color = "#fbbf24"
        else:
            marker = "^"
            color = "#60a5fa"

        ax.scatter(
            xi,
            p["price"],
            marker=marker,
            s=24,
            color=color,
            alpha=0.5,
            zorder=5
        )

    # Cycle structure lines and labels.
    visible_stages = []

    for stage in cycle["stages"]:

        p = stage["point"]

        if p["i"] < offset:
            continue

        visible_stages.append({
            "x": p["i"] - offset,
            "price": p["price"],
            "name": stage["name"],
            "status": stage["status"]
        })

    # Draw structural path in chronological order.
    if len(visible_stages) >= 2:

        ax.plot(
            [s["x"] for s in visible_stages],
            [s["price"] for s in visible_stages],
            color="#e2e8f0",
            linewidth=1.7,
            linestyle="-",
            alpha=0.85,
            zorder=7
        )

    # Labels with alternating offsets.
    for i, stage in enumerate(visible_stages):

        name_label = stage["name"]

        color = COLORS.get(
            name_label,
            "#ffffff"
        )

        xi = stage["x"]
        price = stage["price"]

        ax.scatter(
            xi,
            price,
            s=78,
            color=color,
            edgecolor="white",
            linewidth=0.8,
            zorder=10
        )

        vertical_offset = (
            25 if i % 2 == 0
            else -32
        )

        ax.annotate(
            name_label,
            (xi, price),
            xytext=(0, vertical_offset),
            textcoords="offset points",
            ha="center",
            fontsize=8,
            fontweight="bold",
            color=color,
            bbox={
                "boxstyle": "round,pad=0.35",
                "facecolor": "#18212d",
                "edgecolor": color,
                "alpha": 0.96
            },
            arrowprops={
                "arrowstyle": "-",
                "color": color,
                "lw": 0.8
            },
            zorder=11
        )

    # 86.4% line
    if cycle["target_864"] is not None:

        target = float(
            cycle["target_864"]
        )

        ax.axhline(
            target,
            color="#facc15",
            linestyle="--",
            linewidth=2.0,
            zorder=6
        )

        ax.text(
            0.995,
            target,
            f"  86.4%  {target:,.4f}",
            transform=ax.get_yaxis_transform(),
            ha="right",
            va="bottom",
            color="#facc15",
            fontsize=10,
            fontweight="bold",
            bbox={
                "facecolor": "#18212d",
                "edgecolor": "#facc15",
                "alpha": 0.95
            }
        )

    # Chart axis and labels.
    ax.set_ylabel(
        "PRICE",
        color="#e2e8f0",
        fontsize=10
    )

    volume_ax.set_ylabel(
        "VOLUME",
        color="#e2e8f0",
        fontsize=9
    )

    volume_ax.set_xlabel(
        "TIME UTC",
        color="#e2e8f0",
        fontsize=9
    )

    tick_positions = np.linspace(
        0,
        len(view)-1,
        min(12, len(view)),
        dtype=int
    )

    tick_labels = [
        view.iloc[i]["time"].strftime("%H:%M")
        for i in tick_positions
    ]

    volume_ax.set_xticks(tick_positions)
    volume_ax.set_xticklabels(
        tick_labels,
        color="#e2e8f0",
        rotation=0
    )

    # Price scale with padding.
    price_min = float(view["low"].min())
    price_max = float(view["high"].max())

    padding = max(
        (price_max-price_min)*0.14,
        abs(price_max)*0.0002
    )

    ax.set_ylim(
        price_min-padding,
        price_max+padding
    )

    ax.set_xlim(
        -1,
        len(view)
    )

    ax.set_title(
        f"{name} | {symbol} | NDS POSITIVE CYCLE | 1m\n"
        f"{cycle['status']} | LAST PRICE: {last_price:,.4f}",
        color="white",
        fontsize=14,
        fontweight="bold",
        pad=14
    )

    fig.text(
        0.02,
        0.015,
        "R -> HOOK 1 -> HOOK 2 -> RALLY 1 -> CORRECTION "
        "-> RALLY 2 -> SMI -> LVS -> F -> 86.4% -> T",
        color="#cbd5e1",
        fontsize=8
    )

    fig.text(
        0.98,
        0.015,
        "NDS CANDIDATE ANALYSIS | NO ORDERS",
        ha="right",
        color="#94a3b8",
        fontsize=8
    )

    fig.tight_layout(
        rect=[0.02, 0.04, 0.99, 0.97]
    )

    fig.savefig(
        filename,
        dpi=190,
        facecolor=background,
        bbox_inches="tight"
    )

    plt.close(fig)


# ============================================================
# TELEGRAM
# ============================================================

def telegram_photo(filename, caption):
    token = (
        os.getenv("TELEGRAM_BOT_TOKEN")
        or os.getenv("TELEGRAM_TOKEN")
    )

    chat_id = (
        os.getenv("TELEGRAM_CHAT_ID")
        or os.getenv("TELEGRAM_CHAT")
    )

    if not token or not chat_id:
        log.warning("Telegram credentials missing.")
        return

    with open(filename, "rb") as photo:

        response = requests.post(
            f"https://api.telegram.org/bot{token}/sendPhoto",
            data={
                "chat_id": chat_id,
                "caption": caption[:1024]
            },
            files={
                "photo": photo
            },
            timeout=45
        )

    response.raise_for_status()

    result = response.json()

    if not result.get("ok"):
        raise RuntimeError(str(result))


def telegram_message(message):
    token = (
        os.getenv("TELEGRAM_BOT_TOKEN")
        or os.getenv("TELEGRAM_TOKEN")
    )

    chat_id = (
        os.getenv("TELEGRAM_CHAT_ID")
        or os.getenv("TELEGRAM_CHAT")
    )

    if not token or not chat_id:
        return

    response = SESSION.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data={
            "chat_id": chat_id,
            "text": message[:4000]
        },
        timeout=30
    )

    response.raise_for_status()


# ============================================================
# REPORT
# ============================================================

def make_report(name, symbol, df, pivots, cycle):

    last = float(
        df.iloc[-1]["close"]
    )

    last_time = df.iloc[-1]["time"].strftime(
        "%Y-%m-%d %H:%M UTC"
    )

    lines = [
        f"NDS POSITIVE CYCLE | {name} | {symbol}",
        f"VERSION: {VERSION}",
        "TIMEFRAME: 1 MINUTE",
        f"PRICE: {last:,.4f}",
        f"LAST CLOSED CANDLE: {last_time}",
        f"CONFIRMED PIVOTS: {len(pivots)}",
        "",
        f"CYCLE STATUS: {cycle['status']}",
        "",
        "STRUCTURAL COMPONENTS:"
    ]

    if not cycle["stages"]:
        lines.append(
            "No complete positive Hook Type A detected."
        )

    for stage in cycle["stages"]:

        p = stage["point"]

        lines.append(
            f"{stage['name']}: "
            f"{p['price']:,.4f} | {stage['status']} | "
            f"{p['time'].strftime('%H:%M UTC')}"
        )

    if cycle["target_864"] is not None:
        lines += [
            "",
            f"86.4% RETRACEMENT: {cycle['target_864']:,.4f}"
        ]

    lines += [
        "",
        "CYCLE SEQUENCE:",
        "R -> HOOK 1 -> HOOK 2 -> RALLY 1",
        "-> CORRECTION -> RALLY 2",
        "-> SELLERS MOVE IN -> LOW VOLUME SPIKE",
        "-> F -> 86.4% -> T",
        "",
        "Note: Automatic structural candidates,",
        "not guaranteed official NDS confirmations.",
        "No live orders are placed."
    ]

    return "\n".join(lines)


# ============================================================
# PROCESS
# ============================================================

def process_market(name, config):

    log.info(
        "Processing %s / %s",
        name,
        config["symbol"]
    )

    if config["source"] == "SPOT":
        df = fetch_btc()
    else:
        df = fetch_gold()

    pivots = find_pivots(df)

    cycle = detect_cycle(
        df,
        pivots
    )

    OUTPUT_DIR.mkdir(
        parents=True,
        exist_ok=True
    )

    filename = OUTPUT_DIR / (
        f"{name.lower()}_nds_positive_cycle_1m.png"
    )

    create_chart(
        name,
        config["symbol"],
        df,
        pivots,
        cycle,
        str(filename)
    )

    report = make_report(
        name,
        config["symbol"],
        df,
        pivots,
        cycle
    )

    print("\n" + "="*65)
    print(report)

    telegram_photo(
        str(filename),
        report
    )

    log.info(
        "%s completed: %s",
        name,
        cycle["status"]
    )


# ============================================================
# MAIN
# ============================================================

def main():

    errors = []

    for name, config in MARKETS.items():

        try:
            process_market(
                name,
                config
            )

        except Exception as exc:

            log.exception(
                "Market failed: %s",
                name
            )

            errors.append(
                f"{name}: {exc}"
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
