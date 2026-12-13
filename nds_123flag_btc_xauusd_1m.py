
import os
import time
import logging
import requests
import pandas as pd
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle
from matplotlib.ticker import MaxNLocator, FuncFormatter


# =========================================================
# NDS POSITIVE CYCLE MONITOR
# R -> HOOK 1 -> HOOK 2 -> RALLY 1 -> RALLY 2
# -> SELLERS MOVE IN -> LOW VOLUME SPIKE -> F
# -> CORRECTION -> 86.4% -> T
#
# BTC: XBTUSDT - Kraken Spot
# GOLD: PF_XAUUSD - Kraken Futures
# TIMEFRAME: 1 MINUTE
# PAPER / ANALYSIS ONLY - NO ORDERS
# =========================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

log = logging.getLogger("NDS-CYCLE")

CANDLE_COUNT = 240
PLOT_CANDLES = 150

PIVOT_LEFT = 2
PIVOT_RIGHT = 2

RETRACE = 0.864
RETRACE_TOLERANCE = 0.045

OUTPUT_DIR = "charts"

MARKETS = {
    "BTC": {
        "symbol": "XBTUSDT",
        "source": "KRAKEN_SPOT"
    },
    "XAUUSD": {
        "symbol": "PF_XAUUSD",
        "source": "KRAKEN_FUTURES"
    }
}

SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": "NDS-Cycle-Monitor/3.0"
})


# =========================================================
# DATA
# =========================================================

def clean_data(df):

    required = [
        "time", "open", "high",
        "low", "close", "volume"
    ]

    df = df[required].copy()

    df = df.dropna(
        subset=[
            "time", "open", "high",
            "low", "close"
        ]
    )

    df = df.sort_values("time")
    df = df.drop_duplicates("time")

    current_minute = pd.Timestamp.now(
        tz="UTC"
    ).floor("min")

    df = df[
        df["time"] < current_minute
    ]

    df["volume"] = df["volume"].fillna(0)

    return df.tail(
        CANDLE_COUNT
    ).reset_index(drop=True)


def fetch_btc():

    response = SESSION.get(
        "https://api.kraken.com/0/public/OHLC",
        params={
            "pair": "XBTUSDT",
            "interval": 1
        },
        timeout=30
    )

    response.raise_for_status()

    data = response.json()

    if data.get("error"):
        raise RuntimeError(str(data["error"]))

    result = data["result"]

    pair_key = next(
        key for key in result
        if key != "last"
    )

    df = pd.DataFrame(
        result[pair_key],
        columns=[
            "time", "open", "high", "low",
            "close", "vwap", "volume", "count"
        ]
    )

    df["time"] = pd.to_datetime(
        df["time"],
        unit="s",
        utc=True
    )

    for col in [
        "open", "high", "low",
        "close", "volume"
    ]:
        df[col] = pd.to_numeric(
            df[col],
            errors="coerce"
        )

    return clean_data(df)


def fetch_gold():

    now = int(time.time())

    start = now - CANDLE_COUNT * 60 - 300

    response = SESSION.get(
        "https://futures.kraken.com/api/charts/v1/trade/PF_XAUUSD/1m",
        params={
            "from": start,
            "to": now
        },
        timeout=30
    )

    response.raise_for_status()

    data = response.json()

    candles = data.get("candles", [])

    if not candles:
        raise RuntimeError(
            "No gold candles returned: " + str(data)
        )

    df = pd.DataFrame(candles)

    if "time" not in df.columns:
        raise RuntimeError(
            "Gold response has no time column."
        )

    if pd.api.types.is_numeric_dtype(df["time"]):

        sample = float(
            df["time"].dropna().iloc[0]
        )

        unit = (
            "ms"
            if sample > 100000000000
            else "s"
        )

        df["time"] = pd.to_datetime(
            df["time"],
            unit=unit,
            utc=True
        )

    else:

        df["time"] = pd.to_datetime(
            df["time"],
            utc=True,
            errors="coerce"
        )

    for col in [
        "open", "high", "low",
        "close", "volume"
    ]:

        if col not in df.columns:
            df[col] = 0

        df[col] = pd.to_numeric(
            df[col],
            errors="coerce"
        )

    return clean_data(df)


