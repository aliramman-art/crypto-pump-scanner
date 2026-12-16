
#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
NDS DOUBLE HOOK MTF
===================

M15:
    Heikin Ashi determines impulse and correction legs.
    Actual OHLC prices are used for all trading levels.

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

MIN_BULL_LEG_ATR = 2.0
MIN_BEAR_CORRECTION_ATR = 0.8

M15_RETRACE_TRIGGER = 0.864
M15_TP_RETRACE = 0.864

M1_HISTORY = 700
M15_HISTORY = 700

CHART_CANDLES = 120

PAPER_QUANTITY = 1.0

MIN_RR = float(os.getenv("MIN_RR", "0"))

SIGNAL_LOOKBACK_MINUTES = 10

REQUEST_TIMEOUT = 25

USER_AGENT = "NDS-Double-Hook-MTF/2.0"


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

    # Migration for existing databases.
    columns = {
        row[1]
        for row in con.execute("PRAGMA table_info(trades)").fetchall()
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

    # Ignore the still-forming candle.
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

    out = df.copy()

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

    # Green = bullish, red = bearish.
    out["ha_direction"] = np.where(
        out["ha_close"] >= out["ha_open"],
        1,
        -1
    )

    return out


def get_ha_legs(m15):

    data = add_heikin_ashi(
        m15.reset_index(drop=True)
    )

    if len(data) < 3:
        return data, []

    legs = []

    start = 0
    direction = int(data.loc[0, "ha_direction"])

    for i in range(1, len(data)):

        current_direction = int(
            data.loc[i, "ha_direction"]
        )

        if current_direction != direction:

            legs.append({
                "start_idx": start,
                "end_idx": i - 1,
                "direction": direction
            })

            start = i
            direction = current_direction

    legs.append({
        "start_idx": start,
        "end_idx": len(data) - 1,
        "direction": direction
    })

    return data, legs


# ============================================================
# M15 SETUP
# ============================================================

def detect_m15_setup(m15):

    data, legs = get_ha_legs(m15)

    if len(legs) < 2:
        return None

    # Only the last two completed-color legs are considered.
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

    impulse_atr = data.loc[
        impulse["start_idx"], "atr"
    ] if "atr" in data.columns else np.nan

    if pd.isna(impulse_atr):

        data = add_atr(data)

        impulse_atr = data.loc[
            impulse["start_idx"], "atr"
        ]

    if pd.isna(impulse_atr) or float(impulse_atr) <= 0:
        return None

    # --------------------------------------------------------
    # BUY SETUP
    # --------------------------------------------------------

    if (
        impulse["direction"] == 1
        and correction["direction"] == -1
    ):

        a = float(impulse_data["low"].min())
        b = float(impulse_data["high"].max())
        c = float(correction_data["low"].min())

        bull_range = b - a
        correction_range = b - c

        if bull_range <= 0:
            return None

        if bull_range / float(impulse_atr) < MIN_BULL_LEG_ATR:
            return None

        retracement = correction_range / bull_range

        if not (
            M15_RETRACE_TRIGGER <= retracement < 1.0
        ):
            return None

        correction_atr = data.loc[
            correction["start_idx"], "atr"
        ]

        if pd.isna(correction_atr) or float(correction_atr) <= 0:
            return None

        if (
            correction_range / float(correction_atr)
            < MIN_BEAR_CORRECTION_ATR
        ):
            return None

        tp = c + M15_TP_RETRACE * (b - c)

        c_idx = correction["end_idx"]

        age = len(data) - 1 - c_idx

        if age > 80:
            return None

        return {
            "side": "BUY",
            "a": a,
            "b": b,
            "c": c,
            "tp": tp,
            "correction_pct": retracement * 100.0,
            "a_idx": impulse["start_idx"],
            "b_idx": impulse["end_idx"],
            "c_idx": c_idx,
            "a_time": data.loc[impulse["start_idx"], "time"],
            "b_time": data.loc[impulse["end_idx"], "time"],
            "c_time": data.loc[c_idx, "time"],
            "key": (
                f"BUY|"
                f"{data.loc[impulse['start_idx'], 'time'].isoformat()}|"
                f"{data.loc[impulse['end_idx'], 'time'].isoformat()}|"
                f"{data.loc[c_idx, 'time'].isoformat()}"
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

        a = float(impulse_data["high"].max())
        b = float(impulse_data["low"].min())
        c = float(correction_data["high"].max())

        bear_range = a - b
        correction_range = c - b

        if bear_range <= 0:
            return None

        if bear_range / float(impulse_atr) < MIN_BULL_LEG_ATR:
            return None

        retracement = correction_range / bear_range

        if not (
            M15_RETRACE_TRIGGER <= retracement < 1.0
        ):
            return None

        correction_atr = data.loc[
            correction["start_idx"], "atr"
        ]

        if pd.isna(correction_atr) or float(correction_atr) <= 0:
            return None

        if (
            correction_range / float(correction_atr)
            < MIN_BEAR_CORRECTION_ATR
        ):
            return None

        tp = c - M15_TP_RETRACE * (c - b)

        c_idx = correction["end_idx"]

        age = len(data) - 1 - c_idx

        if age > 80:
            return None

        return {
            "side": "SELL",
            "a": a,
            "b": b,
            "c": c,
            "tp": tp,
            "correction_pct": retracement * 100.0,
            "a_idx": impulse["start_idx"],
            "b_idx": impulse["end_idx"],
            "c_idx": c_idx,
            "a_time": data.loc[impulse["start_idx"], "time"],
            "b_time": data.loc[impulse["end_idx"], "time"],
            "c_time": data.loc[c_idx, "time"],
            "key": (
                f"SELL|"
                f"{data.loc[impulse['start_idx'], 'time'].isoformat()}|"
                f"{data.loc[impulse['end_idx'], 'time'].isoformat()}|"
                f"{data.loc[c_idx, 'time'].isoformat()}"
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
    Positive hook:

        S -> H -> P

    S = starting low
    H = highest high during upward movement
    P = lowest low during correction

    No CLOSED candle may close below S.
    Wicks below S are allowed.

    The first downward close starts correction.
    The first upward close after correction completes the hook.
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

        # Invalidation: close below starting point.
        if close < start_price:
            return None

        if not pullback_started:

            if high > high_price:

                high_price = high
                high_idx = i

            # First downward close starts correction.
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

            # First upward close completes correction.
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
    Negative hook:

        S -> L -> P

    S = starting high
    L = lowest low during downward movement
    P = highest high during correction

    No CLOSED candle may close above S.
    Wicks above S are allowed.

    The first upward close starts correction.
    The first downward close after correction completes the hook.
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

        # Invalidation: close above starting point.
        if close > start_price:
            return None

        if not correction_started:

            if low < low_price:

                low_price = low
                low_idx = i

            # First upward close starts correction.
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

            # First downward close completes correction.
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
    Detects two chained hooks.

    BUY:
        Hook 1: S1 -> H1 -> P1
        Hook 2: S2=P1 -> H2 -> P2
        Breakout: closed M1 candle above max(H1,H2)

    SELL:
        Hook 1: S1 -> L1 -> P1
        Hook 2: S2=P1 -> L2 -> P2
        Breakout: closed M1 candle below min(L1,L2)

    No pivot functions are used.
    """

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

    # --------------------------------------------------------
    # BUY: TWO POSITIVE HOOKS
    # --------------------------------------------------------

    if side == "BUY":

        for s1 in eligible:

            first = detect_one_positive_hook(
                df,
                s1
            )

            if first is None:
                continue

            p1 = first["p_idx"]

            # Second hook begins exactly at P1.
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

    # --------------------------------------------------------
    # SELL: TWO NEGATIVE HOOKS
    # --------------------------------------------------------

    elif side == "SELL":

        for s1 in eligible:

            first = detect_one_negative_hook(
                df,
                s1
            )

            if first is None:
                continue

            p1 = first["p_idx"]

            # Second hook begins exactly at P1.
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

    # --------------------------------------------------------
    # BREAKOUT CONFIRMATION
    # --------------------------------------------------------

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

        # Conservative rule: SL first if both touched.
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

def draw_candles(ax, df, colors=None):

    width = 0.72

    for i, row in df.iterrows():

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

        ax.vlines(
            i,
            l,
            h,
            color=color,
            linewidth=1.2,
            zorder=2
        )

        body_bottom = min(o, c)

        body_height = max(
            abs(c - o),
            max(h - l, 1e-8) * 0.035
        )

        rect = Rectangle(
            (i - width / 2, body_bottom),
            width,
            body_height,
            facecolor=color,
            edgecolor=color,
            linewidth=0.8,
            alpha=0.92,
            zorder=3
        )

        ax.add_patch(rect)


def finish_chart(ax, fig, df, title):

    tick_step = max(
        1,
        len(df) // 8
    )

    ticks = list(
        range(0, len(df), tick_step)
    )

    labels = [
        df.loc[i, "time"].strftime("%m-%d %H:%M")
        for i in ticks
    ]

    ax.set_xticks(ticks)
    ax.set_xticklabels(
        labels,
        rotation=15,
        ha="right",
        fontsize=9
    )

    ax.set_title(
        title,
        fontsize=16,
        fontweight="bold",
        pad=14
    )

    ax.set_ylabel("Price")
    ax.grid(
        True,
        color="#94a3b8",
        alpha=0.22
    )

    ax.legend(
        loc="upper left",
        fontsize=8,
        framealpha=0.9,
        ncol=2
    )

    fig.tight_layout(pad=1.5)


# ============================================================
# M15 CHART
# ============================================================

def make_m15_chart(symbol, m15, setup=None):

    df, legs = get_ha_legs(
        m15.reset_index(drop=True)
    )

    df = df.tail(CHART_CANDLES).reset_index(drop=True)

    if df.empty:
        return None

    original_offset = len(m15) - len(df)

    colors = [
        "#16a34a" if int(x) == 1 else "#dc2626"
        for x in df["ha_direction"]
    ]

    fig, ax = plt.subplots(
        figsize=(18, 9),
        dpi=160
    )

    fig.patch.set_facecolor("white")
    ax.set_facecolor("#fbfcfe")

    draw_candles(
        ax,
        df,
        colors
    )

    # Mark color changes between HA legs.
    for i in range(1, len(df)):

        if (
            df.loc[i, "ha_direction"]
            != df.loc[i - 1, "ha_direction"]
        ):

            ax.axvline(
                i - 0.5,
                color="#64748b",
                linestyle=":",
                alpha=0.65,
                linewidth=1
            )

    if setup:

        levels = [
            ("A", setup["a"], "#64748b"),
            ("B", setup["b"], "#0f766e"),
            ("C", setup["c"], "#a16207"),
            ("TP 86.4%", setup["tp"], "#2563eb")
        ]

        for label, price, color in levels:

            ax.axhline(
                price,
                color=color,
                linestyle="--",
                linewidth=1.5,
                label=f"{label}: {price:.4f}"
            )

    # Price scale stays based on visible candles.
    y_min = float(df["low"].min())
    y_max = float(df["high"].max())

    span = max(
        y_max - y_min,
        abs(y_max) * 0.001
    )

    ax.set_ylim(
        y_min - span * 0.12,
        y_max + span * 0.12
    )

    ax.set_xlim(
        -1,
        len(df)
    )

    finish_chart(
        ax,
        fig,
        df,
        f"NDS M15 HEIKIN ASHI | {symbol}"
    )

    path = CHART_DIR / f"nds_{symbol.lower()}_m15.png"

    fig.savefig(
        path,
        dpi=160,
        bbox_inches="tight",
        facecolor="white"
    )

    plt.close(fig)

    return path


# ============================================================
# M1 CHART
# ============================================================

def make_m1_chart(
    symbol,
    m1,
    setup=None,
    hook=None,
    trade=None
):

    df = m1.tail(CHART_CANDLES).reset_index(drop=True)

    if df.empty:
        return None

    offset = len(m1) - len(df)

    fig, ax = plt.subplots(
        figsize=(18, 10),
        dpi=170
    )

    fig.patch.set_facecolor("white")
    ax.set_facecolor("#fbfcfe")

    draw_candles(ax, df)

    # --------------------------------------------------------
    # M15 TP
    # --------------------------------------------------------

    if setup:

        ax.axhline(
            setup["tp"],
            color="#2563eb",
            linestyle="--",
            linewidth=1.8,
            label=f"M15 TP 86.4%: {setup['tp']:.4f}"
        )

    # --------------------------------------------------------
    # HOOK POINTS
    # --------------------------------------------------------

    if hook:

        side = hook["side"]

        if side == "BUY":

            points = [
                ("S1", hook.get("s1"), hook.get("s1_idx"), "#0284c7"),
                ("H1", hook.get("h1"), hook.get("h1_idx"), "#f59e0b"),
                ("P1", hook.get("s2"), hook.get("p1_idx"), "#64748b"),
                ("S2", hook.get("s2"), hook.get("s2_idx"), "#16a34a"),
                ("H2", hook.get("h2"), hook.get("h2_idx"), "#dc2626"),
                ("P2", hook.get("p2"), hook.get("p2_idx"), "#9333ea")
            ]

        else:

            points = [
                ("S1", hook.get("s1"), hook.get("s1_idx"), "#0284c7"),
                ("L1", hook.get("l1"), hook.get("l1_idx"), "#f59e0b"),
                ("P1", hook.get("s2"), hook.get("p1_idx"), "#64748b"),
                ("S2", hook.get("s2"), hook.get("s2_idx"), "#16a34a"),
                ("L2", hook.get("l2"), hook.get("l2_idx"), "#dc2626"),
                ("P2", hook.get("p2"), hook.get("p2_idx"), "#9333ea")
            ]

        for label, price, idx, color in points:

            if price is None or idx is None:
                continue

            x = int(idx) - offset

            if 0 <= x < len(df):

                ax.scatter(
                    [x],
                    [price],
                    s=90,
                    color=color,
                    edgecolors="white",
                    linewidths=1.2,
                    zorder=6
                )

                ax.annotate(
                    label,
                    (x, price),
                    xytext=(0, 12),
                    textcoords="offset points",
                    ha="center",
                    fontsize=10,
                    fontweight="bold",
                    color=color,
                    bbox={
                        "boxstyle": "round,pad=0.2",
                        "fc": "white",
                        "ec": color,
                        "alpha": 0.9
                    },
                    zorder=7
                )

        ax.axhline(
            hook["breakout_level"],
            color="#0891b2",
            linestyle="-.",
            linewidth=1.6,
            label=f"Breakout: {hook['breakout_level']:.4f}"
        )

    # --------------------------------------------------------
    # TRADE LEVELS
    # --------------------------------------------------------

    if trade:

        levels = [
            (trade.get("entry"), "ENTRY", "#0f766e"),
            (trade.get("sl"), "SL", "#dc2626"),
            (trade.get("tp"), "TP", "#2563eb")
        ]

        for price, label, color in levels:

            if price is not None:

                ax.axhline(
                    price,
                    color=color,
                    linestyle="--",
                    linewidth=1.8,
                    label=f"{label}: {price:.4f}"
                )

    # Keep chart focused on visible candles and hook points.
    visible_prices = [
        float(df["low"].min()),
        float(df["high"].max())
    ]

    if hook:

        for key in (
            "s1", "h1", "l1",
            "s2", "h2", "l2", "p2"
        ):

            value = hook.get(key)

            if value is not None:
                visible_prices.append(float(value))

    y_min = min(visible_prices)
    y_max = max(visible_prices)

    span = max(
        y_max - y_min,
        abs(y_max) * 0.001
    )

    ax.set_ylim(
        y_min - span * 0.12,
        y_max + span * 0.12
    )

    ax.set_xlim(
        -1,
        len(df)
    )

    finish_chart(
        ax,
        fig,
        df,
        f"NDS DOUBLE HOOK | {symbol} | M1"
    )

    path = CHART_DIR / f"nds_{symbol.lower()}_m1.png"

    fig.savefig(
        path,
        dpi=170,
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

    if setup:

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

        m15_text = (
            f"M15 setup: <b>VALID {setup['side']}</b>\n"
            f"A: {fmt_price(setup['a'])}\n"
            f"B: {fmt_price(setup['b'])}\n"
            f"C: {fmt_price(setup['c'])}\n"
            f"Correction: {setup['correction_pct']:.2f}%\n"
            f"TP 86.4%: {fmt_price(setup['tp'])}"
        )

    else:

        m15_text = (
            "M15 setup: <b>NOT FOUND</b>"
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

    else:

        m1_text = (
            "M1: Waiting for two consecutive valid hooks."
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

    # --------------------------------------------------------
    # SEND REPORTS AND FOUR CHARTS
    # --------------------------------------------------------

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
                f"NDS {name} | M15 Heikin Ashi"
            )

        if m1_chart:

            telegram_send_photo(
                m1_chart,
                f"NDS {name} | M1 Double Hook"
            )

        if signal_text:

            log.info(
                "%s",
                signal_text
            )

    con.close()


if __name__ == "__main__":

    main()
