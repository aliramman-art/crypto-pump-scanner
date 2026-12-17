
#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
NDS DOUBLE HOOK MTF
===================

M15:
    Heikin Ashi determines impulse and correction legs.
    Minimum 4 consecutive HA candles per leg.
    Minimum leg range = 2 * ATR.
    Actual OHLC prices are used for all trading levels.
    Chart displays only impulse + correction.

BUY:
    Bullish M15 impulse
    Bearish M15 correction >= 86.4%
    Two consecutive positive M1 hooks
    M1 close above both hook highs
    TP = 86.4% upward retracement of bearish correction

SELL:
    Bearish M15 impulse
    Bullish M15 correction >= 86.4%
    Two consecutive negative M1 hooks
    M1 close below both hook lows
    TP = 86.4% downward retracement of bullish correction

M1 HOOKS:
    No pivot detection.
    Positive: S -> H -> P
    Negative: S -> L -> P

Charts:
    M15: Only impulse + correction.
    M1: Normal Japanese candles, tightly packed,
        zoomed around the double hook.

Paper trading only.
No live orders.
"""

import os
import sqlite3
import logging
from datetime import datetime, timezone
from pathlib import Path

import requests
import pandas as pd
import numpy as np

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle


# ============================================================
# CONFIG
# ============================================================

DB_PATH = Path(os.getenv("NDS_DB_PATH", "nds_double_hook.sqlite3"))

CHART_DIR = Path("charts")
CHART_DIR.mkdir(exist_ok=True)

MARKETS = {
    "BTC": {
        "kind": "spot",
        "symbol": "XBTUSDT",
        "display": "BTC / XBTUSDT",
    },
    "GOLD": {
        "kind": "futures",
        "symbol": "PF_XAUUSD",
        "display": "GOLD / PF_XAUUSD",
    },
}

TELEGRAM_BOT_TOKEN = (
    os.getenv("TELEGRAM_BOT_TOKEN")
    or os.getenv("TELEGRAM_TOKEN", "")
)

TELEGRAM_CHAT_ID = (
    os.getenv("TELEGRAM_CHAT_ID")
    or os.getenv("TELEGRAM_CHAT", "")
)

ATR_PERIOD = 14

# M15 leg validation
MIN_HA_LEG_CANDLES = 4
MIN_HA_LEG_ATR = 2.0

M15_RETRACE_TRIGGER = 0.864
M15_TP_RETRACE = 0.864

M1_HISTORY = 700
M15_HISTORY = 700

# M1 chart
M1_CHART_CANDLES = 90
M1_CHART_LEFT_PADDING = 8
M1_CHART_RIGHT_PADDING = 10

PAPER_QUANTITY = 1.0

MIN_RR = float(os.getenv("MIN_RR", "0"))

SIGNAL_LOOKBACK_MINUTES = 10

REQUEST_TIMEOUT = 25

USER_AGENT = "NDS-Double-Hook-MTF/3.0"


# ============================================================
# LOGGING
# ============================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

log = logging.getLogger("NDS")


# ============================================================
# DATABASE
# ============================================================

def db_connect():

    con = sqlite3.connect(DB_PATH)

    con.execute("""
        CREATE TABLE IF NOT EXISTS trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT NOT NULL,
            setup_key TEXT NOT NULL,
            signal_time TEXT NOT NULL,
            entry REAL NOT NULL,
            stop_loss REAL NOT NULL,
            take_profit REAL NOT NULL,
            quantity REAL NOT NULL,
            status TEXT NOT NULL,
            exit_time TEXT,
            exit_price REAL,
            pnl REAL,
            pnl_pct REAL,
            result TEXT
        )
    """)

    columns = {
        row[1]
        for row in con.execute(
            "PRAGMA table_info(trades)"
        ).fetchall()
    }

    if "side" not in columns:
        con.execute(
            "ALTER TABLE trades ADD COLUMN side TEXT NOT NULL DEFAULT 'BUY'"
        )

    con.execute("""
        CREATE TABLE IF NOT EXISTS signals (
            symbol TEXT PRIMARY KEY,
            last_signal_key TEXT
        )
    """)

    con.commit()

    return con


def get_open_trade(con, symbol):

    return con.execute(
        """
        SELECT id, setup_key, signal_time, entry, stop_loss,
               take_profit, quantity, side
        FROM trades
        WHERE symbol=? AND status='OPEN'
        ORDER BY id DESC LIMIT 1
        """,
        (symbol,)
    ).fetchone()


def get_last_signal_key(con, symbol):

    row = con.execute(
        "SELECT last_signal_key FROM signals WHERE symbol=?",
        (symbol,)
    ).fetchone()

    return row[0] if row else None


def set_last_signal_key(con, symbol, key):

    con.execute(
        """
        INSERT INTO signals(symbol,last_signal_key)
        VALUES(?,?)
        ON CONFLICT(symbol)
        DO UPDATE SET last_signal_key=excluded.last_signal_key
        """,
        (symbol, key)
    )

    con.commit()


# ============================================================
# MARKET DATA
# ============================================================

def http_get(url, params=None):

    response = requests.get(
        url,
        params=params,
        timeout=REQUEST_TIMEOUT,
        headers={"User-Agent": USER_AGENT}
    )

    response.raise_for_status()

    return response.json()


def clean_closed_candles(df, interval_minutes):

    df = df.dropna(
        subset=["time", "open", "high", "low", "close"]
    ).copy()

    df = (
        df.sort_values("time")
        .drop_duplicates("time")
        .reset_index(drop=True)
    )

    now = pd.Timestamp.now(tz="UTC")

    df = df[
        df["time"] + pd.Timedelta(minutes=interval_minutes) <= now
    ]

    return df.reset_index(drop=True)


def fetch_spot_ohlc(pair, interval):

    url = "https://api.kraken.com/0/public/OHLC"

    data = http_get(
        url,
        {
            "pair": pair,
            "interval": interval
        }
    )

    if data.get("error"):
        raise RuntimeError(
            f"Kraken Spot error: {data['error']}"
        )

    result = data.get("result", {})

    pair_key = next(
        (k for k in result.keys() if k != "last"),
        None
    )

    if not pair_key:
        raise RuntimeError(
            f"No OHLC data returned for {pair}"
        )

    df = pd.DataFrame(
        result[pair_key],
        columns=[
            "time", "open", "high", "low",
            "close", "vwap", "volume", "count"
        ]
    )

    df = df[
        ["time", "open", "high", "low", "close", "volume"]
    ].copy()

    df["time"] = pd.to_datetime(
        df["time"].astype(float),
        unit="s",
        utc=True
    )

    for col in ["open", "high", "low", "close", "volume"]:
        df[col] = pd.to_numeric(
            df[col],
            errors="coerce"
        )

    return clean_closed_candles(df, interval)


def fetch_futures_ohlc(symbol, resolution):

    now = int(datetime.now(timezone.utc).timestamp())

    minutes = 1 if resolution == "1m" else 15

    history = (
        M1_HISTORY if minutes == 1
        else M15_HISTORY
    )

    start = now - history * minutes * 60

    url = (
        f"https://futures.kraken.com/api/charts/"
        f"v1/trade/{symbol}/{resolution}"
    )

    data = http_get(
        url,
        {
            "from": start,
            "to": now
        }
    )

    candles = data.get("candles")

    if candles is None and isinstance(data.get("result"), dict):
        candles = data["result"].get("candles")

    if not candles:
        raise RuntimeError(
            f"No Futures candles returned for {symbol} {resolution}"
        )

    df = pd.DataFrame(candles)

    required = [
        "time", "open", "high", "low", "close"
    ]

    if not all(c in df.columns for c in required):
        raise RuntimeError(
            f"Unexpected Futures candle format: {list(df.columns)}"
        )

    raw_time = pd.to_numeric(
        df["time"],
        errors="coerce"
    )

    median_time = raw_time.dropna().median()

    unit = "ms" if median_time > 10**11 else "s"

    df["time"] = pd.to_datetime(
        raw_time,
        unit=unit,
        utc=True
    )

    if "volume" not in df.columns:
        df["volume"] = 0.0

    for col in ["open", "high", "low", "close", "volume"]:
        df[col] = pd.to_numeric(
            df[col],
            errors="coerce"
        )

    return clean_closed_candles(
        df[
            ["time", "open", "high", "low", "close", "volume"]
        ],
        minutes
    )


def fetch_market_data(market):

    symbol = market["symbol"]

    if market["kind"] == "spot":

        m1 = fetch_spot_ohlc(symbol, 1)
        m15 = fetch_spot_ohlc(symbol, 15)

    else:

        m1 = fetch_futures_ohlc(symbol, "1m")
        m15 = fetch_futures_ohlc(symbol, "15m")

    if len(m1) < 100 or len(m15) < 50:

        raise RuntimeError(
            f"Not enough candles for {symbol}: "
            f"M1={len(m1)}, M15={len(m15)}"
        )

    return m1, m15


# ============================================================
# ATR
# ============================================================

def add_atr(df, period=ATR_PERIOD):

    out = df.copy()

    prev_close = out["close"].shift(1)

    tr = pd.concat(
        [
            out["high"] - out["low"],
            (out["high"] - prev_close).abs(),
            (out["low"] - prev_close).abs()
        ],
        axis=1
    ).max(axis=1)

    out["atr"] = tr.rolling(period).mean()

    return out


# ============================================================
# HEIKIN ASHI
# ============================================================

def add_heikin_ashi(df):

    out = add_atr(
        df.reset_index(drop=True)
    )

    out["ha_close"] = (
        out["open"]
        + out["high"]
        + out["low"]
        + out["close"]
    ) / 4.0

    ha_open = np.zeros(len(out), dtype=float)

    if len(out):

        ha_open[0] = (
            float(out.loc[0, "open"])
            + float(out.loc[0, "close"])
        ) / 2.0

        for i in range(1, len(out)):

            ha_open[i] = (
                ha_open[i - 1]
                + float(out.loc[i - 1, "ha_close"])
            ) / 2.0

    out["ha_open"] = ha_open

    out["ha_high"] = out[
        ["high", "ha_open", "ha_close"]
    ].max(axis=1)

    out["ha_low"] = out[
        ["low", "ha_open", "ha_close"]
    ].min(axis=1)

    out["ha_direction_raw"] = np.where(
        out["ha_close"] >= out["ha_open"],
        1,
        -1
    )

    return out


def _build_direction_runs(data):

    directions = data["ha_direction_raw"].astype(int).tolist()

    runs = []

    if not directions:
        return runs

    start = 0
    direction = directions[0]

    for i in range(1, len(directions)):

        if directions[i] != direction:

            runs.append({
                "start_idx": start,
                "end_idx": i - 1,
                "direction": direction
            })

            start = i
            direction = directions[i]

    runs.append({
        "start_idx": start,
        "end_idx": len(directions) - 1,
        "direction": direction
    })

    return runs


def _run_is_valid(data, run):

    start = run["start_idx"]
    end = run["end_idx"]

    candle_count = end - start + 1

    if candle_count < MIN_HA_LEG_CANDLES:
        return False

    segment = data.loc[start:end]

    atr_values = segment["atr"].dropna()

    if atr_values.empty:
        return False

    average_atr = float(atr_values.mean())

    if average_atr <= 0:
        return False

    movement = (
        float(segment["high"].max())
        - float(segment["low"].min())
    )

    return movement >= MIN_HA_LEG_ATR * average_atr


def get_ha_legs(m15):

    """
    Leg confirmation:

    1. At least 4 consecutive HA candles.
    2. Actual candle range >= 2 ATR.
    3. Short or weak runs are merged into an adjacent run.
    4. A single opposite candle cannot create a new leg.
    """

    data = add_heikin_ashi(
        m15.reset_index(drop=True)
    )

    if len(data) < MIN_HA_LEG_CANDLES * 2:
        data["ha_direction"] = data["ha_direction_raw"]
        return data, []

    runs = _build_direction_runs(data)

    # Repeatedly merge weak runs into neighboring runs.
    # This prevents short color changes from creating legs.
    changed = True

    while changed and len(runs) > 1:

        changed = False

        weak_index = None

        for i, run in enumerate(runs):

            if not _run_is_valid(data, run):

                weak_index = i
                break

        if weak_index is None:
            break

        i = weak_index

        if i == 0:
            target = 1

        elif i == len(runs) - 1:
            target = i - 1

        else:

            left_length = (
                runs[i - 1]["end_idx"]
                - runs[i - 1]["start_idx"] + 1
            )

            right_length = (
                runs[i + 1]["end_idx"]
                - runs[i + 1]["start_idx"] + 1
            )

            target = (
                i - 1
                if left_length >= right_length
                else i + 1
            )

        low = min(i, target)
        high = max(i, target)

        merged = {
            "start_idx": runs[low]["start_idx"],
            "end_idx": runs[high]["end_idx"],
            "direction": runs[target]["direction"]
        }

        runs[low:high + 1] = [merged]

        # Merge neighboring runs with identical direction.
        compact = []

        for run in runs:

            if (
                compact
                and compact[-1]["direction"] == run["direction"]
            ):

                compact[-1]["end_idx"] = run["end_idx"]

            else:
                compact.append(run.copy())

        runs = compact
        changed = True

    # Final leg list and smoothed direction array.
    directions = np.zeros(len(data), dtype=int)

    legs = []

    for run in runs:

        start = run["start_idx"]
        end = run["end_idx"]
        direction = run["direction"]

        directions[start:end + 1] = direction

        legs.append({
            "start_idx": start,
            "end_idx": end,
            "direction": direction
        })

    data["ha_direction"] = directions

    return data, legs


# ============================================================
# M15 SETUP
# ============================================================

def detect_m15_setup(m15):

    data, legs = get_ha_legs(m15)

    if len(legs) < 2:
        return None

    impulse = legs[-2]
    correction = legs[-1]

    if impulse["direction"] == correction["direction"]:
        return None

    impulse_data = data.loc[
        impulse["start_idx"]:impulse["end_idx"]
    ]

    correction_data = data.loc[
        correction["start_idx"]:correction["end_idx"]
    ]

    if impulse_data.empty or correction_data.empty:
        return None

    impulse_atr_values = impulse_data["atr"].dropna()

    if impulse_atr_values.empty:
        return None

    impulse_atr = float(impulse_atr_values.mean())

    if impulse_atr <= 0:
        return None

    correction_atr_values = correction_data["atr"].dropna()

    if correction_atr_values.empty:
        return None

    correction_atr = float(correction_atr_values.mean())

    if correction_atr <= 0:
        return None

    # --------------------------------------------------------
    # BUY SETUP
    # --------------------------------------------------------

    if (
        impulse["direction"] == 1
        and correction["direction"] == -1
    ):

        a_idx = int(impulse_data["low"].idxmin())
        b_idx = int(impulse_data["high"].idxmax())
        c_idx = int(correction_data["low"].idxmin())

        a = float(data.loc[a_idx, "low"])
        b = float(data.loc[b_idx, "high"])
        c = float(data.loc[c_idx, "low"])

        impulse_range = b - a
        correction_range = b - c

        if impulse_range <= 0:
            return None

        if impulse_range / impulse_atr < MIN_HA_LEG_ATR:
            return None

        if correction_range <= 0:
            return None

        retracement = correction_range / impulse_range

        correction_movement_atr = (
            correction_range / correction_atr
        )

        if correction_movement_atr < MIN_HA_LEG_ATR:
            return None

        # Trigger: 86.4% retracement of the original impulse.
        trigger_price = (
            b - M15_RETRACE_TRIGGER * impulse_range
        )

        # TP: 86.4% upward retracement of correction.
        tp = (
            c + M15_TP_RETRACE * (b - c)
        )

        age = len(data) - 1 - c_idx

        ready = (
            retracement >= M15_RETRACE_TRIGGER
            and retracement < 1.0
            and age <= 80
        )

        invalid = retracement >= 1.0

        return {
            "side": "BUY",
            "a": a,
            "b": b,
            "c": c,
            "tp": tp,
            "trigger_price": trigger_price,
            "correction_pct": retracement * 100.0,
            "a_idx": a_idx,
            "b_idx": b_idx,
            "c_idx": c_idx,
            "impulse_start_idx": impulse["start_idx"],
            "impulse_end_idx": impulse["end_idx"],
            "correction_start_idx": correction["start_idx"],
            "correction_end_idx": correction["end_idx"],
            "a_time": data.loc[a_idx, "time"],
            "b_time": data.loc[b_idx, "time"],
            "c_time": data.loc[c_idx, "time"],
            "age": age,
            "ready": ready,
            "invalid": invalid,
            "key": (
                f"BUY|"
                f"{data.loc[impulse['start_idx'], 'time'].isoformat()}|"
                f"{data.loc[impulse['end_idx'], 'time'].isoformat()}|"
                f"{data.loc[correction['end_idx'], 'time'].isoformat()}"
            ),
            "data": data,
            "legs": legs
        }

    # --------------------------------------------------------
    # SELL SETUP
    # --------------------------------------------------------

    if (
        impulse["direction"] == -1
        and correction["direction"] == 1
    ):

        a_idx = int(impulse_data["high"].idxmax())
        b_idx = int(impulse_data["low"].idxmin())
        c_idx = int(correction_data["high"].idxmax())

        a = float(data.loc[a_idx, "high"])
        b = float(data.loc[b_idx, "low"])
        c = float(data.loc[c_idx, "high"])

        impulse_range = a - b
        correction_range = c - b

        if impulse_range <= 0:
            return None

        if impulse_range / impulse_atr < MIN_HA_LEG_ATR:
            return None

        if correction_range <= 0:
            return None

        retracement = correction_range / impulse_range

        correction_movement_atr = (
            correction_range / correction_atr
        )

        if correction_movement_atr < MIN_HA_LEG_ATR:
            return None

        # Trigger: 86.4% retracement of the original impulse.
        trigger_price = (
            b + M15_RETRACE_TRIGGER * impulse_range
        )

        # TP: 86.4% downward retracement of correction.
        tp = (
            c - M15_TP_RETRACE * (c - b)
        )

        age = len(data) - 1 - c_idx

        ready = (
            retracement >= M15_RETRACE_TRIGGER
            and retracement < 1.0
            and age <= 80
        )

        invalid = retracement >= 1.0

        return {
            "side": "SELL",
            "a": a,
            "b": b,
            "c": c,
            "tp": tp,
            "trigger_price": trigger_price,
            "correction_pct": retracement * 100.0,
            "a_idx": a_idx,
            "b_idx": b_idx,
            "c_idx": c_idx,
            "impulse_start_idx": impulse["start_idx"],
            "impulse_end_idx": impulse["end_idx"],
            "correction_start_idx": correction["start_idx"],
            "correction_end_idx": correction["end_idx"],
            "a_time": data.loc[a_idx, "time"],
            "b_time": data.loc[b_idx, "time"],
            "c_time": data.loc[c_idx, "time"],
            "age": age,
            "ready": ready,
            "invalid": invalid,
            "key": (
                f"SELL|"
                f"{data.loc[impulse['start_idx'], 'time'].isoformat()}|"
                f"{data.loc[impulse['end_idx'], 'time'].isoformat()}|"
                f"{data.loc[correction['end_idx'], 'time'].isoformat()}"
            ),
            "data": data,
            "legs": legs
        }

    return None


# ============================================================
# M1 POSITIVE HOOK - NO PIVOTS
# ============================================================

def detect_one_positive_hook(df, start_idx):

    """
    Positive hook: S -> H -> P

    S = starting low
    H = highest high during upward movement
    P = lowest low during correction

    No CLOSED candle may close below S.
    Wicks below S are allowed.
    """

    start_idx = int(start_idx)

    if start_idx < 0 or start_idx >= len(df) - 2:
        return None

    start_price = float(df.loc[start_idx, "low"])

    high_idx = None
    high_price = -float("inf")

    pullback_started = False

    pullback_idx = None
    pullback_price = float("inf")

    previous_close = float(
        df.loc[start_idx, "close"]
    )

    for i in range(start_idx + 1, len(df)):

        row = df.loc[i]

        close = float(row["close"])
        high = float(row["high"])
        low = float(row["low"])

        if close < start_price:
            return None

        if not pullback_started:

            if high > high_price:

                high_price = high
                high_idx = i

            if close < previous_close:

                if (
                    high_idx is None
                    or high_price <= start_price
                ):
                    return None

                pullback_started = True

                pullback_idx = i
                pullback_price = low

        else:

            if low < pullback_price:

                pullback_price = low
                pullback_idx = i

            if close > previous_close:

                if pullback_price >= high_price:
                    return None

                return {
                    "s_idx": start_idx,
                    "h_idx": high_idx,
                    "p_idx": pullback_idx,
                    "s": start_price,
                    "h": high_price,
                    "p": pullback_price
                }

        previous_close = close

    return None


# ============================================================
# M1 NEGATIVE HOOK - NO PIVOTS
# ============================================================

def detect_one_negative_hook(df, start_idx):

    """
    Negative hook: S -> L -> P

    S = starting high
    L = lowest low during downward movement
    P = highest high during correction

    No CLOSED candle may close above S.
    Wicks above S are allowed.
    """

    start_idx = int(start_idx)

    if start_idx < 0 or start_idx >= len(df) - 2:
        return None

    start_price = float(df.loc[start_idx, "high"])

    low_idx = None
    low_price = float("inf")

    correction_started = False

    correction_idx = None
    correction_price = -float("inf")

    previous_close = float(
        df.loc[start_idx, "close"]
    )

    for i in range(start_idx + 1, len(df)):

        row = df.loc[i]

        close = float(row["close"])
        high = float(row["high"])
        low = float(row["low"])

        if close > start_price:
            return None

        if not correction_started:

            if low < low_price:

                low_price = low
                low_idx = i

            if close > previous_close:

                if (
                    low_idx is None
                    or low_price >= start_price
                ):
                    return None

                correction_started = True

                correction_idx = i
                correction_price = high

        else:

            if high > correction_price:

                correction_price = high
                correction_idx = i

            if close < previous_close:

                if correction_price <= low_price:
                    return None

                return {
                    "s_idx": start_idx,
                    "l_idx": low_idx,
                    "p_idx": correction_idx,
                    "s": start_price,
                    "l": low_price,
                    "p": correction_price
                }

        previous_close = close

    return None


# ============================================================
# M1 DOUBLE HOOK
# ============================================================

def detect_double_hook(m1, setup):

    """
    BUY:
        Hook 1: S1 -> H1 -> P1
        Hook 2: S2=P1 -> H2 -> P2
        Breakout above max(H1,H2)

    SELL:
        Hook 1: S1 -> L1 -> P1
        Hook 2: S2=P1 -> L2 -> P2
        Breakout below min(L1,L2)
    """

    if not setup or not setup.get("ready"):
        return None

    df = m1.reset_index(drop=True).copy()

    side = setup["side"]

    correction_time = pd.Timestamp(
        setup["c_time"]
    )

    eligible = [
        i
        for i in range(len(df) - 2)
        if pd.Timestamp(df.loc[i, "time"]) >= correction_time
    ]

    if not eligible:
        return None

    candidates = []

    # BUY
    if side == "BUY":

        for s1 in eligible:

            first = detect_one_positive_hook(
                df,
                s1
            )

            if first is None:
                continue

            p1 = first["p_idx"]

            second = detect_one_positive_hook(
                df,
                p1
            )

            if second is None:
                continue

            h1 = first["h_idx"]
            h2 = second["h_idx"]
            p2 = second["p_idx"]

            breakout_level = max(
                first["h"],
                second["h"]
            )

            candidates.append({

                "side": "BUY",

                "s1_idx": first["s_idx"],
                "h1_idx": h1,
                "p1_idx": p1,

                "s2_idx": p1,
                "h2_idx": h2,
                "p2_idx": p2,

                "s1": first["s"],
                "h1": first["h"],
                "s2": second["s"],
                "h2": second["h"],
                "p2": second["p"],

                "breakout_level": breakout_level,

                "hook1_time": df.loc[h1, "time"],
                "hook2_time": df.loc[h2, "time"],
                "p2_time": df.loc[p2, "time"]
            })

    # SELL
    elif side == "SELL":

        for s1 in eligible:

            first = detect_one_negative_hook(
                df,
                s1
            )

            if first is None:
                continue

            p1 = first["p_idx"]

            second = detect_one_negative_hook(
                df,
                p1
            )

            if second is None:
                continue

            l1 = first["l_idx"]
            l2 = second["l_idx"]
            p2 = second["p_idx"]

            breakout_level = min(
                first["l"],
                second["l"]
            )

            candidates.append({

                "side": "SELL",

                "s1_idx": first["s_idx"],
                "l1_idx": l1,
                "p1_idx": p1,

                "s2_idx": p1,
                "l2_idx": l2,
                "p2_idx": p2,

                "s1": first["s"],
                "l1": first["l"],
                "s2": second["s"],
                "l2": second["l"],
                "p2": second["p"],

                "breakout_level": breakout_level,

                "hook1_time": df.loc[l1, "time"],
                "hook2_time": df.loc[l2, "time"],
                "p2_time": df.loc[p2, "time"]
            })

    if not candidates:
        return None

    hook = max(
        candidates,
        key=lambda x: x["p2_idx"]
    )

    now = pd.Timestamp.now(tz="UTC")

    cutoff = now - pd.Timedelta(
        minutes=SIGNAL_LOOKBACK_MINUTES
    )

    # BREAKOUT CONFIRMATION
    for i in range(hook["p2_idx"] + 1, len(df)):

        candle = df.loc[i]

        candle_time = pd.Timestamp(
            candle["time"]
        )

        if candle_time < cutoff:
            continue

        entry = float(candle["close"])

        sl = float(hook["s2"])
        tp = float(setup["tp"])

        if side == "BUY":

            if entry <= hook["breakout_level"]:
                continue

            if not (sl < entry < tp):
                continue

            risk = entry - sl
            reward = tp - entry

        else:

            if entry >= hook["breakout_level"]:
                continue

            if not (tp < entry < sl):
                continue

            risk = sl - entry
            reward = entry - tp

        if risk <= 0 or reward <= 0:
            continue

        rr = reward / risk

        if rr < MIN_RR:
            continue

        return {
            **hook,
            "entry": entry,
            "sl": sl,
            "tp": tp,
            "rr": rr,
            "signal_time": candle["time"],
            "signal_idx": i,
            "setup_key": setup["key"],
            "status": side
        }

    return {
        **hook,
        "status": "WAIT_BREAKOUT",
        "sl": float(hook["s2"]),
        "tp": float(setup["tp"])
    }


# ============================================================
# PAPER TRADE MANAGEMENT
# ============================================================

def close_trade(
    con,
    trade_id,
    exit_time,
    exit_price,
    result
):

    row = con.execute(
        """
        SELECT entry, quantity, side
        FROM trades
        WHERE id=?
        """,
        (trade_id,)
    ).fetchone()

    if not row:
        return

    entry = float(row[0])
    quantity = float(row[1])
    side = row[2]

    direction = 1.0 if side == "BUY" else -1.0

    pnl = (
        (float(exit_price) - entry)
        * quantity
        * direction
    )

    pnl_pct = (
        direction
        * (float(exit_price) - entry)
        / entry
        * 100.0
        if entry else 0.0
    )

    con.execute(
        """
        UPDATE trades
        SET status='CLOSED',
            exit_time=?,
            exit_price=?,
            pnl=?,
            pnl_pct=?,
            result=?
        WHERE id=?
        """,
        (
            str(exit_time),
            float(exit_price),
            pnl,
            pnl_pct,
            result,
            trade_id
        )
    )

    con.commit()


def manage_open_trade(con, symbol, m1):

    trade = get_open_trade(con, symbol)

    if not trade:
        return None

    (
        trade_id,
        setup_key,
        signal_time,
        entry,
        sl,
        tp,
        quantity,
        side
    ) = trade

    entry = float(entry)
    sl = float(sl)
    tp = float(tp)
    quantity = float(quantity)

    direction = 1.0 if side == "BUY" else -1.0

    after = m1[
        m1["time"] > pd.Timestamp(signal_time)
    ]

    exit_info = None

    for _, candle in after.iterrows():

        high = float(candle["high"])
        low = float(candle["low"])

        if side == "BUY":

            hit_sl = low <= sl
            hit_tp = high >= tp

        else:

            hit_sl = high >= sl
            hit_tp = low <= tp

        # Conservative assumption if both are hit in one candle.
        if hit_sl:

            close_trade(
                con,
                trade_id,
                candle["time"],
                sl,
                "LOSS"
            )

            exit_info = ("LOSS", sl)
            break

        if hit_tp:

            close_trade(
                con,
                trade_id,
                candle["time"],
                tp,
                "WIN"
            )

            exit_info = ("WIN", tp)
            break

    if exit_info:

        return {
            "closed": True,
            "result": exit_info[0],
            "exit": exit_info[1],
            "side": side
        }

    last_price = float(
        m1.iloc[-1]["close"]
    )

    floating_pnl = (
        (last_price - entry)
        * quantity
        * direction
    )

    floating_pct = (
        direction
        * (last_price - entry)
        / entry
        * 100.0
    )

    if side == "BUY":

        rr = (
            (tp - last_price) / (last_price - sl)
            if last_price > sl else 0.0
        )

    else:

        rr = (
            (last_price - tp) / (sl - last_price)
            if last_price < sl else 0.0
        )

    return {
        "closed": False,
        "side": side,
        "entry": entry,
        "sl": sl,
        "tp": tp,
        "last": last_price,
        "floating_pnl": floating_pnl,
        "floating_pct": floating_pct,
        "rr": rr
    }


def open_paper_trade(con, symbol, signal):

    con.execute(
        """
        INSERT INTO trades
        (
            symbol,
            setup_key,
            signal_time,
            entry,
            stop_loss,
            take_profit,
            quantity,
            status,
            side
        )
        VALUES(?,?,?,?,?,?,?,'OPEN',?)
        """,
        (
            symbol,
            signal["setup_key"],
            signal["signal_time"].isoformat(),
            signal["entry"],
            signal["sl"],
            signal["tp"],
            PAPER_QUANTITY,
            signal["side"]
        )
    )

    con.commit()


def performance_stats(con, symbol):

    rows = con.execute(
        """
        SELECT result, pnl, pnl_pct
        FROM trades
        WHERE symbol=? AND status='CLOSED'
        """,
        (symbol,)
    ).fetchall()

    wins = sum(
        1 for row in rows
        if row[0] == "WIN"
    )

    losses = sum(
        1 for row in rows
        if row[0] == "LOSS"
    )

    total = wins + losses

    net_pnl = sum(
        float(row[1] or 0)
        for row in rows
    )

    win_rate = (
        wins / total * 100.0
        if total else 0.0
    )

    return {
        "trades": total,
        "wins": wins,
        "losses": losses,
        "win_rate": win_rate,
        "net_pnl": net_pnl
    }


# ============================================================
# CHART HELPERS
# ============================================================

def draw_candles(ax, df, colors=None, width=0.96):

    """
    Normal Japanese candles.
    Uses actual OHLC, not Heikin Ashi values.
    Candles are drawn at consecutive x positions.
    """

    for i, (_, row) in enumerate(df.iterrows()):

        o = float(row["open"])
        h = float(row["high"])
        l = float(row["low"])
        c = float(row["close"])

        if colors is not None:
            color = colors[i]
        else:
            color = (
                "#16a34a"
                if c >= o
                else "#dc2626"
            )

        # Wick
        ax.vlines(
            i,
            l,
            h,
            color=color,
            linewidth=1.35,
            zorder=2
        )

        # Body
        body_bottom = min(o, c)
        body_height = abs(c - o)

        # Keep doji bodies visible without distorting price range.
        minimum_body = max(
            (h - l) * 0.018,
            abs(o) * 0.000002,
            1e-10
        )

        body_height = max(
            body_height,
            minimum_body
        )

        rect = Rectangle(
            (i - width / 2, body_bottom),
            width,
            body_height,
            facecolor=color,
            edgecolor=color,
            linewidth=0.65,
            alpha=0.98,
            zorder=3
        )

        ax.add_patch(rect)


def finish_chart(ax, fig, df, title, max_ticks=8):

    if len(df) == 0:
        return

    tick_count = min(max_ticks, len(df))

    ticks = np.unique(
        np.linspace(
            0,
            len(df) - 1,
            tick_count,
            dtype=int
        )
    )

    labels = [
        pd.Timestamp(df.loc[i, "time"]).strftime("%m-%d %H:%M")
        for i in ticks
    ]

    ax.set_xticks(ticks)
    ax.set_xticklabels(
        labels,
        rotation=0,
        ha="center",
        fontsize=9
    )

    ax.set_title(
        title,
        fontsize=18,
        fontweight="bold",
        pad=16
    )

    ax.set_ylabel(
        "Price",
        fontsize=11
    )

    ax.grid(
        True,
        color="#94a3b8",
        alpha=0.20,
        linewidth=0.7
    )

    ax.tick_params(
        axis="y",
        labelsize=10
    )

    ax.tick_params(
        axis="x",
        labelsize=9
    )

    handles, labels = ax.get_legend_handles_labels()

    if handles:
        ax.legend(
            loc="upper left",
            fontsize=9,
            framealpha=0.95,
            ncol=2
        )

    fig.tight_layout(pad=1.8)


# ============================================================
# M15 CHART
# ONLY MAIN LEG + CORRECTION
# ============================================================

def make_m15_chart(symbol, m15, setup=None):

    full_df, legs = get_ha_legs(
        m15.reset_index(drop=True)
    )

    if full_df.empty or len(legs) < 2:
        return None

    # Use the active setup's two legs if available.
    if setup:

        start_idx = setup["impulse_start_idx"]
        end_idx = setup["correction_end_idx"]

    else:

        main_leg = legs[-2]
        correction_leg = legs[-1]

        start_idx = main_leg["start_idx"]
        end_idx = correction_leg["end_idx"]

    df = full_df.iloc[
        start_idx:end_idx + 1
    ].reset_index(drop=True)

    if df.empty:
        return None

    colors = [
        "#16a34a" if int(x) == 1 else "#dc2626"
        for x in df["ha_direction"]
    ]

    fig, ax = plt.subplots(
        figsize=(21, 12),
        dpi=200
    )

    fig.patch.set_facecolor("white")
    ax.set_facecolor("#fbfcfe")

    draw_candles(
        ax,
        df,
        colors=colors,
        width=0.90
    )

    if setup:

        local_a = setup["a_idx"] - start_idx
        local_b = setup["b_idx"] - start_idx
        local_c = setup["c_idx"] - start_idx

        # A, B and C markers.
        markers = [
            ("A", local_a, setup["a"], "#64748b"),
            ("B", local_b, setup["b"], "#0f766e"),
            ("C", local_c, setup["c"], "#a16207")
        ]

        for label, x, price, color in markers:

            if 0 <= x < len(df):

                ax.scatter(
                    [x],
                    [price],
                    s=115,
                    color=color,
                    edgecolors="white",
                    linewidths=1.5,
                    zorder=7
                )

                ax.annotate(
                    label,
                    (x, price),
                    xytext=(0, 15),
                    textcoords="offset points",
                    ha="center",
                    fontsize=13,
                    fontweight="bold",
                    color=color,
                    bbox={
                        "boxstyle": "round,pad=0.3",
                        "fc": "white",
                        "ec": color,
                        "alpha": 0.97
                    },
                    zorder=8
                )

        # Boundary between impulse and correction.
        boundary = (
            setup["impulse_end_idx"]
            - start_idx
            + 0.5
        )

        ax.axvline(
            boundary,
            color="#334155",
            linestyle="--",
            linewidth=1.7,
            alpha=0.85,
            label="Impulse / Correction"
        )

        # A-B-C structure line.
        ax.plot(
            [local_a, local_b, local_c],
            [setup["a"], setup["b"], setup["c"]],
            color="#475569",
            linewidth=1.5,
            linestyle=":",
            alpha=0.85,
            zorder=5
        )

        # 86.4% impulse retracement trigger.
        ax.axhline(
            setup["trigger_price"],
            color="#ea580c",
            linestyle="-.",
            linewidth=1.8,
            label=(
                f"86.4% impulse level: "
                f"{setup['trigger_price']:.4f}"
            )
        )

        # Correction TP is a separate level.
        ax.axhline(
            setup["tp"],
            color="#2563eb",
            linestyle="--",
            linewidth=1.8,
            label=f"Correction TP: {setup['tp']:.4f}"
        )

        status = (
            "READY"
            if setup["ready"]
            else "INVALID"
            if setup["invalid"]
            else "WAITING"
        )

        title = (
            f"NDS M15 | {symbol} | {setup['side']} | "
            f"Correction {setup['correction_pct']:.1f}% | {status}"
        )

    else:

        main_leg = legs[-2]

        boundary = (
            main_leg["end_idx"]
            - start_idx
            + 0.5
        )

        ax.axvline(
            boundary,
            color="#334155",
            linestyle="--",
            linewidth=1.7,
            alpha=0.85,
            label="Impulse / Correction"
        )

        title = f"NDS M15 | {symbol} | LAST TWO VALID LEGS"

    # Focus only on the visible two-leg range.
    y_min = float(df["low"].min())
    y_max = float(df["high"].max())

    visible_levels = []

    if setup:

        visible_levels = [
            setup["a"],
            setup["b"],
            setup["c"],
            setup["trigger_price"],
            setup["tp"]
        ]

    # Include only nearby levels to avoid destroying zoom.
    base_span = max(
        y_max - y_min,
        abs(y_max) * 0.001
    )

    for level in visible_levels:

        if (
            y_min - base_span * 0.15
            <= level
            <= y_max + base_span * 0.15
        ):

            y_min = min(y_min, level)
            y_max = max(y_max, level)

    span = max(
        y_max - y_min,
        abs(y_max) * 0.001
    )

    ax.set_ylim(
        y_min - span * 0.10,
        y_max + span * 0.10
    )

    ax.set_xlim(
        -0.5,
        len(df) - 0.5
    )

    finish_chart(
        ax,
        fig,
        df,
        title,
        max_ticks=9
    )

    path = CHART_DIR / f"nds_{symbol.lower()}_m15.png"

    fig.savefig(
        path,
        dpi=200,
        bbox_inches="tight",
        facecolor="white"
    )

    plt.close(fig)

    return path


# ============================================================
# M1 CHART
# NORMAL CANDLES + DOUBLE HOOK ZOOM
# ============================================================

def make_m1_chart(
    symbol,
    m1,
    setup=None,
    hook=None,
    trade=None
):

    full = m1.reset_index(drop=True).copy()

    if full.empty:
        return None

    # --------------------------------------------------------
    # Select visible range around the double hook.
    # --------------------------------------------------------

    if hook:

        hook_start = int(hook["s1_idx"])

        hook_end = int(
            hook.get(
                "signal_idx",
                hook["p2_idx"]
            )
        )

        left = max(
            0,
            hook_start - M1_CHART_LEFT_PADDING
        )

        right = min(
            len(full),
            hook_end + M1_CHART_RIGHT_PADDING + 1
        )

        # Keep a useful chart width.
        if right - left < 45:

            right = min(
                len(full),
                left + 65
            )

    else:

        right = len(full)

        left = max(
            0,
            right - M1_CHART_CANDLES
        )

    df = full.iloc[
        left:right
    ].reset_index(drop=True)

    if df.empty:
        return None

    offset = left

    fig, ax = plt.subplots(
        figsize=(22, 13),
        dpi=210
    )

    fig.patch.set_facecolor("white")
    ax.set_facecolor("#fbfcfe")

    # IMPORTANT:
    # M1 uses normal Japanese candles from actual OHLC.
    draw_candles(
        ax,
        df,
        colors=None,
        width=0.96
    )

    # --------------------------------------------------------
    # Hook points
    # --------------------------------------------------------

    if hook:

        side = hook["side"]

        if side == "BUY":

            points = [
                ("S1", hook.get("s1"), hook.get("s1_idx"), "#0284c7"),
                ("H1", hook.get("h1"), hook.get("h1_idx"), "#d97706"),
                ("P1/S2", hook.get("s2"), hook.get("p1_idx"), "#64748b"),
                ("H2", hook.get("h2"), hook.get("h2_idx"), "#dc2626"),
                ("P2", hook.get("p2"), hook.get("p2_idx"), "#9333ea")
            ]

        else:

            points = [
                ("S1", hook.get("s1"), hook.get("s1_idx"), "#0284c7"),
                ("L1", hook.get("l1"), hook.get("l1_idx"), "#d97706"),
                ("P1/S2", hook.get("s2"), hook.get("p1_idx"), "#64748b"),
                ("L2", hook.get("l2"), hook.get("l2_idx"), "#dc2626"),
                ("P2", hook.get("p2"), hook.get("p2_idx"), "#9333ea")
            ]

        for number, (label, price, idx, color) in enumerate(points):

            if price is None or idx is None:
                continue

            x = int(idx) - offset

            if not (0 <= x < len(df)):
                continue

            ax.scatter(
                [x],
                [price],
                s=145,
                color=color,
                edgecolors="white",
                linewidths=1.7,
                zorder=8
            )

            # Alternate annotation position to prevent overlap.
            vertical_offset = (
                19 if number % 2 == 0
                else -25
            )

            ax.annotate(
                label,
                (x, price),
                xytext=(0, vertical_offset),
                textcoords="offset points",
                ha="center",
                va="center",
                fontsize=12,
                fontweight="bold",
                color=color,
                bbox={
                    "boxstyle": "round,pad=0.32",
                    "fc": "white",
                    "ec": color,
                    "alpha": 0.98
                },
                zorder=9
            )

        ax.axhline(
            hook["breakout_level"],
            color="#0891b2",
            linestyle="-.",
            linewidth=1.8,
            label=(
                f"Breakout: "
                f"{hook['breakout_level']:.4f}"
            )
        )

    # --------------------------------------------------------
    # M15 TP and trade levels
    # Only show levels near the visible price area.
    # --------------------------------------------------------

    visible_low = float(df["low"].min())
    visible_high = float(df["high"].max())

    visible_span = max(
        visible_high - visible_low,
        abs(visible_high) * 0.001
    )

    def add_nearby_level(price, label, color, linestyle="--"):

        if price is None:
            return

        price = float(price)

        if (
            visible_low - visible_span * 0.20
            <= price
            <= visible_high + visible_span * 0.20
        ):

            ax.axhline(
                price,
                color=color,
                linestyle=linestyle,
                linewidth=1.7,
                label=f"{label}: {price:.4f}"
            )

    if setup:

        add_nearby_level(
            setup["tp"],
            "M15 TP",
            "#2563eb"
        )

    if trade:

        add_nearby_level(
            trade.get("entry"),
            "ENTRY",
            "#0f766e"
        )

        add_nearby_level(
            trade.get("sl"),
            "SL",
            "#dc2626"
        )

        add_nearby_level(
            trade.get("tp"),
            "TP",
            "#2563eb"
        )

    # --------------------------------------------------------
    # Price scale
    # --------------------------------------------------------

    visible_low = float(df["low"].min())
    visible_high = float(df["high"].max())

    # Include hook prices in chart limits.
    if hook:

        hook_price_keys = (
            "s1", "h1", "l1",
            "s2", "h2", "l2", "p2"
        )

        for key in hook_price_keys:

            value = hook.get(key)

            if value is not None:

                visible_low = min(
                    visible_low,
                    float(value)
                )

                visible_high = max(
                    visible_high,
                    float(value)
                )

    span = max(
        visible_high - visible_low,
        abs(visible_high) * 0.001
    )

    ax.set_ylim(
        visible_low - span * 0.12,
        visible_high + span * 0.12
    )

    # No horizontal gaps between candles.
    ax.set_xlim(
        -0.5,
        len(df) - 0.5
    )

    title_side = (
        hook["side"]
        if hook
        else setup["side"] if setup
        else "WAITING"
    )

    title = (
        f"NDS DOUBLE HOOK | {symbol} | M1 | "
        f"{title_side} | NORMAL CANDLES"
    )

    finish_chart(
        ax,
        fig,
        df,
        title,
        max_ticks=10
    )

    path = CHART_DIR / f"nds_{symbol.lower()}_m1.png"

    fig.savefig(
        path,
        dpi=210,
        bbox_inches="tight",
        facecolor="white"
    )

    plt.close(fig)

    return path


# ============================================================
# TELEGRAM
# ============================================================

def telegram_send_message(text):

    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:

        log.warning(
            "Telegram secrets are not configured."
        )

        print(text)
        return

    url = (
        f"https://api.telegram.org/"
        f"bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    )

    response = requests.post(
        url,
        data={
            "chat_id": TELEGRAM_CHAT_ID,
            "text": text,
            "parse_mode": "HTML"
        },
        timeout=REQUEST_TIMEOUT
    )

    response.raise_for_status()


def telegram_send_photo(path, caption):

    if (
        not TELEGRAM_BOT_TOKEN
        or not TELEGRAM_CHAT_ID
        or not path
    ):
        return

    url = (
        f"https://api.telegram.org/"
        f"bot{TELEGRAM_BOT_TOKEN}/sendPhoto"
    )

    with open(path, "rb") as photo:

        response = requests.post(
            url,
            data={
                "chat_id": TELEGRAM_CHAT_ID,
                "caption": caption[:1000]
            },
            files={
                "photo": photo
            },
            timeout=REQUEST_TIMEOUT
        )

    response.raise_for_status()


def fmt_price(value):

    return f"{float(value):,.4f}"


# ============================================================
# ANALYSIS
# ============================================================

def analyze_symbol(con, name, market):

    m1, m15 = fetch_market_data(market)

    last_price = float(
        m1.iloc[-1]["close"]
    )

    setup = detect_m15_setup(m15)

    open_trade = get_open_trade(
        con,
        name
    )

    trade_status = None
    hook = None
    signal_text = ""

    # --------------------------------------------------------
    # MANAGE EXISTING TRADE
    # --------------------------------------------------------

    if open_trade:

        trade_status = manage_open_trade(
            con,
            name,
            m1
        )

        if trade_status:

            if trade_status["closed"]:

                signal_text = (
                    f"TRADE CLOSED: "
                    f"{trade_status['side']} "
                    f"{trade_status['result']} "
                    f"@ {fmt_price(trade_status['exit'])}"
                )

            else:

                signal_text = (
                    f"OPEN {trade_status['side']} | "
                    f"Entry {fmt_price(trade_status['entry'])} | "
                    f"SL {fmt_price(trade_status['sl'])} | "
                    f"TP {fmt_price(trade_status['tp'])} | "
                    f"Floating {trade_status['floating_pct']:+.2f}%"
                )

    # --------------------------------------------------------
    # FIND M15 SETUP AND M1 HOOKS
    # --------------------------------------------------------

    if setup and setup["ready"]:

        hook = detect_double_hook(
            m1,
            setup
        )

        if (
            hook
            and hook["status"] in ("BUY", "SELL")
            and not get_open_trade(con, name)
        ):

            last_key = get_last_signal_key(
                con,
                name
            )

            signal_key = (
                f"{setup['key']}|"
                f"{hook['side']}|"
                f"{hook['signal_time'].isoformat()}"
            )

            if signal_key != last_key:

                open_paper_trade(
                    con,
                    name,
                    hook
                )

                set_last_signal_key(
                    con,
                    name,
                    signal_key
                )

                side = hook["side"]

                emoji = (
                    "🟢" if side == "BUY"
                    else "🔴"
                )

                signal_text = (
                    f"{emoji} <b>{side} SIGNAL</b>\n"
                    f"Entry: {fmt_price(hook['entry'])}\n"
                    f"SL: {fmt_price(hook['sl'])}\n"
                    f"TP: {fmt_price(hook['tp'])}\n"
                    f"RR: {hook['rr']:.2f}\n"
                    f"Signal time: {hook['signal_time']}"
                )

                trade_status = {
                    "closed": False,
                    "side": side,
                    "entry": hook["entry"],
                    "sl": hook["sl"],
                    "tp": hook["tp"],
                    "last": last_price,
                    "floating_pnl": 0.0,
                    "floating_pct": 0.0,
                    "rr": hook["rr"]
                }

    # --------------------------------------------------------
    # PERFORMANCE
    # --------------------------------------------------------

    stats = performance_stats(
        con,
        name
    )

    current_open = get_open_trade(
        con,
        name
    )

    # --------------------------------------------------------
    # M15 REPORT
    # --------------------------------------------------------

    if setup:

        if setup["invalid"]:
            setup_status = "INVALID: correction exceeded 100%"

        elif setup["ready"]:
            setup_status = "READY"

        elif setup["age"] > 80:
            setup_status = "STALE"

        else:
            setup_status = "WAITING FOR 86.4%"

        m15_text = (
            f"M15 setup: <b>{setup_status} {setup['side']}</b>\n"
            f"A: {fmt_price(setup['a'])}\n"
            f"B: {fmt_price(setup['b'])}\n"
            f"C: {fmt_price(setup['c'])}\n"
            f"Correction: {setup['correction_pct']:.2f}%\n"
            f"86.4% impulse level: "
            f"{fmt_price(setup['trigger_price'])}\n"
            f"Correction TP: {fmt_price(setup['tp'])}"
        )

    else:

        m15_text = (
            "M15 setup: <b>NO VALID TWO-LEG STRUCTURE</b>"
        )

    # --------------------------------------------------------
    # M1 REPORT
    # --------------------------------------------------------

    if hook:

        if hook["status"] == "BUY":

            m1_text = (
                "M1: <b>BUY BREAKOUT CONFIRMED</b>\n"
                f"H1: {fmt_price(hook['h1'])}\n"
                f"H2: {fmt_price(hook['h2'])}\n"
                f"Breakout above: "
                f"{fmt_price(hook['breakout_level'])}\n"
                f"S2 / SL: {fmt_price(hook['s2'])}"
            )

        elif hook["status"] == "SELL":

            m1_text = (
                "M1: <b>SELL BREAKOUT CONFIRMED</b>\n"
                f"L1: {fmt_price(hook['l1'])}\n"
                f"L2: {fmt_price(hook['l2'])}\n"
                f"Breakout below: "
                f"{fmt_price(hook['breakout_level'])}\n"
                f"S2 / SL: {fmt_price(hook['s2'])}"
            )

        else:

            if hook["side"] == "BUY":

                m1_text = (
                    "M1: <b>WAITING FOR BUY BREAKOUT</b>\n"
                    f"H1: {fmt_price(hook['h1'])}\n"
                    f"H2: {fmt_price(hook['h2'])}\n"
                    f"Breakout above: "
                    f"{fmt_price(hook['breakout_level'])}\n"
                    f"S2 / SL: {fmt_price(hook['s2'])}"
                )

            else:

                m1_text = (
                    "M1: <b>WAITING FOR SELL BREAKOUT</b>\n"
                    f"L1: {fmt_price(hook['l1'])}\n"
                    f"L2: {fmt_price(hook['l2'])}\n"
                    f"Breakout below: "
                    f"{fmt_price(hook['breakout_level'])}\n"
                    f"S2 / SL: {fmt_price(hook['s2'])}"
                )

    elif setup and setup["ready"]:

        m1_text = (
            "M1: Waiting for two consecutive valid hooks."
        )

    elif setup:

        m1_text = (
            "M1: Waiting until M15 correction reaches 86.4%."
        )

    else:

        m1_text = (
            "M1: Waiting for a valid M15 structure."
        )

    # --------------------------------------------------------
    # OPEN TRADE REPORT
    # --------------------------------------------------------

    if current_open:

        (
            trade_id,
            setup_key,
            signal_time,
            entry,
            sl,
            tp,
            qty,
            side
        ) = current_open

        direction = (
            1.0 if side == "BUY"
            else -1.0
        )

        floating_pct = (
            direction
            * (last_price - float(entry))
            / float(entry)
            * 100.0
        )

        floating_pnl = (
            direction
            * (last_price - float(entry))
            * float(qty)
        )

        open_text = (
            f"Open paper trade: <b>{side}</b>\n"
            f"Entry: {fmt_price(entry)}\n"
            f"SL: {fmt_price(sl)}\n"
            f"TP: {fmt_price(tp)}\n"
            f"Last: {fmt_price(last_price)}\n"
            f"Floating PnL: "
            f"{floating_pnl:+.4f} "
            f"({floating_pct:+.2f}%)"
        )

    else:

        open_text = (
            "Open paper trade: none"
        )

    # --------------------------------------------------------
    # FINAL REPORT
    # --------------------------------------------------------

    report = (
        f"📊 <b>NDS DOUBLE HOOK MTF | {name}</b>\n"
        f"Market: {market['symbol']}\n"
        f"Last price: {fmt_price(last_price)}\n\n"
        f"{m15_text}\n\n"
        f"{m1_text}\n\n"
        f"{open_text}\n\n"
        f"<b>Performance (closed trades)</b>\n"
        f"Trades: {stats['trades']} | "
        f"Wins: {stats['wins']} | "
        f"Losses: {stats['losses']}\n"
        f"Win rate: {stats['win_rate']:.2f}%\n"
        f"Net PnL: {stats['net_pnl']:+.4f}\n\n"
        f"<i>Paper trading only. No live orders.</i>"
    )

    # --------------------------------------------------------
    # CHARTS
    # --------------------------------------------------------

    chart_trade = None

    if current_open:

        chart_trade = {
            "entry": float(current_open[3]),
            "sl": float(current_open[4]),
            "tp": float(current_open[5])
        }

    elif hook and hook["status"] in ("BUY", "SELL"):

        chart_trade = {
            "entry": hook["entry"],
            "sl": hook["sl"],
            "tp": hook["tp"]
        }

    m15_chart = make_m15_chart(
        name,
        m15,
        setup
    )

    m1_chart = make_m1_chart(
        name,
        m1,
        setup,
        hook,
        chart_trade
    )

    return (
        report,
        m15_chart,
        m1_chart,
        signal_text
    )


# ============================================================
# MAIN
# ============================================================

def main():

    con = db_connect()

    reports = []

    for name, market in MARKETS.items():

        try:

            result = analyze_symbol(
                con,
                name,
                market
            )

            reports.append(
                (name, *result)
            )

            log.info(
                "Analysis completed for %s",
                name
            )

        except Exception as exc:

            log.exception(
                "Analysis failed for %s",
                name
            )

            reports.append(
                (
                    name,
                    f"⚠️ <b>NDS ERROR | {name}</b>\n"
                    f"{str(exc)[:800]}",
                    None,
                    None,
                    ""
                )
            )

    # SEND REPORTS AND FOUR CHARTS
    for (
        name,
        report,
        m15_chart,
        m1_chart,
        signal_text
    ) in reports:

        telegram_send_message(report)

        if m15_chart:

            telegram_send_photo(
                m15_chart,
                f"NDS {name} | M15 Main Leg + Correction"
            )

        if m1_chart:

            telegram_send_photo(
                m1_chart,
                f"NDS {name} | M1 Double Hook - Normal Candles"
            )

        if signal_text:

            log.info(
                "%s",
                signal_text
            )

    con.close()


if __name__ == "__main__":

    main()