# =========================================================
# PIVOTS
# =========================================================

def find_pivots(df):

    highs = []
    lows = []

    for i in range(
        PIVOT_LEFT,
        len(df) - PIVOT_RIGHT
    ):

        high = float(df.iloc[i]["high"])
        low = float(df.iloc[i]["low"])

        hw = df["high"].iloc[
            i-PIVOT_LEFT:i+PIVOT_RIGHT+1
        ]

        lw = df["low"].iloc[
            i-PIVOT_LEFT:i+PIVOT_RIGHT+1
        ]

        if (
            high == hw.max()
            and (hw == high).sum() == 1
        ):

            highs.append({
                "i": i,
                "price": high,
                "kind": "H",
                "time": df.iloc[i]["time"]
            })

        if (
            low == lw.min()
            and (lw == low).sum() == 1
        ):

            lows.append({
                "i": i,
                "price": low,
                "kind": "L",
                "time": df.iloc[i]["time"]
            })

    pivots = sorted(
        highs + lows,
        key=lambda p: (p["i"], p["kind"])
    )

    clean = []

    for p in pivots:

        if (
            clean
            and clean[-1]["kind"] == p["kind"]
        ):

            old = clean[-1]

            if p["kind"] == "H":

                if p["price"] > old["price"]:
                    clean[-1] = p

            else:

                if p["price"] < old["price"]:
                    clean[-1] = p

        else:

            clean.append(p)

    return clean


# =========================================================
# HOOK DETECTOR
#
# Positive Hook candidate:
# T -> H1 -> L1 -> H2 -> L2 -> H3 -> L3
#
# H1 < H2 < H3
# L1 > L2 > L3
# L3 approximately 86.4% retracement
#
# This is a preliminary mechanical interpretation
# of the Hook diagram, not a complete official NDS engine.
# =========================================================

def detect_positive_hooks(pivots):

    hooks = []

    for end in range(6, len(pivots)):

        seq = pivots[end-6:end+1]

        kinds = "".join(
            p["kind"] for p in seq
        )

        if kinds != "LHLHLHL":
            continue

        p = [
            x["price"] for x in seq
        ]

        r = p[0]
        h1, l1 = p[1], p[2]
        h2, l2 = p[3], p[4]
        h3, l3 = p[5], p[6]

        if not (
            h1 < h2 < h3
            and l1 > l2 > l3
            and r < l3
        ):
            continue

        expected = (
            h3 - RETRACE * (h3 - r)
        )

        tolerance = (
            abs(h3 - r) * RETRACE_TOLERANCE
        )

        if abs(l3 - expected) > tolerance:
            continue

        hooks.append({
            "start": seq[0],
            "end": seq[-1],
            "points": seq,
            "expected_86": expected
        })

    return hooks


# =========================================================
# BEARISH MIRROR HOOK CANDIDATE
# Used to identify a possible hook in correction.
# =========================================================

def detect_correction_hook(pivots, start_index):

    subset = [
        p for p in pivots
        if p["i"] >= start_index
    ]

    candidates = []

    for end in range(6, len(subset)):

        seq = subset[end-6:end+1]

        kinds = "".join(
            p["kind"] for p in seq
        )

        if kinds != "HLHLHLH":
            continue

        p = [
            x["price"] for x in seq
        ]

        h0, l1, h1, l2, h2, l3, h3 = p

        if (
            l1 > l2 > l3
            and h0 > h1 > h2
            and h3 < h2
        ):

            candidates.append(seq)

    return (
        candidates[-1]
        if candidates
        else None
    )


