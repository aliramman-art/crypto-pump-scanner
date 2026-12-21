#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
NDS DOUBLE HOOK MTF - MULTI-STRUCTURE M15 + FOUR-NODE FLAG123

M15:
  Heikin Ashi identifies swing nodes.
  Real OHLC calculates all prices and retracements.
  Scan historical local impulse legs, not only the latest leg.
  Prioritize correction between 86.4% and 100%.
  Permanently blacklist an impulse if its correction reaches 100%.

M1:
  SHORT: H1 < H2 < H3 and H4 < H3.
  LONG : L1 > L2 > L3 and L4 > L3.
  Symmetry uses first three nodes.
  Entry = close of candle confirming node 4.
  SL = node 4.
  TP = M15 86.4% target.

Paper trading only. No live orders.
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
CHART_DIR.mkdir(parents=True, exist_ok=True)

MARKETS = {
    "BTC": {
        "kind": "spot",
        "symbol": "XBTUSDT",
        "display": "BTC / XBTUSDT"
    },
    "GOLD": {
        "kind": "futures",
        "symbol": "PF_XAUUSD",
        "display": "GOLD / PF_XAUUSD"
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

PIVOT_LEFT = 3
PIVOT_RIGHT = 3

M15_HISTORY = 700
M1_HISTORY = 700

M1_CHART_CANDLES = 150
M15_CHART_CANDLES = 100

MIN_IMPULSE_ATR = 2.0
MIN_CORRECTION_ATR = 0.8
MIN_BEAR_CORRECTION_ATR = MIN_CORRECTION_ATR

RETRACE_MIN = 0.864
RETRACE_MAX = 1.0

SYMMETRY_MIN_RATIO = 0.40

SIGNAL_LOOKBACK_MINUTES = 10

PAPER_QUANTITY = 1.0
MIN_RR = float(os.getenv("MIN_RR", "0"))

REQUEST_TIMEOUT = 25
USER_AGENT = "NDS-Double-Hook-MTF/2.1"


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

    con.execute("""
        CREATE TABLE IF NOT EXISTS signals (
            symbol TEXT PRIMARY KEY,
            last_signal_key TEXT
        )
    """)

    con.execute("""
        CREATE TABLE IF NOT EXISTS invalidated_m15_legs (
            symbol TEXT NOT NULL,
            direction TEXT NOT NULL,
            a_time TEXT NOT NULL,
            b_time TEXT NOT NULL,
            a_price REAL NOT NULL,
            b_price REAL NOT NULL,
            invalidated_at TEXT NOT NULL,
            PRIMARY KEY (symbol, direction, a_time, b_time)
        )
    """)

    con.commit()
    return con


def get_open_trade(con, symbol):
    return con.execute("""
        SELECT id, setup_key, signal_time, entry, stop_loss,
               take_profit, quantity
        FROM trades
        WHERE symbol=? AND status='OPEN'
        ORDER BY id DESC LIMIT 1
    """, (symbol,)).fetchone()


def get_last_signal_key(con, symbol):
    row = con.execute(
        "SELECT last_signal_key FROM signals WHERE symbol=?",
        (symbol,)
    ).fetchone()

    return row[0] if row else None


def set_last_signal_key(con, symbol, key):
    con.execute("""
        INSERT INTO signals(symbol,last_signal_key)
        VALUES(?,?)
        ON CONFLICT(symbol)
        DO UPDATE SET last_signal_key=excluded.last_signal_key
    """, (symbol, key))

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

    df = df.sort_values("time")
    df = df.drop_duplicates("time")
    df = df.reset_index(drop=True)

    now = pd.Timestamp.now(tz="UTC")

    df = df[
        df["time"] + pd.Timedelta(minutes=interval_minutes) <= now
    ]

    return df.reset_index(drop=True)


def fetch_spot_ohlc(pair, interval):
    data = http_get(
        "https://api.kraken.com/0/public/OHLC",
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
        (k for k in result if k != "last"),
        None
    )

    if not pair_key:
        raise RuntimeError(
            f"No Spot OHLC returned for {pair}"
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
        pd.to_numeric(df["time"], errors="coerce"),
        unit="s",
        utc=True
    )

    for col in ["open", "high", "low", "close", "volume"]:
        df[col] = pd.to_numeric(
            df[col],
            errors="coerce"
        )

    history = (
        M1_HISTORY if int(interval) == 1
        else M15_HISTORY
    )

    return clean_closed_candles(
        df,
        int(interval)
    ).tail(history).reset_index(drop=True)


def fetch_futures_ohlc(symbol, resolution):
    now = int(datetime.now(timezone.utc).timestamp())

    minutes = 1 if resolution == "1m" else 15

    history = (
        M1_HISTORY if minutes == 1
        else M15_HISTORY
    )

    start = now - history * minutes * 60

    url = (
        f"https://futures.kraken.com/api/charts/v1/"
        f"trade/{symbol}/{resolution}"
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
            f"No Futures candles for {symbol} {resolution}"
        )

    df = pd.DataFrame(candles)

    required = [
        "time", "open", "high", "low", "close"
    ]

    if not all(c in df.columns for c in required):
        raise RuntimeError(
            f"Unexpected Futures format: {list(df.columns)}"
        )

    raw_time = pd.to_numeric(
        df["time"],
        errors="coerce"
    )

    unit = (
        "ms"
        if raw_time.dropna().median() > 10**11
        else "s"
    )

    df["time"] = pd.to_datetime(
        raw_time,
        unit=unit,
        utc=True
    )

    if "volume" not in df:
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
    ).tail(history).reset_index(drop=True)


def fetch_market_data(market):
    if market["kind"] == "spot":
        m1 = fetch_spot_ohlc(
            market["symbol"],
            1
        )

        m15 = fetch_spot_ohlc(
            market["symbol"],
            15
        )

    else:
        m1 = fetch_futures_ohlc(
            market["symbol"],
            "1m"
        )

        m15 = fetch_futures_ohlc(
            market["symbol"],
            "15m"
        )

    if len(m1) < 80 or len(m15) < 40:
        raise RuntimeError(
            f"Insufficient candles: M1={len(m1)}, M15={len(m15)}"
        )

    return m1, m15


# ============================================================
# INDICATORS
# ============================================================

def add_atr(df):
    out = df.copy()

    prev = out["close"].shift(1)

    tr = pd.concat(
        [
            out["high"] - out["low"],
            (out["high"] - prev).abs(),
            (out["low"] - prev).abs()
        ],
        axis=1
    ).max(axis=1)

    out["atr"] = tr.rolling(ATR_PERIOD).mean()

    return out


def to_heikin_ashi(df):
    out = df.copy().reset_index(drop=True)

    ha_close = (
        out["open"] +
        out["high"] +
        out["low"] +
        out["close"]
    ) / 4.0

    ha_open = np.zeros(len(out), dtype=float)

    if len(out):
        ha_open[0] = (
            float(out.loc[0, "open"]) +
            float(out.loc[0, "close"])
        ) / 2.0

        for i in range(1, len(out)):
            ha_open[i] = (
                ha_open[i - 1] +
                float(ha_close.iloc[i - 1])
            ) / 2.0

    out["ha_open"] = ha_open
    out["ha_close"] = ha_close

    out["ha_high"] = pd.concat(
        [
            out["high"],
            pd.Series(ha_open),
            ha_close
        ],
        axis=1
    ).max(axis=1)

    out["ha_low"] = pd.concat(
        [
            out["low"],
            pd.Series(ha_open),
            ha_close
        ],
        axis=1
    ).min(axis=1)

    return out


# ============================================================
# SWING NODES
# ============================================================

def find_pivots(df):
    highs = []
    lows = []

    h = df["high"].to_numpy(dtype=float)
    l = df["low"].to_numpy(dtype=float)

    for i in range(
        PIVOT_LEFT,
        len(df) - PIVOT_RIGHT
    ):
        hw = h[
            i - PIVOT_LEFT:
            i + PIVOT_RIGHT + 1
        ]

        lw = l[
            i - PIVOT_LEFT:
            i + PIVOT_RIGHT + 1
        ]

        if (
            h[i] == np.max(hw)
            and np.sum(hw == h[i]) == 1
        ):
            highs.append(i)

        if (
            l[i] == np.min(lw)
            and np.sum(lw == l[i]) == 1
        ):
            lows.append(i)

    return highs, lows


def ordered_nodes(df, highs, lows):
    nodes = [
        (i, "H", float(df.loc[i, "high"]))
        for i in highs
    ]

    nodes += [
        (i, "L", float(df.loc[i, "low"]))
        for i in lows
    ]

    nodes.sort(key=lambda x: x[0])

    compact = []

    for node in nodes:
        if not compact or compact[-1][1] != node[1]:
            compact.append(node)
        else:
            old = compact[-1]

            more_extreme = (
                node[2] > old[2]
                if node[1] == "H"
                else node[2] < old[2]
            )

            if more_extreme:
                compact[-1] = node

    return compact


# ============================================================
# M15 STRUCTURE VALIDATION
# ============================================================

def m15_b_is_extreme_from_a_to_b(
    df, a_idx, b_idx, b_price, direction
):
    start = int(a_idx) + 1
    end = int(b_idx)

    if start > end or end >= len(df):
        return False

    segment = df.loc[start:end]

    if segment.empty:
        return False

    b_price = float(b_price)

    if direction == "LONG":
        extreme = float(
            segment["high"].astype(float).max()
        )
    else:
        extreme = float(
            segment["low"].astype(float).min()
        )

    return bool(
        np.isclose(
            b_price,
            extreme,
            rtol=1e-10,
            atol=1e-10
        )
    )


def m15_b_is_final_impulse_extreme(
    df, b_idx, b_price, direction
):
    start = int(b_idx) + 1

    if start >= len(df):
        return True

    later = df.loc[start:]
    b_price = float(b_price)

    if direction == "LONG":
        return not bool(
            (
                later["high"].astype(float) > b_price
            ).any()
        )

    return not bool(
        (
            later["low"].astype(float) < b_price
        ).any()
    )


def m15_setup_invalidated_after_b(
    df, b_idx, a_price, direction
):
    start = int(b_idx) + 1

    if start >= len(df):
        return False

    a_price = float(a_price)

    if direction == "LONG":
        return bool(
            (
                df.loc[start:, "low"].astype(float)
                <= a_price
            ).any()
        )

    return bool(
        (
            df.loc[start:, "high"].astype(float)
            >= a_price
        ).any()
    )


# ============================================================
# INVALIDATED STRUCTURES DATABASE
# ============================================================

def m15_leg_is_blacklisted(
    con, symbol, direction, a_time, b_time
):
    if con is None or not symbol:
        return False

    row = con.execute(
        """
        SELECT 1
        FROM invalidated_m15_legs
        WHERE symbol=?
          AND direction=?
          AND a_time=?
          AND b_time=?
        LIMIT 1
        """,
        (
            symbol,
            direction,
            a_time,
            b_time
        )
    ).fetchone()

    return row is not None


def blacklist_m15_leg(
    con,
    symbol,
    direction,
    a_time,
    b_time,
    a_price,
    b_price
):
    if con is None or not symbol:
        return

    con.execute(
        """
        INSERT OR IGNORE INTO invalidated_m15_legs
        (
            symbol,
            direction,
            a_time,
            b_time,
            a_price,
            b_price,
            invalidated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            symbol,
            direction,
            a_time,
            b_time,
            float(a_price),
            float(b_price),
            datetime.now(timezone.utc).isoformat()
        )
    )

    con.commit()


# ============================================================
# M15 MULTI-STRUCTURE SCANNER
# ============================================================

def scan_m15_structures(m15, con=None, symbol=None):
    """
    بررسی ساختارهای متعدد در تاریخچه M15.

    نکات مهم:
    - A دیگر لازم نیست اکستریم کل تاریخچه قبل از B باشد.
    - ساختارهای محلی قبلی نیز بررسی می‌شوند.
    - B باید اکستریم مسیر A تا B باشد.
    - شکستن B در جهت لگ، ساختار را نامعتبر می‌کند.
    - شکستن A در جهت مخالف، ساختار را باطل می‌کند.
    - اصلاح 100 درصد یا بیشتر برای همیشه ثبت می‌شود.
    - اصلاح 86.4 تا کمتر از 100 درصد اولویت اصلی دارد.
    """

    df = add_atr(m15).reset_index(drop=True)

    ha = to_heikin_ashi(df)

    pivot_df = df.copy()

    pivot_df["high"] = ha["ha_high"].to_numpy(dtype=float)
    pivot_df["low"] = ha["ha_low"].to_numpy(dtype=float)

    highs, lows = find_pivots(pivot_df)

    nodes = ordered_nodes(
        df,
        highs,
        lows
    )

    setups = []
    candidates = []

    if len(nodes) < 3:
        return None, None

    # --------------------------------------------------------
    # بررسی هر لگ محلی و اصلاح پس از آن
    # --------------------------------------------------------

    for i in range(len(nodes) - 1):

        a_idx, a_type, _ = nodes[i]
        b_idx, b_type, _ = nodes[i + 1]

        if b_idx <= a_idx:
            continue

        if a_type == "L" and b_type == "H":
            direction = "LONG"

            pa = float(df.loc[a_idx, "low"])
            pb = float(df.loc[b_idx, "high"])

        elif a_type == "H" and b_type == "L":
            direction = "SHORT"

            pa = float(df.loc[a_idx, "high"])
            pb = float(df.loc[b_idx, "low"])

        else:
            continue

        # ----------------------------------------------------
        # بررسی اکستریم واقعی B در بازه A تا B
        # ----------------------------------------------------

        if not m15_b_is_extreme_from_a_to_b(
            df,
            a_idx,
            b_idx,
            pb,
            direction
        ):
            continue

        # ----------------------------------------------------
        # اندازه لگ اصلی
        # ----------------------------------------------------

        leg = (
            pb - pa
            if direction == "LONG"
            else pa - pb
        )

        atr_a = df.loc[a_idx, "atr"]

        if (
            leg <= 0
            or pd.isna(atr_a)
            or atr_a <= 0
            or leg / atr_a < MIN_IMPULSE_ATR
        ):
            continue

        a_time_key = df.loc[a_idx, "time"].isoformat()
        b_time_key = df.loc[b_idx, "time"].isoformat()

        # ----------------------------------------------------
        # بررسی ساختارهای قبلاً باطل‌شده
        # ----------------------------------------------------

        if m15_leg_is_blacklisted(
            con,
            symbol,
            direction,
            a_time_key,
            b_time_key
        ):
            continue

        # ----------------------------------------------------
        # اگر B در جهت لگ شکسته شده باشد، این لگ دیگر
        # ساختار جاری نیست.
        # ----------------------------------------------------

        if not m15_b_is_final_impulse_extreme(
            df,
            b_idx,
            pb,
            direction
        ):
            continue

        # ----------------------------------------------------
        # محاسبه C از تمام کندل‌های پس از B
        # ----------------------------------------------------

        correction_window = df.loc[b_idx + 1:]

        if correction_window.empty:
            continue

        if direction == "LONG":
            c_idx = int(
                correction_window["low"].astype(float).idxmin()
            )

            pc = float(df.loc[c_idx, "low"])

            retr = (pb - pc) / leg

            correction_range = pb - pc

            target = pc + 0.864 * correction_range

        else:
            c_idx = int(
                correction_window["high"].astype(float).idxmax()
            )

            pc = float(df.loc[c_idx, "high"])

            retr = (pc - pb) / leg

            correction_range = pc - pb

            target = pc - 0.864 * correction_range

        # ----------------------------------------------------
        # باطل‌سازی دائمی در صورت رسیدن اصلاح به 100%
        # ----------------------------------------------------

        if retr >= RETRACE_MAX:
            blacklist_m15_leg(
                con,
                symbol,
                direction,
                a_time_key,
                b_time_key,
                pa,
                pb
            )

            continue

        if retr <= 0:
            continue

        # ----------------------------------------------------
        # ATR اصلاح
        # ----------------------------------------------------

        atr_c = df.loc[c_idx, "atr"]

        if (
            pd.isna(atr_c)
            or atr_c <= 0
            or correction_range / atr_c < MIN_CORRECTION_ATR
        ):
            continue

        # ----------------------------------------------------
        # کنترل شکسته نشدن A
        # ----------------------------------------------------

        if m15_setup_invalidated_after_b(
            df,
            b_idx,
            pa,
            direction
        ):
            blacklist_m15_leg(
                con,
                symbol,
                direction,
                a_time_key,
                b_time_key,
                pa,
                pb
            )

            continue

        key = (
            f"{'L' if direction == 'LONG' else 'S'}|"
            f"{a_time_key}|{b_time_key}|"
            f"{df.loc[c_idx, 'time'].isoformat()}"
        )

        structure = {
            "direction": direction,

            "a_idx": int(a_idx),
            "b_idx": int(b_idx),
            "c_idx": int(c_idx),

            "a": pa,
            "b": pb,
            "c": pc,

            "retracement": retr * 100,

            "target": target,

            "a_time": df.loc[a_idx, "time"],
            "b_time": df.loc[b_idx, "time"],
            "c_time": df.loc[c_idx, "time"],

            "key": key,

            "leg_size": leg,
            "correction_size": correction_range
        }

        # ----------------------------------------------------
        # دسته‌بندی ساختارها
        # ----------------------------------------------------

        if RETRACE_MIN <= retr < RETRACE_MAX:
            setups.append(structure)

        elif 0 < retr < RETRACE_MIN:
            candidates.append(structure)

    # --------------------------------------------------------
    # اولویت انتخاب:
    #
    # 1. ستاپ معتبر 86.4 تا کمتر از 100 درصد
    # 2. عمیق‌ترین اصلاح معتبر
    # 3. در صورت برابری، C جدیدتر
    #
    # اگر هیچ ستاپ معتبری وجود نداشت، کاندیدای دارای
    # بیشترین اصلاح نمایش داده می‌شود.
    # --------------------------------------------------------

    if setups:
        best_setup = max(
            setups,
            key=lambda x: (
                x["retracement"],
                x["c_idx"]
            )
        )

        return best_setup, None

    if candidates:
        best_candidate = max(
            candidates,
            key=lambda x: (
                x["retracement"],
                x["c_idx"]
            )
        )

        return None, best_candidate

    return None, None


def detect_m15_setup(m15, con=None, symbol=None):
    setup, _ = scan_m15_structures(
        m15,
        con=con,
        symbol=symbol
    )

    return setup


def detect_m15_candidate(m15, con=None, symbol=None):
    setup, candidate = scan_m15_structures(
        m15,
        con=con,
        symbol=symbol
    )

    return None if setup else candidate


# ============================================================
# M1 FOUR-NODE 123FLAG
# ============================================================

def symmetry_ok(
    values,
    minimum_ratio=SYMMETRY_MIN_RATIO
):
    vals = [
        abs(float(v))
        for v in values
    ]

    if len(vals) < 2 or any(v <= 0 for v in vals):
        return False, 0.0

    ratio = min(vals) / max(vals)

    return ratio >= minimum_ratio, ratio


def detect_flag123(m1, setup):
    if setup is None or m1.empty:
        return None

    df = m1.reset_index(drop=True).copy()

    highs, lows = find_pivots(df)

    direction = setup["direction"]

    correction_time = pd.Timestamp(setup["c_time"])

    cutoff = (
        pd.Timestamp.now(tz="UTC")
        - pd.Timedelta(minutes=SIGNAL_LOOKBACK_MINUTES)
    )

    if direction == "SHORT":
        same_type_nodes = [
            i for i in highs
            if pd.Timestamp(df.loc[i, "time"]) >= correction_time
        ]

    else:
        same_type_nodes = [
            i for i in lows
            if pd.Timestamp(df.loc[i, "time"]) >= correction_time
        ]

    if len(same_type_nodes) < 4:
        return None

    candidates = []

    for k in range(len(same_type_nodes) - 3):

        idxs = same_type_nodes[k:k + 4]

        if any(
            idxs[j] >= idxs[j + 1]
            for j in range(3)
        ):
            continue

        if direction == "SHORT":

            prices = [
                float(df.loc[i, "high"])
                for i in idxs
            ]

            if not (
                prices[0] < prices[1] < prices[2]
            ):
                continue

            if not prices[3] < prices[2]:
                continue

            price_diffs = [
                prices[1] - prices[0],
                prices[2] - prices[1]
            ]

            time_gaps = [
                idxs[1] - idxs[0],
                idxs[2] - idxs[1]
            ]

            stop = prices[3]

            node_labels = [
                "H1", "H2", "H3", "H4"
            ]

        else:

            prices = [
                float(df.loc[i, "low"])
                for i in idxs
            ]

            if not (
                prices[0] > prices[1] > prices[2]
            ):
                continue

            if not prices[3] > prices[2]:
                continue

            price_diffs = [
                prices[0] - prices[1],
                prices[1] - prices[2]
            ]

            time_gaps = [
                idxs[1] - idxs[0],
                idxs[2] - idxs[1]
            ]

            stop = prices[3]

            node_labels = [
                "L1", "L2", "L3", "L4"
            ]

        price_ok, price_sym = symmetry_ok(
            price_diffs
        )

        time_ok, time_sym = symmetry_ok(
            time_gaps
        )

        if not (price_ok and time_ok):
            continue

        fourth_idx = idxs[3]

        confirmation_idx = (
            fourth_idx + PIVOT_RIGHT
        )

        if confirmation_idx >= len(df):
            continue

        signal_time = pd.Timestamp(
            df.loc[confirmation_idx, "time"]
        )

        if signal_time < cutoff:
            continue

        entry = float(
            df.loc[confirmation_idx, "close"]
        )

        target = float(setup["target"])

        if direction == "SHORT":

            if not target < entry < stop:
                continue

            risk = stop - entry
            reward = entry - target

        else:

            if not stop < entry < target:
                continue

            risk = entry - stop
            reward = target - entry

        if risk <= 0 or reward <= 0:
            continue

        rr = reward / risk

        if rr < MIN_RR:
            continue

        candidates.append({
            "direction": direction,

            "node_labels": node_labels,
            "node_indices": idxs,
            "node_prices": prices,

            "n1_idx": idxs[0],
            "n2_idx": idxs[1],
            "n3_idx": idxs[2],
            "n4_idx": idxs[3],

            "n1": prices[0],
            "n2": prices[1],
            "n3": prices[2],
            "n4": prices[3],

            "trigger_idx": confirmation_idx,
            "trigger_level": stop,

            "sl": stop,
            "tp": target,
            "entry": entry,
            "rr": rr,

            "price_symmetry": price_sym,
            "time_symmetry": time_sym,

            "symmetry": min(
                price_sym,
                time_sym
            ),

            "setup_key": setup["key"],

            "signal_time": df.loc[
                confirmation_idx, "time"
            ],

            "signal_idx": confirmation_idx,
            "confirmation_idx": confirmation_idx,

            "status": direction
        })

    if not candidates:
        return None

    return max(
        candidates,
        key=lambda x: x["signal_idx"]
    )


# ============================================================
# PAPER TRADING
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
        SELECT entry, quantity
        FROM trades
        WHERE id=?
        """,
        (trade_id,)
    ).fetchone()

    if not row:
        return

    entry = float(row[0])
    quantity = float(row[1])

    trade = con.execute(
        """
        SELECT stop_loss
        FROM trades
        WHERE id=?
        """,
        (trade_id,)
    ).fetchone()

    is_long = float(trade[0]) < entry

    pnl = (
        (exit_price - entry)
        if is_long
        else (entry - exit_price)
    ) * quantity

    pnl_pct = (
        (
            (exit_price - entry) / entry
        )
        if is_long
        else (
            (entry - exit_price) / entry
        )
    ) * 100

    con.execute("""
        UPDATE trades
        SET status='CLOSED',
            exit_time=?,
            exit_price=?,
            pnl=?,
            pnl_pct=?,
            result=?
        WHERE id=?
    """, (
        str(exit_time),
        exit_price,
        pnl,
        pnl_pct,
        result,
        trade_id
    ))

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
        quantity
    ) = trade

    entry, sl, tp, quantity = map(
        float,
        (entry, sl, tp, quantity)
    )

    is_long = sl < entry

    after = m1[
        m1["time"] > pd.Timestamp(signal_time)
    ]

    for _, candle in after.iterrows():

        if is_long:

            hit_sl = float(candle["low"]) <= sl
            hit_tp = float(candle["high"]) >= tp

        else:

            hit_sl = float(candle["high"]) >= sl
            hit_tp = float(candle["low"]) <= tp

        if hit_sl:
            close_trade(
                con,
                trade_id,
                candle["time"],
                sl,
                "LOSS"
            )

            return {
                "closed": True,
                "result": "LOSS",
                "exit": sl
            }

        if hit_tp:
            close_trade(
                con,
                trade_id,
                candle["time"],
                tp,
                "WIN"
            )

            return {
                "closed": True,
                "result": "WIN",
                "exit": tp
            }

    last = float(m1.iloc[-1]["close"])

    signed_pct = (
        (last - entry) / entry * 100
        if is_long
        else (entry - last) / entry * 100
    )

    signed_pnl = (
        (last - entry)
        if is_long
        else (entry - last)
    ) * quantity

    return {
        "closed": False,
        "direction": (
            "LONG" if is_long else "SHORT"
        ),
        "entry": entry,
        "sl": sl,
        "tp": tp,
        "last": last,
        "floating_pnl": signed_pnl,
        "floating_pct": signed_pct
    }


