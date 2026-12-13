
import os
import time
import logging
from datetime import datetime, timezone

import requests
import pandas as pd
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.dates as mdates
from matplotlib.patches import Rectangle

# =========================================================
# NDS 123FLAG MONITOR
# BTC: XBTUSDT - Kraken Spot
# GOLD: PF_XAUUSD - Kraken Futures
# TIMEFRAME: 1 MINUTE
# RUN: EVERY 5 MINUTES
# PAPER / ANALYSIS ONLY - NO ORDERS
# =========================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

log = logging.getLogger("NDS")

CANDLE_COUNT = 240
PLOT_CANDLES = 140

PIVOT_LEFT = 2
PIVOT_RIGHT = 2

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
    "User-Agent": "NDS-123Flag-Monitor/1.0"
})


# =========================================================
# DATA DOWNLOAD
# =========================================================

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
    data = response.json()

    if data.get("error"):
        raise RuntimeError(str(data["error"]))

    result = data["result"]

    pair_key = next(
        key for key in result.keys()
        if key != "last"
    )

    rows = result[pair_key]

    df = pd.DataFrame(
        rows,
        columns=[
            "time",
            "open",
            "high",
            "low",
            "close",
            "vwap",
            "volume",
            "count"
        ]
    )

    df["time"] = pd.to_datetime(
        df["time"],
        unit="s",
        utc=True
    )

    for col in ["open", "high", "low", "close", "volume"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")

    return clean_data(df)


def fetch_gold():

    now = int(time.time())

    start = now - CANDLE_COUNT * 60 - 300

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

    data = response.json()

    candles = data.get("candles", [])

    if not candles:
        raise RuntimeError(
            "No XAUUSD candles returned: " + str(data)
        )

    df = pd.DataFrame(candles)

    df["time"] = pd.to_datetime(
        df["time"],
        unit="ms",
        utc=True
    )

    for col in ["open", "high", "low", "close", "volume"]:
        if col not in df.columns:
            df[col] = 0

        df[col] = pd.to_numeric(
            df[col],
            errors="coerce"
        )

    return clean_data(df)


def clean_data(df):

    required = [
        "time", "open", "high",
        "low", "close", "volume"
    ]

    df = df[required].copy()

    df = df.dropna(
        subset=["time", "open", "high", "low", "close"]
    )

    df = df.sort_values("time")
    df = df.drop_duplicates("time")

    # Ignore the currently forming candle.
    current_minute = pd.Timestamp.now(
        tz="UTC"
    ).floor("min")

    df = df[df["time"] < current_minute]

    return df.tail(CANDLE_COUNT).reset_index(drop=True)


# =========================================================
# PIVOT / NODE DETECTION
# =========================================================

def find_pivots(df):

    highs = []
    lows = []

    left = PIVOT_LEFT
    right = PIVOT_RIGHT

    for i in range(left, len(df) - right):

        high = float(df.iloc[i]["high"])
        low = float(df.iloc[i]["low"])

        high_window = df["high"].iloc[
            i-left:i+right+1
        ]

        low_window = df["low"].iloc[
            i-left:i+right+1
        ]

        # Unique pivot high
        if (
            high == high_window.max()
            and (high_window == high).sum() == 1
        ):

            highs.append({
                "i": i,
                "price": high,
                "kind": "H",
                "time": df.iloc[i]["time"]
            })

        # Unique pivot low
        if (
            low == low_window.min()
            and (low_window == low).sum() == 1
        ):

            lows.append({
                "i": i,
                "price": low,
                "kind": "L",
                "time": df.iloc[i]["time"]
            })

    pivots = sorted(
        highs + lows,
        key=lambda x: x["i"]
    )

    # Remove consecutive same-type pivots.
    # Keep only the more extreme one.
    clean = []

    for p in pivots:

        if clean and clean[-1]["kind"] == p["kind"]:

            previous = clean[-1]

            if p["kind"] == "H":

                if p["price"] > previous["price"]:
                    clean[-1] = p

            else:

                if p["price"] < previous["price"]:
                    clean[-1] = p

        else:

            clean.append(p)

    return clean


# =========================================================
# 123 FLAG DETECTOR
# =========================================================

def detect_123flag(pivots):

    bullish = None
    bearish = None

    # Bullish:
    # Starting Low -> High 1 -> Higher Low
    # -> Higher High 2 -> Higher Low -> Higher High 3

    for end in range(len(pivots) - 1, 4, -1):

        seq = pivots[end-5:end+1]

        kinds = "".join(
            p["kind"] for p in seq
        )

        prices = [
            p["price"] for p in seq
        ]

        if kinds == "LHLHLH":

            if (
                prices[1] < prices[3] < prices[5]
                and prices[0] < prices[2] < prices[4]
            ):

                bullish = seq
                break

    # Bearish mirror:
    # Starting High -> Low 1 -> Lower High
    # -> Lower Low 2 -> Lower High -> Lower Low 3

    for end in range(len(pivots) - 1, 4, -1):

        seq = pivots[end-5:end+1]

        kinds = "".join(
            p["kind"] for p in seq
        )

        prices = [
            p["price"] for p in seq
        ]

        if kinds == "HLHLHL":

            if (
                prices[1] > prices[3] > prices[5]
                and prices[0] > prices[2] > prices[4]
            ):

                bearish = seq
                break

    return {
        "bullish": bullish,
        "bearish": bearish
    }


# =========================================================
# MARKET STRUCTURE
# =========================================================

def analyze_structure(df, pivots, setup):

    last_price = float(df.iloc[-1]["close"])

    highs = [
        p["price"] for p in pivots
        if p["kind"] == "H"
    ]

    lows = [
        p["price"] for p in pivots
        if p["kind"] == "L"
    ]

    state = "RANGE / UNCONFIRMED"

    if setup["bullish"]:

        state = "BULLISH 123FLAG CANDIDATE"

    elif setup["bearish"]:

        state = "BEARISH 123FLAG CANDIDATE"

    elif len(highs) >= 2 and len(lows) >= 2:

        if (
            highs[-1] > highs[-2]
            and lows[-1] > lows[-2]
        ):

            state = "HIGHER HIGH / HIGHER LOW"

        elif (
            highs[-1] < highs[-2]
            and lows[-1] < lows[-2]
        ):

            state = "LOWER HIGH / LOWER LOW"

    # Volume clues
    volume = df["volume"]

    average_volume = float(
        volume.tail(30).iloc[:-1].mean()
    )

    last_volume = float(
        df.iloc[-1]["volume"]
    )

    clues = []

    if average_volume > 0:

        if last_volume >= average_volume * 2:

            clues.append(
                "VOLUME SPIKE CANDIDATE"
            )

        if last_volume <= average_volume * 0.65:

            candle = df.iloc[-1]

            body = abs(
                float(candle["close"]) -
                float(candle["open"])
            )

            upper_wick = (
                float(candle["high"]) -
                max(
                    float(candle["open"]),
                    float(candle["close"])
                )
            )

            lower_wick = (
                min(
                    float(candle["open"]),
                    float(candle["close"])
                ) -
                float(candle["low"])
            )

            if (
                upper_wick > body * 1.5
                or lower_wick > body * 1.5
            ):

                clues.append(
                    "LOW VOLUME SPIKE CANDIDATE"
                )

    if setup["bullish"]:

        clues.append("BULLISH 123FLAG")

    if setup["bearish"]:

        clues.append("BEARISH 123FLAG")

    if not clues:

        clues.append("NO SPECIAL EVENT")

    return state, last_price, clues


# =========================================================
# CHART GENERATOR
# =========================================================

def create_chart(
    name,
    symbol,
    df,
    pivots,
    setup,
    filename
):

    view = df.tail(
        PLOT_CANDLES
    ).copy().reset_index(drop=True)

    offset = len(df) - len(view)

    fig, ax = plt.subplots(
        figsize=(17, 9)
    )

    fig.patch.set_facecolor("#101722")
    ax.set_facecolor("#101722")

    ax.grid(
        True,
        color="#334155",
        alpha=0.35
    )

    x = mdates.date2num(
        view["time"].dt.tz_convert(None).dt.to_pydatetime()
    )

    candle_width = (
        (x[1] - x[0]) * 0.72
        if len(x) > 1
        else 0.0005
    )

    # Candles
    for i, row in view.iterrows():

        o = float(row["open"])
        h = float(row["high"])
        l = float(row["low"])
        c = float(row["close"])

        color = (
            "#26c281"
            if c >= o
            else "#ef5350"
        )

        ax.vlines(
            x[i],
            l,
            h,
            color=color,
            linewidth=1
        )

        bottom = min(o, c)

        height = max(
            abs(c-o),
            (h-l) * 0.003,
            1e-10
        )

        rect = Rectangle(
            (x[i] - candle_width/2, bottom),
            candle_width,
            height,
            facecolor=color,
            edgecolor=color,
            linewidth=0.6
        )

        ax.add_patch(rect)

    # Confirmed pivots
    visible = [
        p for p in pivots
        if p["i"] >= offset
    ]

    high_count = 0
    low_count = 0

    for p in visible:

        xi = x[p["i"] - offset]

        if p["kind"] == "H":

            high_count += 1

            ax.scatter(
                xi,
                p["price"],
                marker="v",
                s=55,
                color="#ffca28",
                zorder=5
            )

            ax.annotate(
                f"H{high_count}",
                (xi, p["price"]),
                xytext=(0, 10),
                textcoords="offset points",
                ha="center",
                color="#ffdf80",
                fontsize=8
            )

        else:

            low_count += 1

            ax.scatter(
                xi,
                p["price"],
                marker="^",
                s=55,
                color="#42a5f5",
                zorder=5
            )

            ax.annotate(
                f"L{low_count}",
                (xi, p["price"]),
                xytext=(0, -15),
                textcoords="offset points",
                ha="center",
                color="#90caf9",
                fontsize=8
            )

    # Highlight 123Flag
    candidate = (
        setup["bullish"]
        if setup["bullish"]
        else setup["bearish"]
    )

    if candidate:

        color = (
            "#00e676"
            if setup["bullish"]
            else "#ff5252"
        )

        points = [
            p for p in candidate
            if p["i"] >= offset
        ]

        if len(points) >= 2:

            xx = [
                x[p["i"] - offset]
                for p in points
            ]

            yy = [
                p["price"]
                for p in points
            ]

            ax.plot(
                xx,
                yy,
                color=color,
                linewidth=2.3,
                marker="o",
                markersize=6,
                zorder=7
            )

            labels = [
                "START",
                "1",
                "CORR 1",
                "2",
                "CORR 2",
                "3"
            ]

            for p, label in zip(points, labels):

                xi = x[p["i"] - offset]

                ax.annotate(
                    label,
                    (xi, p["price"]),
                    xytext=(5, 13),
                    textcoords="offset points",
                    color=color,
                    fontsize=9,
                    weight="bold"
                )

    state, last, clues = analyze_structure(
        df,
        pivots,
        setup
    )

    ax.set_title(
        f"{name} | {symbol} | 1 MINUTE\n"
        f"{state} | Last: {last:,.4f}",
        color="white",
        fontsize=14,
        pad=15
    )

    ax.xaxis.set_major_formatter(
        mdates.DateFormatter("%H:%M")
    )

    ax.tick_params(
        colors="#cbd5e1",
        labelsize=8
    )

    ax.set_ylabel(
        "Price",
        color="#cbd5e1"
    )

    ax.set_xlabel(
        "Time UTC",
        color="#cbd5e1"
    )

    for spine in ax.spines.values():

        spine.set_color("#475569")

    fig.autofmt_xdate()
    fig.tight_layout()

    fig.savefig(
        filename,
        dpi=150,
        facecolor=fig.get_facecolor()
    )

    plt.close(fig)

    return state, last, clues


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

        log.warning(
            "Telegram secrets not configured."
        )

        return

    url = (
        f"https://api.telegram.org/"
        f"bot{token}/sendPhoto"
    )

    with open(filename, "rb") as photo:

        response = requests.post(
            url,
            data={
                "chat_id": chat_id,
                "caption": caption[:1024]
            },
            files={
                "photo": photo
            },
            timeout=40
        )

    response.raise_for_status()

    result = response.json()

    if not result.get("ok"):

        raise RuntimeError(
            "Telegram error: " + str(result)
        )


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
# REPORT
# =========================================================

def make_report(
    name,
    symbol,
    df,
    pivots,
    setup,
    state,
    last,
    clues
):

    last_time = df.iloc[-1]["time"].strftime(
        "%Y-%m-%d %H:%M UTC"
    )

    if setup["bullish"]:

        direction = "BULLISH"
        pattern = "Bullish 123Flag candidate"

    elif setup["bearish"]:

        direction = "BEARISH"
        pattern = "Bearish 123Flag candidate"

    else:

        direction = "UNCONFIRMED"
        pattern = "No complete 123Flag detected"

    lines = [
        f"{name} | {symbol} | 1m",
        f"Price: {last:,.4f}",
        f"Last closed candle: {last_time}",
        f"Structure: {state}",
        f"Direction: {direction}",
        f"Pattern: {pattern}",
        f"Confirmed pivots: {len(pivots)}",
        "",
        "STRUCTURE COMPONENTS:"
    ]

    for clue in clues:

        lines.append("- " + clue)

    if setup["bullish"]:

        lines += [
            "",
            "Bullish sequence:",
            "START LOW -> HIGH 1 -> HIGHER LOW",
            "-> HIGH 2 -> HIGHER LOW -> HIGH 3"
        ]

    elif setup["bearish"]:

        lines += [
            "",
            "Bearish sequence:",
            "START HIGH -> LOW 1 -> LOWER HIGH",
            "-> LOW 2 -> LOWER HIGH -> LOW 3"
        ]

    lines += [
        "",
        "NDS notes:",
        "Hook/Rally/SMI/LVS are not confirmed",
        "by this preliminary automatic detector.",
        "Volume and wick labels are heuristic clues.",
        "",
        "Analysis only. No live orders."
    ]

    return "\n".join(lines)


# =========================================================
# MAIN
# =========================================================

def process_market(name, config):

    symbol = config["symbol"]

    log.info(
        "Downloading %s (%s)",
        name,
        symbol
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

    setup = detect_123flag(pivots)

    filename = (
        f"{OUTPUT_DIR}/"
        f"{name.lower()}_nds_1m.png"
    )

    state, last, clues = create_chart(
        name,
        symbol,
        df,
        pivots,
        setup,
        filename
    )

    report = make_report(
        name,
        symbol,
        df,
        pivots,
        setup,
        state,
        last,
        clues
    )

    print("\n" + "=" * 65)
    print(report)

    telegram_photo(
        filename,
        report
    )

    log.info(
        "%s completed. Price=%s",
        name,
        last
    )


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

        error_text = (
            "NDS MONITOR ERRORS\n\n"
            + "\n".join(errors)
        )

        telegram_message(error_text)

        raise RuntimeError(error_text)


if __name__ == "__main__":

    main()