# =========================================================
# CYCLE DETECTOR
# =========================================================

def find_cycle(df, pivots):

    hooks = detect_positive_hooks(pivots)

    result = {
        "stages": [],
        "status": "WAITING FOR HOOK 1",
        "complete": False,
        "direction": "BULLISH CYCLE CANDIDATE",
        "target_864": None,
        "correction_hook": None,
        "r": None,
        "f": None,
        "t": None
    }

    if not hooks:
        return result

    # Hook 1
    hook1 = hooks[-1]

    result["r"] = hook1["start"]
    result["stages"].append(
        ("R", hook1["start"], "CONFIRMED CANDIDATE")
    )

    result["stages"].append(
        ("HOOK 1", hook1["end"], "CANDIDATE")
    )

    # Find Hook 2 after Hook 1.
    later_hooks = [
        h for h in hooks
        if h["start"]["i"] > hook1["end"]["i"]
    ]

    if not later_hooks:

        result["status"] = "HOOK 1 FOUND / WAITING FOR HOOK 2"

        return result

    hook2 = later_hooks[-1]

    result["stages"].append(
        ("HOOK 2", hook2["end"], "CANDIDATE")
    )

    # Rally 1: highest pivot after Hook 2.
    after_hook2 = [
        p for p in pivots
        if p["i"] > hook2["end"]["i"]
        and p["kind"] == "H"
    ]

    if not after_hook2:

        result["status"] = "HOOK 2 FOUND / WAITING FOR RALLY 1"

        return result

    rally1 = max(
        after_hook2,
        key=lambda p: p["price"]
    )

    result["stages"].append(
        ("RALLY 1", rally1, "CANDIDATE")
    )

    # Correction between Rally 1 and Rally 2.
    correction_lows = [
        p for p in pivots
        if p["i"] > rally1["i"]
        and p["kind"] == "L"
    ]

    if not correction_lows:

        result["status"] = "RALLY 1 FOUND / WAITING FOR CORRECTION"

        return result

    correction1 = correction_lows[-1]

    result["stages"].append(
        ("CORRECTION 1", correction1, "CANDIDATE")
    )

    # Rally 2.
    rally2_candidates = [
        p for p in pivots
        if p["i"] > correction1["i"]
        and p["kind"] == "H"
        and p["price"] > rally1["price"]
    ]

    if not rally2_candidates:

        result["status"] = "CORRECTION FOUND / WAITING FOR RALLY 2"

        return result

    rally2 = rally2_candidates[-1]

    result["stages"].append(
        ("RALLY 2", rally2, "CANDIDATE")
    )

    # Sellers Move In:
    # pullback after Rally 2.
    sellers_candidates = [
        p for p in pivots
        if p["i"] > rally2["i"]
        and p["kind"] == "L"
    ]

    if not sellers_candidates:

        result["status"] = "RALLY 2 FOUND / WAITING FOR SELLERS MOVE IN"

        return result

    sellers = sellers_candidates[-1]

    result["stages"].append(
        ("SELLERS MOVE IN", sellers, "CANDIDATE")
    )

    # Low Volume Spike:
    # high after Sellers Move In with low relative volume.
    spike_candidates = [
        p for p in pivots
        if p["i"] > sellers["i"]
        and p["kind"] == "H"
    ]

    if not spike_candidates:

        result["status"] = "SELLERS MOVE IN / WAITING FOR LOW VOLUME SPIKE"

        return result

    spike = spike_candidates[-1]

    recent_volume = df["volume"].tail(30)

    average_volume = float(
        recent_volume.iloc[:-1].mean()
    )

    spike_volume = float(
        df.iloc[spike["i"]]["volume"]
    )

    low_volume = (
        average_volume > 0
        and spike_volume < average_volume * 0.75
    )

    result["stages"].append(
        (
            "LOW VOLUME SPIKE",
            spike,
            "CANDIDATE" if low_volume else "VOLUME NOT CONFIRMED"
        )
    )

    # F: high after the spike.
    f_candidates = [
        p for p in pivots
        if p["i"] >= spike["i"]
        and p["kind"] == "H"
    ]

    if not f_candidates:

        result["status"] = "SPIKE FOUND / WAITING FOR F"

        return result

    f_point = max(
        f_candidates,
        key=lambda p: p["price"]
    )

    result["f"] = f_point

    result["stages"].append(
        ("F", f_point, "CANDIDATE")
    )

    # 86.4% retracement from R to F.
    r_price = result["r"]["price"]
    f_price = f_point["price"]

    target = (
        f_price - RETRACE * (f_price - r_price)
    )

    result["target_864"] = target

    # Correction after F.
    correction_lows = [
        p for p in pivots
        if p["i"] > f_point["i"]
        and p["kind"] == "L"
    ]

    if not correction_lows:

        result["status"] = "F FOUND / WAITING FOR CORRECTION TO 86.4%"

        return result

    t_candidate = correction_lows[-1]

    result["stages"].append(
        ("CORRECTION AFTER F", t_candidate, "CANDIDATE")
    )

    # New corrective hook candidate.
    correction_hook = detect_correction_hook(
        pivots,
        f_point["i"]
    )

    result["correction_hook"] = correction_hook

    if correction_hook:

        result["stages"].append(
            (
                "NEW CORRECTIVE HOOK",
                correction_hook[-1],
                "CANDIDATE"
            )
        )

    # T only when price reaches the 86.4% target.
    current_price = float(
        df.iloc[-1]["close"]
    )

    reached = (
        t_candidate["price"] <= target
        or current_price <= target
    )

    if reached:

        result["t"] = t_candidate

        result["stages"].append(
            ("T", t_candidate, "TARGET REACHED")
        )

        result["status"] = "CYCLE TARGET 86.4% REACHED"
        result["complete"] = True

    else:

        result["status"] = "CORRECTION IN PROGRESS / 86.4% NOT REACHED"

    return result