def open_paper_trade(con, symbol, signal):
    con.execute("""
        INSERT INTO trades
        (
            symbol,
            setup_key,
            signal_time,
            entry,
            stop_loss,
            take_profit,
            quantity,
            status
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, 'OPEN')
    """, (
        symbol,
        signal["setup_key"],
        signal["signal_time"].isoformat(),
        signal["entry"],
        signal["sl"],
        signal["tp"],
        PAPER_QUANTITY
    ))

    con.commit()


def performance_stats(con, symbol):
    rows = con.execute("""
        SELECT result, pnl, pnl_pct
        FROM trades
        WHERE symbol=?
          AND status='CLOSED'
    """, (symbol,)).fetchall()

    wins = sum(
        1 for r in rows if r[0] == "WIN"
    )

    losses = sum(
        1 for r in rows if r[0] == "LOSS"
    )

    total = wins + losses

    return {
        "trades": total,
        "wins": wins,
        "losses": losses,

        "win_rate": (
            wins / total * 100
            if total else 0.0
        ),

        "net_pnl": sum(
            float(r[1] or 0)
            for r in rows
        ),

        "net_pct": sum(
            float(r[2] or 0)
            for r in rows
        )
    }


# ============================================================
# CHART HELPERS
# ============================================================

def draw_candles(
    ax,
    df,
    open_col="open",
    high_col="high",
    low_col="low",
    close_col="close",
    width=0.88,
    wick_width=1.9
):
    for i, row in df.iterrows():

        o, h, l, c = map(
            float,
            (
                row[open_col],
                row[high_col],
                row[low_col],
                row[close_col]
            )
        )

        color = (
            "#159447"
            if c >= o
            else "#d52b35"
        )

        ax.vlines(
            i,
            l,
            h,
            color=color,
            linewidth=wick_width,
            zorder=2
        )

        body_height = max(
            abs(c - o),
            max(h - l, 1e-9) * 0.035
        )

        ax.add_patch(
            Rectangle(
                (i - width / 2, min(o, c)),
                width,
                body_height,
                facecolor=color,
                edgecolor=color,
                linewidth=0.85,
                zorder=3
            )
        )