# =========================================================
# CHART
# =========================================================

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

    fig, (ax, vax) = plt.subplots(
        2,
        1,
        figsize=(20, 12),
        sharex=True,
        gridspec_kw={
            "height_ratios": [4.5, 1],
            "hspace": 0.06
        }
    )

    background = "#101722"

    fig.patch.set_facecolor(background)

    for axis in [ax, vax]:

        axis.set_facecolor(background)

        axis.grid(
            True,
            color="#475569",
            alpha=0.25
        )

        axis.tick_params(
            colors="#cbd5e1",
            labelsize=9
        )

        for spine in axis.spines.values():
            spine.set_color("#475569")

    # Candles
    for i, row in view.iterrows():

        o = float(row["open"])
        h = float(row["high"])
        l = float(row["low"])
        c = float(row["close"])

        color = (
            "#20c997"
            if c >= o
            else "#ff5b64"
        )

        ax.vlines(
            i, l, h,
            color=color,
            linewidth=1.2,
            zorder=2
        )

        body = abs(c - o)

        if body > 0:

            ax.add_patch(
                Rectangle(
                    (i - 0.34, min(o, c)),
                    0.68,
                    body,
                    facecolor=color,
                    edgecolor=color,
                    linewidth=0.7,
                    zorder=3
                )
            )

    # Background pivots
    for p in pivots:

        local_i = p["i"] - offset

        if not 0 <= local_i < len(view):
            continue

        ax.scatter(
            local_i,
            p["price"],
            s=20,
            color=(
                "#e6b94a"
                if p["kind"] == "H"
                else "#56a8f5"
            ),
            alpha=0.45,
            zorder=4
        )

    # Cycle stage labels
    stage_colors = {
        "R": "#ffffff",
        "HOOK 1": "#42a5f5",
        "HOOK 2": "#42a5f5",
        "RALLY 1": "#00e676",
        "CORRECTION 1": "#ffca28",
        "RALLY 2": "#00e676",
        "SELLERS MOVE IN": "#ff7043",
        "LOW VOLUME SPIKE": "#ce93d8",
        "F": "#ffffff",
        "CORRECTION AFTER F": "#ffca28",
        "NEW CORRECTIVE HOOK": "#42a5f5",
        "T": "#ffffff"
    }

    for label, point, status in cycle["stages"]:

        if isinstance(point, list):
            point = point[-1]

        local_i = point["i"] - offset

        if not 0 <= local_i < len(view):
            continue

        color = stage_colors.get(
            label,
            "#ffffff"
        )

        marker = (
            "v" if point["kind"] == "H"
            else "^"
        )

        ax.scatter(
            local_i,
            point["price"],
            marker=marker,
            s=85,
            color=color,
            edgecolor="white",
            linewidth=0.8,
            zorder=8
        )

        vertical = (
            18 if point["kind"] == "H"
            else -25
        )

        ax.annotate(
            label,
            (local_i, point["price"]),
            xytext=(0, vertical),
            textcoords="offset points",
            ha="center",
            color=color,
            fontsize=8,
            fontweight="bold",
            bbox={
                "boxstyle": "round,pad=0.25",
                "facecolor": background,
                "edgecolor": color,
                "alpha": 0.95
            },
            zorder=9
        )

    # Draw cycle sequence
    ordered_points = []

    for label, point, status in cycle["stages"]:

        if isinstance(point, list):
            point = point[-1]

        local_i = point["i"] - offset

        if 0 <= local_i < len(view):

            ordered_points.append(
                (local_i, point["price"])
            )

    if len(ordered_points) >= 2:

        ax.plot(
            [p[0] for p in ordered_points],
            [p[1] for p in ordered_points],
            color="#dce6f1",
            linewidth=1.3,
            alpha=0.65,
            linestyle="--",
            zorder=5
        )

    # 86.4% target
    if cycle["target_864"] is not None:

        target = cycle["target_864"]

        ax.axhline(
            target,
            color="#ffd54f",
            linewidth=1.7,
            linestyle="--",
            label="86.4% Cycle Target",
            zorder=5
        )

        ax.text(
            len(view) - 2,
            target,
            f"  86.4% = {target:,.4f}",
            color="#ffd54f",
            fontsize=9,
            ha="right",
            va="bottom",
            fontweight="bold"
        )

    # Volume
    for i, row in view.iterrows():

        color = (
            "#20c997"
            if row["close"] >= row["open"]
            else "#ff5b64"
        )

        vax.bar(
            i,
            float(row["volume"]),
            color=color,
            width=0.68,
            alpha=0.75
        )

    # Time labels
    times = view["time"]

    def time_formatter(pos, _):

        i = int(round(pos))

        if 0 <= i < len(times):

            return times.iloc[i].strftime(
                "%H:%M"
            )

        return ""

    vax.xaxis.set_major_locator(
        MaxNLocator(
            nbins=12,
            integer=True
        )
    )

    vax.xaxis.set_major_formatter(
        FuncFormatter(time_formatter)
    )

    vax.set_xlim(
        -1,
        len(view)
    )

    vax.set_ylabel(
        "Volume",
        color="#cbd5e1"
    )

    ax.set_ylabel(
        "Price",
        color="#cbd5e1"
    )

    vax.set_xlabel(
        "Time UTC",
        color="#cbd5e1"
    )

    # Price scale
    low = float(view["low"].min())
    high = float(view["high"].max())

    padding = max(
        (high - low) * 0.12,
        abs(high) * 0.0005
    )

    ax.set_ylim(
        low - padding,
        high + padding
    )

    ax.set_title(
        f"{name} | {symbol} | NDS POSITIVE CYCLE | 1m\n"
        f"{cycle['status']}",
        color="white",
        fontsize=14,
        fontweight="bold",
        pad=15
    )

    ax.legend(
        loc="upper left",
        facecolor="#172333",
        edgecolor="#475569",
        labelcolor="white",
        fontsize=8
    )

    fig.tight_layout(
        rect=[0, 0.02, 1, 0.97]
    )

    fig.savefig(
        filename,
        dpi=180,
        facecolor=background,
        bbox_inches="tight"
    )

    plt.close(fig)


# =========================================================
# REPORT
# =========================================================

def make_report(name, symbol, df, pivots, cycle):

    last = float(
        df.iloc[-1]["close"]
    )

    last_time = df.iloc[-1]["time"].strftime(
        "%Y-%m-%d %H:%M UTC"
    )

    lines = [
        f"{name} | {symbol} | 1m",
        f"Price: {last:,.4f}",
        f"Last closed candle: {last_time}",
        f"Cycle status: {cycle['status']}",
        f"Detected pivots: {len(pivots)}",
        "",
        "NDS POSITIVE CYCLE:",
    ]

    for label, point, status in cycle["stages"]:

        if isinstance(point, list):
            point = point[-1]

        lines.append(
            f"{label}: {point['price']:,.4f} | {status}"
        )

    if cycle["target_864"] is not None:

        lines += [
            "",
            f"86.4% Cycle Target: {cycle['target_864']:,.4f}"
        ]

    if cycle["correction_hook"]:

        lines += [
            "",
            "NEW CORRECTIVE HOOK:",
            "A possible corrective hook was detected."
        ]

    lines += [
        "",
        "IMPORTANT:",
        "This is a preliminary NDS cycle detector.",
        "Stage labels are algorithmic candidates.",
        "86.4% level is calculated from R to F.",
        "Hook/Rally rules require further validation.",
        "",
        "Analysis only. No live orders."
    ]

    return "\n".join(lines)