def style_time_axis(ax, df, tick_count=12):
    step = max(
        1,
        int(np.ceil(len(df) / tick_count))
    )

    ticks = list(
        range(0, len(df), step)
    )

    if len(df) - 1 not in ticks:
        ticks.append(len(df) - 1)

    ax.set_xticks(ticks)

    ax.set_xticklabels(
        [
            pd.Timestamp(
                df.loc[i, "time"]
            ).strftime("%m-%d %H:%M")
            for i in ticks
        ],
        fontsize=9,
        rotation=0
    )

    ax.grid(
        True,
        alpha=0.22,
        linewidth=0.8
    )

    ax.margins(x=0.015)


# ============================================================
# M15 CHART
# ============================================================

def make_m15_chart(
    name,
    m15,
    setup=None,
    candidate=None
):
    if m15.empty:
        return None

    structure = (
        setup if setup is not None
        else candidate
    )

    ha_all = to_heikin_ashi(
        m15.reset_index(drop=True)
    )

    if structure:

        a_idx = int(structure["a_idx"])
        b_idx = int(structure["b_idx"])
        c_idx = int(structure["c_idx"])

        # نمایش کل ساختار مادر حتی اگر طول آن
        # بیشتر از 100 کندل باشد.
        left = max(
            0,
            min(a_idx, b_idx, c_idx) - 8
        )

        right = min(
            len(ha_all),
            max(a_idx, b_idx, c_idx) + 16
        )

        if right - left < M15_CHART_CANDLES:
            left = max(
                0,
                right - M15_CHART_CANDLES
            )

        df = ha_all.iloc[
            left:right
        ].reset_index(drop=True).copy()

    else:

        left = max(
            0,
            len(ha_all) - M15_CHART_CANDLES
        )

        df = ha_all.iloc[
            left:
        ].reset_index(drop=True).copy()

    if df.empty:
        return None

    fig, ax = plt.subplots(
        figsize=(19, 9.5),
        dpi=180
    )

    fig.patch.set_facecolor("white")
    ax.set_facecolor("#fbfcfe")

    draw_candles(
        ax,
        df,
        open_col="ha_open",
        high_col="ha_high",
        low_col="ha_low",
        close_col="ha_close",
        width=0.68,
        wick_width=1.35
    )

    if structure:

        direction = structure.get(
            "direction",
            ""
        )

        points = [
            (
                "A",
                structure["a_idx"],
                structure["a"],
                "#2563eb",
                "bottom"
            ),
            (
                "B",
                structure["b_idx"],
                structure["b"],
                "#0f766e",
                "top"
            ),
            (
                "C",
                structure["c_idx"],
                structure["c"],
                "#d97706",
                "bottom" if direction == "LONG" else "top"
            )
        ]

        for label, raw_idx, price, color, valign in points:

            x = int(raw_idx) - left

            if 0 <= x < len(df):

                marker_y = float(price)

                ax.scatter(
                    [x],
                    [marker_y],
                    s=95,
                    color=color,
                    edgecolors="white",
                    linewidths=1.5,
                    zorder=7
                )

                ax.annotate(
                    f"{label}\n{float(price):,.2f}",
                    (x, marker_y),
                    xytext=(
                        0,
                        -22 if valign == "bottom" else 14
                    ),
                    textcoords="offset points",
                    ha="center",
                    va="center",
                    fontsize=10,
                    fontweight="bold",
                    bbox={
                        "boxstyle": "round,pad=0.30",
                        "fc": "white",
                        "ec": color,
                        "lw": 1.2,
                        "alpha": 0.97
                    },
                    zorder=8
                )

        ax.plot(
            [
                int(structure["a_idx"]) - left,
                int(structure["b_idx"]) - left
            ],
            [
                float(structure["a"]),
                float(structure["b"])
            ],
            color="#64748b",
            linewidth=2.0,
            linestyle="--",
            label="Main impulse A → B",
            zorder=4
        )

        ax.plot(
            [
                int(structure["b_idx"]) - left,
                int(structure["c_idx"]) - left
            ],
            [
                float(structure["b"]),
                float(structure["c"])
            ],
            color="#d97706",
            linewidth=2.0,
            linestyle="-.",
            label="Correction B → C",
            zorder=4
        )

        target = float(
            structure["target"]
        )

        ax.axhline(
            target,
            color="#2563eb",
            linestyle=":",
            linewidth=2.2,
            label=f"86.4% correction-leg target {target:,.2f}"
        )

        a_price = float(structure["a"])
        b_price = float(structure["b"])

        if direction == "LONG":

            threshold_864 = (
                b_price -
                0.864 * (b_price - a_price)
            )

        else:

            threshold_864 = (
                b_price +
                0.864 * (a_price - b_price)
            )

        ax.axhline(
            threshold_864,
            color="#7c3aed",
            linestyle="--",
            linewidth=1.8,
            label=(
                "86.4% main-leg correction threshold "
                f"{threshold_864:,.2f}"
            )
        )

        ax.axhline(
            a_price,
            color="#dc2626",
            linestyle="-",
            linewidth=1.35,
            alpha=0.85,
            label=f"100% invalidation (A) {a_price:,.2f}"
        )

        status = (
            "VALID SETUP"
            if setup
            else "CANDIDATE ONLY - NOT VALID FOR ENTRY"
        )

        ax.set_title(
            (
                f"NDS DOUBLE HOOK MTF | {name} | "
                f"M15 | HEIKIN ASHI | {direction} | {status}"
            ),
            fontsize=15,
            fontweight="bold",
            pad=14
        )

        ax.text(
            0.99,
            0.98,
            (
                f"Correction: "
                f"{float(structure['retracement']):.2f}%"
            ),
            transform=ax.transAxes,
            ha="right",
            va="top",
            fontsize=11,
            fontweight="bold",
            bbox={
                "boxstyle": "round,pad=0.35",
                "fc": "white",
                "ec": "#64748b",
                "alpha": 0.95
            }
        )

        y_values = [
            float(df["ha_low"].min()),
            float(df["ha_high"].max()),
            float(structure["a"]),
            float(structure["b"]),
            float(structure["c"]),
            target,
            threshold_864
        ]

    else:

        ax.set_title(
            (
                f"NDS DOUBLE HOOK MTF | {name} | "
                "M15 | HEIKIN ASHI | NO CANDIDATE FOUND"
            ),
            fontsize=15,
            fontweight="bold",
            pad=14
        )

        ax.text(
            0.5,
            0.96,
            "No structurally valid A-B-C candidate in scanned history",
            transform=ax.transAxes,
            ha="center",
            va="top",
            fontsize=11,
            bbox={
                "boxstyle": "round,pad=0.35",
                "fc": "white",
                "ec": "#64748b"
            }
        )

        y_values = [
            float(df["ha_low"].min()),
            float(df["ha_high"].max())
        ]

    low_y = min(y_values)
    high_y = max(y_values)

    pad = max(
        (high_y - low_y) * 0.10,
        abs(high_y) * 0.0004
    )

    ax.set_ylim(
        low_y - pad,
        high_y + pad
    )

    ax.set_xlim(
        -1,
        len(df)
    )

    style_time_axis(
        ax,
        df,
        tick_count=12
    )

    ax.set_ylabel(
        "Heikin Ashi price",
        fontsize=11
    )

    ax.set_xlabel(
        "UTC time",
        fontsize=10
    )

    handles, labels = ax.get_legend_handles_labels()

    if handles:
        ax.legend(
            loc="upper left",
            fontsize=9,
            framealpha=0.95
        )

    fig.tight_layout()

    path = CHART_DIR / f"nds_{name.lower()}_m15.png"

    fig.savefig(
        path,
        dpi=180,
        bbox_inches="tight"
    )

    plt.close(fig)

    return path