# =========================================================
# TELEGRAM
# =========================================================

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
        log.warning("Telegram secrets missing.")
        return

    response = requests.post(
        f"https://api.telegram.org/bot{token}/sendPhoto",
        data={
            "chat_id": chat_id,
            "caption": caption[:1024]
        },
        files={
            "photo": open(filename, "rb")
        },
        timeout=40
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
        timeout=25
    )

    response.raise_for_status()


# =========================================================
# PROCESS
# =========================================================

def process_market(name, config):

    log.info(
        "Downloading %s",
        name
    )

    if config["source"] == "KRAKEN_SPOT":
        df = fetch_btc()
    else:
        df = fetch_gold()

    if len(df) < 40:

        raise RuntimeError(
            f"Insufficient candles: {len(df)}"
        )

    pivots = find_pivots(df)

    cycle = find_cycle(
        df,
        pivots
    )

    filename = (
        f"{OUTPUT_DIR}/"
        f"{name.lower()}_nds_cycle_1m.png"
    )

    create_chart(
        name,
        config["symbol"],
        df,
        pivots,
        cycle,
        filename
    )

    report = make_report(
        name,
        config["symbol"],
        df,
        pivots,
        cycle
    )

    print("\n" + "=" * 70)
    print(report)

    telegram_photo(
        filename,
        report
    )

    log.info(
        "%s completed. Price=%s",
        name,
        df.iloc[-1]["close"]
    )


# =========================================================
# MAIN
# =========================================================

def main():

    os.makedirs(
        OUTPUT_DIR,
        exist_ok=True
    )

    errors = []

    for name, config in MARKETS.items():

        try:

            process_market(
                name,
                config
            )

        except Exception as exc:

            log.exception(
                "Error processing %s",
                name
            )

            errors.append(
                f"{name}: {str(exc)}"
            )

    if errors:

        message = (
            "NDS CYCLE MONITOR ERRORS\n\n"
            + "\n".join(errors)
        )

        telegram_message(message)

        raise RuntimeError(message)


if __name__ == "__main__":
    main()