# ============================================================
# M1 CHART
# ============================================================

def make_m1_chart(
    name,
    m1,
    setup=None,
    pattern=None,
    trade=None
):
    if m1.empty:
        return None

    ha_all = to_heikin_ashi(
        m1.reset_index(drop=True)
    )

    offset = max(
        0,
        len(ha_all) - M1_CHART_CANDLES
    )

    df = ha_all.tail(
        M1_CHART_CANDLES
    ).reset_index(drop=True).copy()

    if df.empty:
        return None

    fig, ax = plt.subplots(
        figsize=(25, 12),
        dpi=200
    )

    fig.patch.set_facecolor("white")
    ax.set_facecolor("#ffffff")

    draw_candles(
        ax,
        df,
        open_col="ha_open",
        high_col="ha_high",
        low_col="ha_low",
        close_col="ha_close",
        width=0.90,
        wick_width=2.0
    )

    if pattern:

        labels = pattern.get(
            "node_labels",
            []
        )

        indices = pattern.get(
            "node_indices",
            []
        )

        prices = pattern.get(
            "node_prices",
            []
        )

        is_peak_pattern = (
            setup and setup.get("direction") == "SHORT"
        )

        for label, raw_idx, price in zip(
            labels,
            indices,
            prices
        ):

            x = int(raw_idx) - offset

            if 0 <= x < len(df):

                marker_y = float(
                    df.loc[x, "ha_high"]
                    if is_peak_pattern
                    else df.loc[x, "ha_low"]
                )

                color = (
                    "#b91c1c"
                    if is_peak_pattern
                    else "#047857"
                )

                ax.scatter(
                    [x],
                    [marker_y],
                    s=115,
                    color=color,
                    edgecolors="white",
                    linewidths=1.8,
                    zorder=8
                )

                ax.annotate(
                    f"{label}\n{float(price):,.2f}",
                    (x, marker_y),
                    xytext=(
                        0,
                        20 if is_peak_pattern else -27
                    ),
                    textcoords="offset points",
                    ha="center",
                    va="center",
                    fontsize=10.5,
                    fontweight="bold",
                    bbox={
                        "boxstyle": "round,pad=0.30",
                        "fc": "white",
                        "ec": color,
                        "lw": 1.35,
                        "alpha": 0.98
                    },
                    zorder=9
                )

        confirmation_idx = pattern.get(
            "confirmation_idx"
        )

        if confirmation_idx is not None:

            x = int(confirmation_idx) - offset

            if 0 <= x < len(df):

                marker_y = float(
                    df.loc[x, "ha_close"]
                )

                ax.scatter(
                    [x],
                    [marker_y],
                    s=145,
                    marker="D",
                    color="#d97706",
                    edgecolors="white",
                    linewidths=1.8,
                    zorder=10
                )

                ax.annotate(
                    "NODE 4\nENTRY CONFIRMATION",
                    (x, marker_y),
                    xytext=(
                        0,
                        30 if is_peak_pattern else -35
                    ),
                    textcoords="offset points",
                    ha="center",
                    va="center",
                    fontsize=10,
                    fontweight="bold",
                    bbox={
                        "boxstyle": "round,pad=0.30",
                        "fc": "white",
                        "ec": "#d97706",
                        "lw": 1.4
                    },
                    zorder=11
                )

        ax.axhline(
            float(pattern["sl"]),
            color="#dc2626",
            linestyle="--",
            linewidth=2.0,
            label=(
                f"NODE 4 STOP LOSS "
                f"{float(pattern['sl']):,.2f}"
            )
        )

        ax.axhline(
            float(pattern["entry"]),
            color="#0f766e",
            linestyle="-.",
            linewidth=1.8,
            label=(
                f"ENTRY "
                f"{float(pattern['entry']):,.2f}"
            )
        )

    visible_prices = [
        float(df["ha_low"].min()),
        float(df["ha_high"].max())
    ]

    if pattern:

        visible_prices += [
            float(pattern[k])
            for k in (
                "n1", "n2", "n3", "n4",
                "sl", "entry"
            )
            if pattern.get(k) is not None
        ]

    if trade:

        for key, label, color in [
            ("entry", "ENTRY", "#0f766e"),
            ("sl", "STOP LOSS", "#dc2626")
        ]:

            value = trade.get(key)

            if value is not None:

                value = float(value)

                candle_range = max(
                    float(
                        df["ha_high"].max()
                        - df["ha_low"].min()
                    ),
                    1e-9
                )

                if (
                    float(df["ha_low"].min())
                    - candle_range * 0.25
                    <= value
                    <= float(df["ha_high"].max())
                    + candle_range * 0.25
                ):

                    ax.axhline(
                        value,
                        color=color,
                        linestyle="--",
                        linewidth=1.8,
                        label=f"{label} {value:,.2f}"
                    )

                    visible_prices.append(value)

        target = trade.get("tp")

        if target is not None:

            target = float(target)

            candle_low = float(
                df["ha_low"].min()
            )

            candle_high = float(
                df["ha_high"].max()
            )

            if candle_low <= target <= candle_high:

                ax.axhline(
                    target,
                    color="#2563eb",
                    linestyle=":",
                    linewidth=1.8,
                    label=f"M15 TARGET {target:,.2f}"
                )

            else:

                ax.plot(
                    [],
                    [],
                    color="#2563eb",
                    linestyle=":",
                    linewidth=1.8,
                    label=f"M15 TARGET (off-scale) {target:,.2f}"
                )

    low_y = min(visible_prices)
    high_y = max(visible_prices)

    span = max(
        high_y - low_y,
        abs(high_y) * 0.00015,
        1e-6
    )

    pad = span * 0.10

    ax.set_ylim(
        low_y - pad,
        high_y + pad
    )

    ax.set_xlim(
        -1,
        len(df)
    )

    style_time_axis(
        ax,
        df,
        tick_count=16
    )

    direction = (
        setup.get("direction", "NO M15 SETUP")
        if setup
        else "NO M15 SETUP"
    )

    ax.set_title(
        (
            f"NDS DOUBLE HOOK MTF | {name} | "
            f"M1 | HEIKIN ASHI | LAST 150 | {direction}"
        ),
        fontsize=17,
        fontweight="bold",
        pad=15
    )

    ax.set_ylabel(
        "Heikin Ashi price",
        fontsize=12
    )

    ax.set_xlabel(
        "UTC time",
        fontsize=11
    )

    if pattern or trade:
        ax.legend(
            loc="upper left",
            fontsize=9.5,
            ncol=2,
            framealpha=0.96
        )

    ax.tick_params(
        axis="both",
        labelsize=10
    )

    fig.tight_layout()

    path = CHART_DIR / f"nds_{name.lower()}_m1.png"

    fig.savefig(
        path,
        dpi=200,
        bbox_inches="tight"
    )

    plt.close(fig)

    return path


def make_charts(
    name,
    m1,
    m15,
    setup=None,
    pattern=None,
    trade=None,
    candidate=None
):
    return (
        make_m15_chart(
            name,
            m15,
            setup,
            candidate
        ),

        make_m1_chart(
            name,
            m1,
            setup,
            pattern,
            trade
        )
    )


# ============================================================
# TELEGRAM
# ============================================================

def telegram_send_message(message):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:

        log.warning(
            "Telegram secrets missing; report printed locally."
        )

        print(message)
        return

    url = (
        f"https://api.telegram.org/"
        f"bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    )

    response = requests.post(
        url,
        data={
            "chat_id": TELEGRAM_CHAT_ID,
            "text": message,
            "parse_mode": "HTML"
        },
        timeout=REQUEST_TIMEOUT
    )

    response.raise_for_status()


def telegram_send_photo(path, caption):
    if (
        not path
        or not TELEGRAM_BOT_TOKEN
        or not TELEGRAM_CHAT_ID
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


def fmt(value):
    return f"{float(value):,.4f}"


# ============================================================
# ANALYSIS
# ============================================================

def analyze_symbol(con, name, market):

    m1, m15 = fetch_market_data(market)

    last = float(
        m1.iloc[-1]["close"]
    )

    # هر دو تابع از یک اسکنر مشترک استفاده می‌کنند.
    # ساختار انتخاب‌شده بین Setup و Candidate یکسان است.
    setup, candidate = scan_m15_structures(
        m15,
        con=con,
        symbol=name
    )

    open_before = get_open_trade(
        con,
        name
    )

    trade_status = None
    signal_text = ""

    if open_before:

        trade_status = manage_open_trade(
            con,
            name,
            m1
        )

        if (
            trade_status
            and trade_status["closed"]
        ):

            signal_text = (
                f"TRADE CLOSED "
                f"{trade_status['result']} @ "
                f"{fmt(trade_status['exit'])}"
            )

    pattern = (
        detect_flag123(m1, setup)
        if setup
        else None
    )

    if (
        pattern
        and pattern.get("status") in ("LONG", "SHORT")
        and not get_open_trade(con, name)
    ):

        key = (
            f"{setup['key']}|"
            f"{pattern['signal_time'].isoformat()}|"
            f"{pattern['direction']}"
        )

        if key != get_last_signal_key(con, name):

            open_paper_trade(
                con,
                name,
                pattern
            )

            set_last_signal_key(
                con,
                name,
                key
            )

            signal_text = (
                f"{'🟢 LONG' if pattern['direction']=='LONG' else '🔴 SHORT'} PAPER SIGNAL\n"
                f"Entry: {fmt(pattern['entry'])}\n"
                f"SL (Node 4): {fmt(pattern['sl'])}\n"
                f"TP (M15 86.4%): {fmt(pattern['tp'])}\n"
                f"RR: {pattern['rr']:.2f}\n"
                f"Price symmetry: {pattern['price_symmetry']:.2f}\n"
                f"Time symmetry: {pattern['time_symmetry']:.2f}\n"
                f"Confirmation: {pattern['signal_time']}"
            )

    current = get_open_trade(
        con,
        name
    )

    stats = performance_stats(
        con,
        name
    )

    # --------------------------------------------------------
    # M15 MESSAGE
    # --------------------------------------------------------

    if setup:

        m15_text = (
            f"M15: <b>{setup['direction']} SETUP</b>\n"
            f"A {fmt(setup['a'])} | "
            f"B {fmt(setup['b'])} | "
            f"C {fmt(setup['c'])}\n"
            f"Correction: {setup['retracement']:.2f}%\n"
            f"86.4% target: {fmt(setup['target'])}"
        )

    elif candidate:

        m15_text = (
            f"M15: <b>{candidate['direction']} CANDIDATE ONLY (NO ENTRY)</b>\n"
            f"A {fmt(candidate['a'])} | "
            f"B {fmt(candidate['b'])} | "
            f"C {fmt(candidate['c'])}\n"
            f"Correction: {candidate['retracement']:.2f}% "
            f"(valid zone starts at 86.4%)\n"
            f"Projected 86.4% level: {fmt(candidate['target'])}"
        )

    else:

        m15_text = (
            "M15: <b>NO VALID SETUP OR CANDIDATE FOUND</b>"
        )

    # --------------------------------------------------------
    # M1 MESSAGE
    # --------------------------------------------------------

    if pattern:

        node_text = " | ".join(
            (
                f"{pattern['node_labels'][i]} "
                f"{fmt(pattern[f'n{i+1}'])}"
            )
            for i in range(4)
        )

        symmetry_text = (
            f"Price symmetry: "
            f"{pattern['price_symmetry']:.2f} | "
            f"Time symmetry: "
            f"{pattern['time_symmetry']:.2f}"
        )

        m1_text = (
            f"M1: <b>{pattern['direction']} 123FLAG CONFIRMED</b>\n"
            f"{node_text}\n"
            f"Entry: {fmt(pattern['entry'])} "
            f"| Node 4 SL: {fmt(pattern['sl'])}\n"
            f"M15 TP: {fmt(pattern['tp'])} "
            f"| RR: {pattern['rr']:.2f}\n"
            f"{symmetry_text}\n"
            f"Confirmation candle: {pattern['signal_time']}"
        )

    else:

        m1_text = (
            "M1: Waiting for four consecutive "
            "counter-trend peaks/troughs. "
            "Entry requires confirmation of node 4 "
            "and valid price/time symmetry."
        )

    # --------------------------------------------------------
    # OPEN TRADE MESSAGE
    # --------------------------------------------------------

    if current:

        (
            _,
            _,
            _,
            entry,
            sl,
            tp,
            qty
        ) = current

        is_long = float(sl) < float(entry)

        floating = (
            (
                last - float(entry)
            ) / float(entry) * 100
            if is_long
            else (
                float(entry) - last
            ) / float(entry) * 100
        )

        direction = (
            "LONG" if is_long else "SHORT"
        )

        open_text = (
            f"Open paper trade: <b>{direction}</b>\n"
            f"Entry {fmt(entry)} | "
            f"SL {fmt(sl)} | "
            f"TP {fmt(tp)}\n"
            f"Last {fmt(last)} | "
            f"Floating PnL {floating:+.2f}%"
        )

        chart_trade = {
            "entry": float(entry),
            "sl": float(sl),
            "tp": float(tp)
        }

    else:

        open_text = "Open paper trade: none"

        chart_trade = None

        if (
            pattern
            and pattern.get("status") in ("LONG", "SHORT")
        ):

            chart_trade = {
                "entry": pattern["entry"],
                "sl": pattern["sl"],
                "tp": pattern["tp"]
            }

    # --------------------------------------------------------
    # FULL REPORT
    # --------------------------------------------------------

    report = (
        f"📊 <b>NDS DOUBLE HOOK MTF | {name}</b>\n"
        f"Market: {market['symbol']}\n"
        f"Last: {fmt(last)}\n\n"
        f"{m15_text}\n\n"
        f"{m1_text}\n\n"
        f"{open_text}\n\n"
        f"<b>Closed paper performance</b>\n"
        f"Trades: {stats['trades']} | "
        f"Wins: {stats['wins']} | "
        f"Losses: {stats['losses']}\n"
        f"Win rate: {stats['win_rate']:.2f}%\n"
        f"Net PnL: {stats['net_pnl']:+.4f}\n"
        f"Sum of trade PnL%: {stats['net_pct']:+.2f}%\n\n"
        f"<i>Paper trading only. No live orders.</i>"
    )

    charts = make_charts(
        name,
        m1,
        m15,
        setup,
        pattern,
        chart_trade,
        candidate
    )

    return report, charts, signal_text


# ============================================================
# MAIN
# ============================================================

def main():

    con = db_connect()

    try:

        for name, market in MARKETS.items():

            try:

                report, charts, signal = analyze_symbol(
                    con,
                    name,
                    market
                )

                telegram_send_message(report)

                for chart in charts:

                    if chart:

                        timeframe = (
                            "M15"
                            if "_m15." in str(chart)
                            else "M1 | Heikin Ashi | 150 candles"
                        )

                        telegram_send_photo(
                            chart,
                            (
                                f"NDS Double Hook MTF | "
                                f"{name} | {timeframe}"
                            )
                        )

                if signal:

                    log.info(
                        "%s",
                        signal
                    )

                    telegram_send_message(
                        f"<b>{name} SIGNAL UPDATE</b>\n{signal}"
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

                telegram_send_message(
                    (
                        f"⚠️ <b>NDS ERROR | {name}</b>\n"
                        f"{str(exc)[:700]}"
                    )
                )

    finally:

        con.close()


if __name__ == "__main__":
    main()