#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
NDS DOUBLE HOOK MTF - M15 MAIN STRUCTURE + M1 TWO-HOOK ENTRY

Filename and workflow contract preserved:
  nds_double_hook_mtf.py
  nds_double_hook.yml
  DB: nds_double_hook.sqlite3

Strategy:
  M15: identify the main swing structure from Heikin Ashi candles; calculate
       A/B/C levels, retracements, targets and invalidation from real OHLC.
  M1: detect a two-hook reversal after the M15 correction.
      M15 LONG: two successively higher M1 lows, then a closed candle above
                the highs of both hooks confirms BUY.
      M15 SHORT: two successively lower M1 highs, then a closed candle below
                 the lows of both hooks confirms SELL.
  Execution: paper trading only. No private exchange keys and no live orders.
"""

import os
import sqlite3
import logging
from datetime import datetime, timezone
from pathlib import Path

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import pandas as pd
import numpy as np

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle


# ============================================================
# CONFIG - KEEP WORKFLOW COMPATIBILITY
# ============================================================

DB_PATH = Path(os.getenv("NDS_DB_PATH", "nds_double_hook.sqlite3"))
CHART_DIR = Path("charts")
CHART_DIR.mkdir(parents=True, exist_ok=True)

MARKETS = {
    "BTC": {"kind": "spot", "symbol": "XBTUSDT", "display": "BTC / XBTUSDT"},
    "GOLD": {"kind": "futures", "symbol": "PF_XAUUSD", "display": "GOLD / PF_XAUUSD"},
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

# Main structure and entry use the original M15 / M1 timeframes.
M15_HISTORY = 700       # M15 structure history
M1_HISTORY = 700        # M1 entry / trade-management history
M1_CHART_CANDLES = 150  # Last 150 M1 candles
M15_CHART_CANDLES = 700 # Full available M15 structure history

# M15 impulse and correction filters
MIN_IMPULSE_ATR = 2.0
MIN_CORRECTION_ATR = 0.8
MIN_BEAR_CORRECTION_ATR = MIN_CORRECTION_ATR
# GOLD has a different volatility/price scale and was being filtered too
# aggressively by BTC's fixed ATR thresholds. These are independent filters.
GOLD_MIN_IMPULSE_ATR = float(os.getenv("GOLD_MIN_IMPULSE_ATR", "1.20"))
GOLD_MIN_CORRECTION_ATR = float(os.getenv("GOLD_MIN_CORRECTION_ATR", "0.40"))
RETRACE_MIN = 0.864
RETRACE_MAX = 1.0

# M1 hook detection uses two confirmed swing lows/highs.
# Pivots use PIVOT_LEFT/PIVOT_RIGHT closed candles for confirmation.
SIGNAL_LOOKBACK_MINUTES = 15
PAPER_QUANTITY = 1.0
MIN_RR = float(os.getenv("MIN_RR", "0"))
REQUEST_TIMEOUT = 25
HTTP_MAX_RETRIES = 4
HTTP_BACKOFF_FACTOR = 1.0
USER_AGENT = "NDS-Double-Hook-MTF/2.2-M15-M1"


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
    # Permanent blacklist survives history-window rollover and restarts.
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
        "SELECT last_signal_key FROM signals WHERE symbol=?", (symbol,)
    ).fetchone()
    return row[0] if row else None


def set_last_signal_key(con, symbol, key):
    con.execute("""
        INSERT INTO signals(symbol,last_signal_key) VALUES(?,?)
        ON CONFLICT(symbol) DO UPDATE SET last_signal_key=excluded.last_signal_key
    """, (symbol, key))
    con.commit()


# ============================================================
# MARKET DATA
# ============================================================

def build_http_session():
    """GET-only retry policy for transient exchange/network failures."""
    retry = Retry(
        total=HTTP_MAX_RETRIES,
        connect=HTTP_MAX_RETRIES,
        read=HTTP_MAX_RETRIES,
        status=HTTP_MAX_RETRIES,
        backoff_factor=HTTP_BACKOFF_FACTOR,
        status_forcelist=(408, 425, 429, 500, 502, 503, 504),
        allowed_methods=frozenset(["GET"]),
        respect_retry_after_header=True,
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=4, pool_maxsize=4)
    session = requests.Session()
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update({"User-Agent": USER_AGENT})
    return session


HTTP_SESSION = build_http_session()


def http_get(url, params=None):
    """Fetch market data with bounded retries; never return partial JSON."""
    try:
        response = HTTP_SESSION.get(
            url, params=params, timeout=(10, REQUEST_TIMEOUT)
        )
        response.raise_for_status()
        return response.json()
    except requests.RequestException as exc:
        raise RuntimeError(
            f"Market-data request failed after retry policy: {type(exc).__name__}: {exc}"
        ) from exc
    except ValueError as exc:
        raise RuntimeError(f"Market-data API returned invalid JSON: {exc}") from exc


def clean_closed_candles(df, interval_minutes):
    df = df.dropna(subset=["time", "open", "high", "low", "close"]).copy()
    df = df.sort_values("time").drop_duplicates("time").reset_index(drop=True)
    now = pd.Timestamp.now(tz="UTC")
    df = df[df["time"] + pd.Timedelta(minutes=interval_minutes) <= now]
    return df.reset_index(drop=True)


def fetch_spot_ohlc(pair, interval):
    data = http_get(
        "https://api.kraken.com/0/public/OHLC",
        {"pair": pair, "interval": interval}
    )
    if data.get("error"):
        raise RuntimeError(f"Kraken Spot error: {data['error']}")
    result = data.get("result", {})
    pair_key = next((k for k in result if k != "last"), None)
    if not pair_key:
        raise RuntimeError(f"No Spot OHLC returned for {pair}")
    df = pd.DataFrame(
        result[pair_key],
        columns=["time", "open", "high", "low", "close",
                 "vwap", "volume", "count"]
    )
    df = df[["time", "open", "high", "low", "close", "volume"]].copy()
    df["time"] = pd.to_datetime(
        pd.to_numeric(df["time"], errors="coerce"),
        unit="s", utc=True
    )
    for col in ["open", "high", "low", "close", "volume"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    history = M1_HISTORY if int(interval) == 1 else M15_HISTORY
    return clean_closed_candles(df, int(interval)).tail(history).reset_index(drop=True)


def fetch_futures_ohlc(symbol, resolution):
    now = int(datetime.now(timezone.utc).timestamp())
    minutes = 1 if resolution == "1m" else 15
    history = M1_HISTORY if minutes == 1 else M15_HISTORY
    start = now - history * minutes * 60
    url = f"https://futures.kraken.com/api/charts/v1/trade/{symbol}/{resolution}"
    data = http_get(url, {"from": start, "to": now})
    candles = data.get("candles")
    if candles is None and isinstance(data.get("result"), dict):
        candles = data["result"].get("candles")
    if not candles:
        raise RuntimeError(f"No Futures candles for {symbol} {resolution}")

    df = pd.DataFrame(candles)
    required = ["time", "open", "high", "low", "close"]
    if not all(c in df.columns for c in required):
        raise RuntimeError(f"Unexpected Futures format: {list(df.columns)}")
    raw_time = pd.to_numeric(df["time"], errors="coerce")
    unit = "ms" if raw_time.dropna().median() > 10**11 else "s"
    df["time"] = pd.to_datetime(raw_time, unit=unit, utc=True)
    if "volume" not in df:
        df["volume"] = 0.0
    for col in ["open", "high", "low", "close", "volume"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    return clean_closed_candles(
        df[["time", "open", "high", "low", "close", "volume"]], minutes
    ).tail(history).reset_index(drop=True)


def fetch_market_data(market):
    if market["kind"] == "spot":
        m1 = fetch_spot_ohlc(market["symbol"], 1)   # M1 entry candles
        m15 = fetch_spot_ohlc(market["symbol"], 15) # M15 main-structure candles
    else:
        m1 = fetch_futures_ohlc(market["symbol"], "1m")
        m15 = fetch_futures_ohlc(market["symbol"], "15m")
    if len(m1) < 80 or len(m15) < 80:
        raise RuntimeError(
            f"Insufficient candles: M1={len(m1)}, M15={len(m15)}"
        )
    return m1, m15


# ============================================================
# INDICATORS AND CONFIRMED SWING NODES
# ============================================================

def add_atr(df):
    out = df.copy()
    prev = out["close"].shift(1)
    tr = pd.concat([
        out["high"] - out["low"],
        (out["high"] - prev).abs(),
        (out["low"] - prev).abs()
    ], axis=1).max(axis=1)
    out["atr"] = tr.rolling(ATR_PERIOD).mean()
    return out


def find_pivots(df):
    """Fractal nodes confirmed only after PIVOT_RIGHT candles have closed."""
    highs, lows = [], []
    h = df["high"].to_numpy(dtype=float)
    l = df["low"].to_numpy(dtype=float)
    for i in range(PIVOT_LEFT, len(df) - PIVOT_RIGHT):
        hw = h[i-PIVOT_LEFT:i+PIVOT_RIGHT+1]
        lw = l[i-PIVOT_LEFT:i+PIVOT_RIGHT+1]
        if h[i] == np.max(hw) and np.sum(hw == h[i]) == 1:
            highs.append(i)
        if l[i] == np.min(lw) and np.sum(lw == l[i]) == 1:
            lows.append(i)
    return highs, lows


def ordered_nodes(df, highs, lows):
    nodes = [(i, "H", float(df.loc[i, "high"])) for i in highs]
    nodes += [(i, "L", float(df.loc[i, "low"])) for i in lows]
    nodes.sort(key=lambda x: x[0])
    # Remove consecutive same-type nodes, retaining the more extreme one.
    compact = []
    for node in nodes:
        if not compact or compact[-1][1] != node[1]:
            compact.append(node)
        else:
            old = compact[-1]
            more_extreme = (
                node[2] > old[2] if node[1] == "H" else node[2] < old[2]
            )
            if more_extreme:
                compact[-1] = node
    return compact


# ============================================================
# M15: MAIN DIRECTION + DEEP CORRECTION SETUP
# ============================================================

def m15_anchor_is_extreme_before_b(df, a_idx, b_idx, a_price, direction):
    """Require A to be the true extreme of the impulse interval A..B.

    LONG: no candle after A and through B may print a lower low than A.
    SHORT: no candle after A and through B may print a higher high than A.

    This prevents an older, weaker pivot from being selected as A when a
    more extreme swing formed before the impulse reached B.
    """
    start = int(a_idx) + 1
    end = int(b_idx)
    if start > end:
        return False
    a_price = float(a_price)
    segment = df.loc[start:end]
    if segment.empty:
        return False
    if direction == "LONG":
        return not bool((segment["low"].astype(float) < a_price).any())
    return not bool((segment["high"].astype(float) > a_price).any())


def m15_b_is_extreme_from_a_to_b(df, a_idx, b_idx, b_price, direction):
    """Require B to be the true raw-OHLC impulse extreme from A through B.

    LONG: B must be the highest real High in (A, B].
    SHORT: B must be the lowest real Low in (A, B].

    This is distinct from m15_b_is_final_impulse_extreme(), which checks
    whether price extends the impulse AFTER B. Both checks are required.
    Without this interval check, a later swing node can be incorrectly chosen
    as B even though a stronger impulse extreme occurred earlier between A
    and that node (the bug visible in the user's GOLD SHORT chart).
    """
    start = int(a_idx) + 1
    end = int(b_idx)
    if start > end or end >= len(df):
        return False
    segment = df.loc[start:end]
    if segment.empty:
        return False
    b_price = float(b_price)
    if direction == "LONG":
        extreme = float(segment["high"].astype(float).max())
    else:
        extreme = float(segment["low"].astype(float).min())
    # Use a small numerical tolerance only; do not allow a materially more
    # extreme earlier candle to be ignored.
    return bool(np.isclose(b_price, extreme, rtol=1e-10, atol=1e-10))


def m15_b_is_final_impulse_extreme(df, b_idx, b_price, direction):
    """Reject an old B if price extends the impulse beyond B later.

    LONG: after the proposed B, no closed candle may print a higher high.
    SHORT: after the proposed B, no closed candle may print a lower low.

    This is essential: a later extension means the previous B was not the
    endpoint of the main impulse. The later extreme must become the new B,
    and the correction must be measured from that newer endpoint. Raw OHLC
    is used for this validation because HA prices are synthetic.
    """
    start = int(b_idx) + 1
    if start >= len(df):
        return True
    b_price = float(b_price)
    later = df.loc[start:]
    if direction == "LONG":
        return not bool((later["high"].astype(float) > b_price).any())
    return not bool((later["low"].astype(float) < b_price).any())


def m15_setup_invalidated_after_b(df, b_idx, a_price, direction):
    """Return True if the correction reaches/passes 100% of A-B after B.

    SHORT: any later high >= A invalidates the bearish impulse/correction.
    LONG : any later low  <= A invalidates the bullish impulse/correction.

    Check every closed candle after B, not only the selected C pivot. This
    catches wick penetrations and cases where price crosses A then retreats
    before a later pivot is confirmed. A newer A/B/C structure can still be
    selected because its own B occurs after the invalidation.
    """
    start = int(b_idx) + 1
    if start >= len(df):
        return False
    a_price = float(a_price)
    if direction == "SHORT":
        return bool((df.loc[start:, "high"].astype(float) >= a_price).any())
    return bool((df.loc[start:, "low"].astype(float) <= a_price).any())


def m15_leg_is_blacklisted(con, symbol, direction, a_time, b_time):
    if con is None or not symbol:
        return False
    row = con.execute(
        """SELECT 1 FROM invalidated_m15_legs
           WHERE symbol=? AND direction=? AND a_time=? AND b_time=? LIMIT 1""",
        (symbol, direction, a_time, b_time)
    ).fetchone()
    return row is not None


def blacklist_m15_leg(con, symbol, direction, a_time, b_time, a_price, b_price):
    if con is None or not symbol:
        return
    con.execute(
        """INSERT OR IGNORE INTO invalidated_m15_legs
           (symbol, direction, a_time, b_time, a_price, b_price, invalidated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (symbol, direction, a_time, b_time, float(a_price), float(b_price),
         datetime.now(timezone.utc).isoformat())
    )
    con.commit()


def m15_atr_thresholds(symbol):
    """Return symbol-specific M15 ATR filters without weakening BTC."""
    if str(symbol or "").upper() == "GOLD":
        return GOLD_MIN_IMPULSE_ATR, GOLD_MIN_CORRECTION_ATR
    return MIN_IMPULSE_ATR, MIN_CORRECTION_ATR


def detect_m15_setup(m15, con=None, symbol=None):  # M15 main structure
    """
    LONG:
      A = confirmed swing low; B = the highest real High in (A, B] and a
      confirmed later HA swing high; C = the lowest real Low after B. B must
      remain the highest real high after B;
      any later extension above B forces selection of a newer B.
      Correction (B-C)/(B-A) must be 86.4% to less than 100%.

    SHORT:
      A = confirmed swing high; B = the lowest real Low in (A, B] and a
      confirmed later HA swing low; C = the highest real High after B. B must
      remain the lowest real low after B;
      any later extension below B forces selection of a newer B.
      Correction (C-B)/(A-B) must be 86.4% to less than 100%.

    Critical invalidation rule:
      If ANY closed candle after B reaches/passes A (including a wick),
      that A-B structure is stored in SQLite and permanently rejected.
      The blacklist survives history-window rollover and restarts.
    """
    # Keep raw OHLC for all price levels, ATR filters and wick invalidation.
    # Heikin Ashi is used only to identify the M15 swing-node locations.
    df = add_atr(m15).reset_index(drop=True)
    ha = to_heikin_ashi(df)
    pivot_df = df.copy()
    pivot_df["high"] = ha["ha_high"].to_numpy(dtype=float)
    pivot_df["low"] = ha["ha_low"].to_numpy(dtype=float)
    highs, lows = find_pivots(pivot_df)
    candidates = []
    min_impulse_atr, min_correction_atr = m15_atr_thresholds(symbol)

    # Long impulse and bearish correction
    for a in lows:
        for b in highs:
            if b <= a:
                continue
            pa, pb = float(df.loc[a, "low"]), float(df.loc[b, "high"])
            # A must remain the lowest price from A through B. If price
            # makes a lower low before B, this is not the true impulse anchor.
            if not m15_anchor_is_extreme_before_b(df, a, b, pa, "LONG"):
                continue
            # B must also be the highest real High from A through B. This
            # rejects a later HA pivot if an earlier higher impulse high was
            # already printed between A and that pivot.
            if not m15_b_is_extreme_from_a_to_b(df, a, b, pb, "LONG"):
                continue
            # B must remain the highest real-market high after it. If price
            # later extends above B, this was not the true impulse endpoint.
            if not m15_b_is_final_impulse_extreme(df, b, pb, "LONG"):
                continue
            leg = pb - pa
            atr = df.loc[a, "atr"]
            if leg <= 0 or pd.isna(atr) or atr <= 0 or leg / atr < min_impulse_atr:
                continue
            a_time_key = df.loc[a, "time"].isoformat()
            b_time_key = df.loc[b, "time"].isoformat()
            if m15_leg_is_blacklisted(con, symbol, "LONG", a_time_key, b_time_key):
                continue
            if m15_setup_invalidated_after_b(df, b, pa, "LONG"):
                blacklist_m15_leg(con, symbol, "LONG", a_time_key, b_time_key, pa, pb)
                continue
            # C is the deepest REAL low anywhere after B, not merely the
            # latest confirmed HA pivot. This prevents a lower intervening
            # wick from being ignored and understating the correction.
            correction_window = df.loc[b + 1:]
            if correction_window.empty:
                continue
            c = int(correction_window["low"].astype(float).idxmin())
            pc = float(df.loc[c, "low"])
            retr = (pb - pc) / leg
            atr_c = df.loc[c, "atr"]
            if not (RETRACE_MIN <= retr < RETRACE_MAX):
                continue
            if pd.isna(atr_c) or atr_c <= 0 or (pb-pc)/atr_c < min_correction_atr:
                continue
            # Keep a correction that is still active anywhere in the month scan.
            if len(df) - 1 - c > M15_CHART_CANDLES:
                continue
            candidates.append({
                "direction": "LONG", "a_idx": a, "b_idx": b, "c_idx": c,
                "a": pa, "b": pb, "c": pc,
                "leg_atr_ratio": leg / float(atr),
                "retracement": retr * 100,
                "target": pc + 0.864 * (pb-pc),
                "a_time": df.loc[a, "time"], "b_time": df.loc[b, "time"],
                "c_time": df.loc[c, "time"],
                "key": f"L|{df.loc[a,'time'].isoformat()}|{df.loc[b,'time'].isoformat()}|{df.loc[c,'time'].isoformat()}"
            })

    # Short impulse and bullish correction
    for a in highs:
        for b in lows:
            if b <= a:
                continue
            pa, pb = float(df.loc[a, "high"]), float(df.loc[b, "low"])
            # A must remain the highest price from A through B. If price
            # makes a higher high before B, this is not the true impulse anchor.
            if not m15_anchor_is_extreme_before_b(df, a, b, pa, "SHORT"):
                continue
            # B must also be the lowest real Low from A through B. This is
            # the missing interval check that prevents choosing a later,
            # higher low after an earlier deeper impulse low.
            if not m15_b_is_extreme_from_a_to_b(df, a, b, pb, "SHORT"):
                continue
            # B must remain the lowest real-market low after it.
            if not m15_b_is_final_impulse_extreme(df, b, pb, "SHORT"):
                continue
            leg = pa - pb
            atr = df.loc[a, "atr"]
            if leg <= 0 or pd.isna(atr) or atr <= 0 or leg / atr < min_impulse_atr:
                continue
            a_time_key = df.loc[a, "time"].isoformat()
            b_time_key = df.loc[b, "time"].isoformat()
            if m15_leg_is_blacklisted(con, symbol, "SHORT", a_time_key, b_time_key):
                continue
            if m15_setup_invalidated_after_b(df, b, pa, "SHORT"):
                blacklist_m15_leg(con, symbol, "SHORT", a_time_key, b_time_key, pa, pb)
                continue
            # C is the highest REAL high anywhere after B, not merely the
            # latest confirmed HA pivot. This is the symmetric SHORT rule.
            correction_window = df.loc[b + 1:]
            if correction_window.empty:
                continue
            c = int(correction_window["high"].astype(float).idxmax())
            pc = float(df.loc[c, "high"])
            retr = (pc - pb) / leg
            atr_c = df.loc[c, "atr"]
            if not (RETRACE_MIN <= retr < RETRACE_MAX):
                continue
            if pd.isna(atr_c) or atr_c <= 0 or (pc-pb)/atr_c < min_correction_atr:
                continue
            if len(df) - 1 - c > M15_CHART_CANDLES:
                continue
            candidates.append({
                "direction": "SHORT", "a_idx": a, "b_idx": b, "c_idx": c,
                "a": pa, "b": pb, "c": pc,
                "leg_atr_ratio": leg / float(atr),
                "retracement": retr * 100,
                "target": pc - 0.864 * (pc-pb),
                "a_time": df.loc[a, "time"], "b_time": df.loc[b, "time"],
                "c_time": df.loc[c, "time"],
                "key": f"S|{df.loc[a,'time'].isoformat()}|{df.loc[b,'time'].isoformat()}|{df.loc[c,'time'].isoformat()}"
            })

    if not candidates:
        return None
    # Prefer the newest valid structure first. Impulse size is only a
    # secondary tie-breaker; a large stale leg must not hide a newer setup.
    return max(
        candidates,
        key=lambda x: (
            x["c_idx"],
            x["b_idx"],
            x["a_idx"],
            x["leg_atr_ratio"],
            -abs(x["retracement"] - RETRACE_MIN * 100),
        ),
    )


def detect_m15_candidate(m15, con=None, symbol=None):
    """Return the newest structurally plausible A-B-C candidate for charting.

    This is diagnostic only: it never authorizes an entry. Candidates may be
    below 86.4% correction; structures at/above 100% are permanently
    blacklisted and excluded. Trading still uses detect_m15_setup() only.
    """
    # Diagnostic candidates follow the same HA swing structure as real setups.
    # Their displayed/trading prices remain actual raw OHLC values.
    df = add_atr(m15).reset_index(drop=True)
    ha = to_heikin_ashi(df)
    pivot_df = df.copy()
    pivot_df["high"] = ha["ha_high"].to_numpy(dtype=float)
    pivot_df["low"] = ha["ha_low"].to_numpy(dtype=float)
    highs, lows = find_pivots(pivot_df)
    candidates = []
    min_impulse_atr, min_correction_atr = m15_atr_thresholds(symbol)

    for direction, a_nodes, b_nodes, c_nodes in (
        ("LONG", lows, highs, lows),
        ("SHORT", highs, lows, highs),
    ):
        for a in a_nodes:
            for b in b_nodes:
                if b <= a:
                    continue
                pa = float(df.loc[a, "low"] if direction == "LONG" else df.loc[a, "high"])
                pb = float(df.loc[b, "high"] if direction == "LONG" else df.loc[b, "low"])
                if not m15_anchor_is_extreme_before_b(df, a, b, pa, direction):
                    continue
                # B must be the true impulse extreme in the full A-to-B
                # interval, not merely a later confirmed HA pivot.
                if not m15_b_is_extreme_from_a_to_b(df, a, b, pb, direction):
                    continue
                # Never keep an obsolete B after a later impulse extension.
                if not m15_b_is_final_impulse_extreme(df, b, pb, direction):
                    continue
                leg = (pb-pa) if direction == "LONG" else (pa-pb)
                atr_a = df.loc[a, "atr"]
                if leg <= 0 or pd.isna(atr_a) or atr_a <= 0 or leg/atr_a < min_impulse_atr:
                    continue
                a_key = df.loc[a, "time"].isoformat()
                b_key = df.loc[b, "time"].isoformat()
                if m15_leg_is_blacklisted(con, symbol, direction, a_key, b_key):
                    continue
                if m15_setup_invalidated_after_b(df, b, pa, direction):
                    blacklist_m15_leg(con, symbol, direction, a_key, b_key, pa, pb)
                    continue
                correction_window = df.loc[b + 1:]
                if correction_window.empty:
                    continue
                # Always use the most extreme raw OHLC correction price after B.
                # HA pivots identify A/B, but must not hide an intervening wick.
                if direction == "LONG":
                    c = int(correction_window["low"].astype(float).idxmin())
                    pc = float(df.loc[c, "low"])
                else:
                    c = int(correction_window["high"].astype(float).idxmax())
                    pc = float(df.loc[c, "high"])
                # Diagnostic chart candidates retain the true correction
                # extreme even when it is older than the active-setup window.
                retr = ((pb-pc)/leg) if direction == "LONG" else ((pc-pb)/leg)
                # At 100% the A-B impulse is invalid, regardless of later recovery.
                if retr >= RETRACE_MAX:
                    blacklist_m15_leg(con, symbol, direction, a_key, b_key, pa, pb)
                    continue
                if retr <= 0:
                    continue
                atr_c = df.loc[c, "atr"]
                corr_range = (pb-pc) if direction == "LONG" else (pc-pb)
                if pd.isna(atr_c) or atr_c <= 0 or corr_range/atr_c < min_correction_atr:
                    continue
                target = (pc + 0.864*corr_range) if direction == "LONG" else (pc - 0.864*corr_range)
                candidates.append({
                    "direction": direction, "a_idx": a, "b_idx": b, "c_idx": c,
                    "a": pa, "b": pb, "c": pc,
                    "leg_atr_ratio": leg/float(atr_a),
                    "retracement": retr*100,
                    "target": target, "a_time": df.loc[a,"time"],
                    "b_time": df.loc[b,"time"], "c_time": df.loc[c,"time"],
                })
    return max(
        candidates,
        key=lambda x: (
            x["c_idx"],
            x["b_idx"],
            x["a_idx"],
            0 if RETRACE_MIN * 100 <= x["retracement"] < RETRACE_MAX * 100 else 1,
            x.get("leg_atr_ratio", 0.0),
            -abs(x["retracement"] - RETRACE_MIN * 100),
        ),
    ) if candidates else None


def detect_m15_lawful_hook(m15, structure=None):
    """Always return the newest M15 positive/negative return-hook candidate.

    LONG: N1 is a low/flag waist; node 1 is a later low above N1;
          N2 and N3 are later lows below N1.
    SHORT: exact inverse using highs.
    Partial formations are returned as DEVELOPING rather than disappearing.
    Detection is independent of whether the M15 A-B-C trade setup is valid.
    """
    if m15 is None or m15.empty:
        return None

    df = m15.reset_index(drop=True).copy()
    ha = to_heikin_ashi(df)
    pivot_df = df.copy()
    pivot_df["high"] = ha["ha_high"].to_numpy(dtype=float)
    pivot_df["low"] = ha["ha_low"].to_numpy(dtype=float)
    highs, lows = find_pivots(pivot_df)

    candidates = []
    for direction, pivots, col in (
        ("LONG", lows, "low"),
        ("SHORT", highs, "high"),
    ):
        anchors = [(int(i), float(df.loc[i, col]), "PIVOT") for i in pivots]
        if structure and structure.get("direction") == direction:
            ci = int(structure["c_idx"])
            cp = float(structure["c"])
            anchors.append((ci, cp, "ABC_C"))

        # Evaluate every possible waist. The latest formed node in the
        # sequence determines recency, not the age/size of the old impulse.
        for anchor_idx, n1, anchor_source in anchors:
            later = [(int(i), float(df.loc[i, col])) for i in pivots
                     if int(i) > anchor_idx]
            first = None
            second = None
            third = None

            for item in later:
                i, value = item
                qualifies = value > n1 if direction == "LONG" else value < n1
                if qualifies:
                    first = item
                    break

            if first is not None:
                for item in later:
                    if item[0] <= first[0]:
                        continue
                    qualifies = item[1] < n1 if direction == "LONG" else item[1] > n1
                    if qualifies:
                        second = item
                        break

            if second is not None:
                for item in later:
                    if item[0] <= second[0]:
                        continue
                    qualifies = item[1] < n1 if direction == "LONG" else item[1] > n1
                    if qualifies:
                        third = item
                        break

            last_idx = (third or second or first or (anchor_idx, n1))[0]
            first_price = first[1] if first else None
            second_price = second[1] if second else None
            third_price = third[1] if third else None
            ratio = None
            if first is not None and third is not None:
                denominator = abs(first[1] - n1)
                numerator = abs(first[1] - third[1])
                ratio = numerator / denominator * 100.0 if denominator else 0.0

            complete = third is not None
            in_range = complete and ratio is not None and 86.4 <= ratio < 100.0
            status = "VALID" if in_range else ("OUT_OF_RANGE" if complete else "DEVELOPING")
            candidates.append({
                "direction": direction, "n1_idx": anchor_idx, "n1": n1,
                "node1_idx": first[0] if first else None, "node1": first_price,
                "n2_idx": second[0] if second else None, "n2": second_price,
                "n3_idx": third[0] if third else None, "n3": third_price,
                "ratio": ratio, "status": status, "last_idx": last_idx,
                "anchor_source": anchor_source,
            })

    if not candidates:
        return None

    # Prefer the most recently progressed positive or negative hook.
    # A completed hook wins only when its last node is equally recent.
    return max(candidates, key=lambda x: (
        x["last_idx"], 1 if x["status"] == "VALID" else 0,
        x["n1_idx"]
    ))


# ============================================================
# M1: TWO-HOOK COUNTER-TREND REVERSAL
# ============================================================

def detect_flag123(m1, setup=None):
    """Continuously detect and chart M1 two-hook patterns, with or without M15.

    If a valid M15 setup exists, only its direction is considered and a closed
    M1 breakout can become a trade signal. Without a valid M15 setup, both
    directions are scanned and hooks/breakouts remain diagnostic only.

    LONG hooks: L1-H1-L2-H2-L3, with L1 < L2 < L3.
    SHORT hooks: H1-L1-H2-L2-H3, with H1 > H2 > H3.
    Each hook endpoint must cover 50%-100% of its own start-to-apex/trough
    distance. Wicks beyond the second endpoint are allowed; a CLOSE beyond it
    invalidates the pair.
    """
    if m1 is None or m1.empty:
        return None

    df = m1.reset_index(drop=True).copy()
    highs, lows = find_pivots(df)
    nodes = ordered_nodes(df, highs, lows)
    # M1 monitoring is independent of M15: never hide hooks merely because
    # their pivots began before the current M15 correction point. For safety,
    # only a hook pair formed after M15 C may authorize a trade (checked below).
    visible_start = max(0, len(df) - M1_CHART_CANDLES)
    nodes = [n for n in nodes if int(n[0]) >= visible_start]

    # Build a display-only inventory of every directional M1 hook.
    # This runs regardless of M15 setup and does not affect trade validation.
    all_hooks = []
    for k in range(max(0, len(nodes) - 2)):
        trio = nodes[k:k+3]
        if len(trio) != 3:
            continue
        idxs3 = [int(n[0]) for n in trio]
        types3 = [n[1] for n in trio]
        prices3 = [float(n[2]) for n in trio]
        if types3 == ["L", "H", "L"] and prices3[2] > prices3[0]:
            ratio = ((prices3[1] - prices3[2]) / (prices3[1] - prices3[0])
                     if prices3[1] > prices3[0] else 0.0)
            all_hooks.append({
                "direction": "LONG", "node_indices": idxs3,
                "node_prices": prices3, "node_types": types3,
                "hook_ratio": ratio * 100.0
            })
        elif types3 == ["H", "L", "H"] and prices3[2] < prices3[0]:
            ratio = ((prices3[2] - prices3[1]) / (prices3[0] - prices3[1])
                     if prices3[0] > prices3[1] else 0.0)
            all_hooks.append({
                "direction": "SHORT", "node_indices": idxs3,
                "node_prices": prices3, "node_types": types3,
                "hook_ratio": ratio * 100.0
            })

    correction_time = pd.Timestamp(setup["c_time"]) if setup is not None else None
    # Always monitor both hook directions. A breakout can authorize an entry
    # only when its direction agrees with the active M15 setup.
    directions = ["LONG", "SHORT"]
    if len(nodes) < 5:
        return {
            "status": "MONITORING", "direction": "BOTH",
            "all_patterns": [], "all_hooks": all_hooks
        }

    cutoff = pd.Timestamp.now(tz="UTC") - pd.Timedelta(minutes=SIGNAL_LOOKBACK_MINUTES)
    waiting, diagnostic_breakouts, candidates = [], [], []

    for direction in directions:
        for k in range(len(nodes) - 4):
            seq = nodes[k:k+5]
            idxs = [int(n[0]) for n in seq]
            types = [n[1] for n in seq]
            prices = [float(n[2]) for n in seq]
            if any(idxs[j] >= idxs[j+1] for j in range(4)):
                continue

            if direction == "LONG":
                if types != ["L", "H", "L", "H", "L"]:
                    continue
                low1, peak1, low2, peak2, low3 = prices
                if not (low2 > low1 and low3 > low2):
                    continue
                # Positive hook: percentage of the rise from the starting low to the
                # peak that is given back during the downward return leg.
                hook1_ratio = (peak1-low2)/(peak1-low1) if peak1 > low1 else 0.0
                hook2_ratio = (peak2-low3)/(peak2-low2) if peak2 > low2 else 0.0
                break_level = max(peak1, peak2)
                stop = min(low1, low2, low3)
                second_hook_endpoint = low3
                labels = ["HOOK 1 START", "HOOK 1 PEAK", "HOOK 1 END / HOOK 2 START",
                          "HOOK 2 PEAK", "HOOK 2 END"]
            else:
                if types != ["H", "L", "H", "L", "H"]:
                    continue
                high1, trough1, high2, trough2, high3 = prices
                if not (high2 < high1 and high3 < high2):
                    continue
                # Negative hook: percentage of the fall from the starting high to the
                # trough that is recovered during the upward return leg.
                hook1_ratio = (high2-trough1)/(high1-trough1) if high1 > trough1 else 0.0
                hook2_ratio = (high3-trough2)/(high2-trough2) if high2 > trough2 else 0.0
                break_level = min(trough1, trough2)
                stop = max(high1, high2, high3)
                second_hook_endpoint = high3
                labels = ["HOOK 1 START", "HOOK 1 TROUGH", "HOOK 1 END / HOOK 2 START",
                          "HOOK 2 TROUGH", "HOOK 2 END"]

            if not (0.50 <= hook1_ratio <= 1.00 and 0.50 <= hook2_ratio <= 1.00):
                continue

            target = float(setup["target"]) if setup is not None else None
            pattern = {
                "direction": direction, "node_labels": labels,
                "node_indices": idxs, "node_prices": prices, "node_types": types,
                "hook_ratios": [hook1_ratio*100, hook2_ratio*100],
                "n1_idx": idxs[0], "n2_idx": idxs[1], "n3_idx": idxs[2],
                "n4_idx": idxs[3], "n5_idx": idxs[4],
                "n1": prices[0], "n2": prices[1], "n3": prices[2],
                "n4": prices[3], "n5": prices[4],
                "hook1_price": prices[0], "hook2_price": prices[2],
                "trigger_idx": idxs[4], "trigger_level": float(break_level),
                "sl": float(stop), "tp": target, "status": "WAIT_BREAKOUT",
                "formed_after_m15_c": (
                    correction_time is None or
                    pd.Timestamp(df.loc[idxs[0], "time"]) >= correction_time
                ),
            }
            if setup is not None:
                pattern["setup_key"] = setup.get("key") or (
                    f"{direction}|{pd.Timestamp(setup['a_time']).isoformat()}|"
                    f"{pd.Timestamp(setup['b_time']).isoformat()}|"
                    f"{pd.Timestamp(setup['c_time']).isoformat()}"
                )

            # The second hook endpoint is node 5. Only closes after that node
            # invalidate it; wick penetration alone is deliberately ignored.
            invalidated = False
            breakout_row = None
            for j in range(idxs[4] + 1, len(df)):
                close = float(df.loc[j, "close"])
                if direction == "LONG" and close < second_hook_endpoint:
                    invalidated = True
                    break
                if direction == "SHORT" and close > second_hook_endpoint:
                    invalidated = True
                    break
                broke = close > break_level if direction == "LONG" else close < break_level
                if broke:
                    breakout_row = j
                    break
            if invalidated:
                continue

            if breakout_row is not None:
                breakout_time = pd.Timestamp(df.loc[breakout_row, "time"])
                entry = float(df.loc[breakout_row, "close"])
                if setup is None or direction != setup["direction"]:
                    diagnostic = dict(pattern)
                    diagnostic.update({"status": "BREAKOUT_ONLY", "entry": entry,
                                       "breakout_idx": breakout_row,
                                       "signal_time": df.loc[breakout_row, "time"]})
                    diagnostic_breakouts.append(diagnostic)
                elif (breakout_time >= cutoff and
                      pattern.get("formed_after_m15_c", False)):
                    if direction == "LONG":
                        valid_levels = stop < entry < target
                        risk, reward = entry-stop, target-entry
                    else:
                        valid_levels = target < entry < stop
                        risk, reward = stop-entry, entry-target
                    if valid_levels:
                        rr = reward/risk if risk > 0 else 0.0
                        if rr >= MIN_RR:
                            confirmed = dict(pattern)
                            confirmed.update({"entry": entry, "sl": stop, "tp": target,
                                "rr": rr, "signal_time": df.loc[breakout_row, "time"],
                                "signal_idx": breakout_row, "breakout_idx": breakout_row,
                                "status": direction})
                            candidates.append(confirmed)

            waiting.append(pattern)

    # Preserve every detected M1 pattern for charting; this does not change
    # which single pattern is selected for signal/status reporting.
    all_by_key = {}
    for item in waiting + diagnostic_breakouts:
        key = (item.get("direction"), tuple(item.get("node_indices", [])))
        all_by_key[key] = item
    for item in candidates:
        key = (item.get("direction"), tuple(item.get("node_indices", [])))
        all_by_key[key] = item
    all_patterns = list(all_by_key.values())

    def with_all_patterns(selected):
        if selected is not None:
            selected = dict(selected)
            selected["all_patterns"] = all_patterns
            selected["all_hooks"] = all_hooks
        return selected

    if candidates:
        return with_all_patterns(max(candidates, key=lambda x: x["signal_idx"]))
    # With an active M15 setup, keep showing the matching-direction hook
    # structure rather than letting an opposite-direction diagnostic event
    # hide it on the chart.
    if setup is not None and waiting:
        matching = [x for x in waiting if x["direction"] == setup["direction"]]
        if matching:
            return with_all_patterns(max(matching, key=lambda x: x["n5_idx"]))
    if diagnostic_breakouts:
        return with_all_patterns(max(diagnostic_breakouts, key=lambda x: x["breakout_idx"]))
    if waiting:
        return with_all_patterns(max(waiting, key=lambda x: x["n5_idx"]))
    # Keep a chart payload even when no complete two-hook setup exists.
    # The chart can still display every independently detected M1 hook.
    return {
        "status": "MONITORING", "direction": "BOTH",
        "all_patterns": all_patterns, "all_hooks": all_hooks
    }


# ============================================================
# PAPER TRADE MANAGEMENT
# ============================================================

def close_trade(con, trade_id, exit_time, exit_price, result):
    row = con.execute(
        "SELECT entry, quantity FROM trades WHERE id=?", (trade_id,)
    ).fetchone()
    if not row:
        return
    entry, quantity = float(row[0]), float(row[1])
    # Existing table stores signed PnL. Direction is recovered from entry/SL:
    trade = con.execute(
        "SELECT stop_loss FROM trades WHERE id=?", (trade_id,)
    ).fetchone()
    is_long = float(trade[0]) < entry
    pnl = ((exit_price-entry) if is_long else (entry-exit_price))*quantity
    pnl_pct = (((exit_price-entry)/entry) if is_long else ((entry-exit_price)/entry))*100
    con.execute("""
        UPDATE trades SET status='CLOSED', exit_time=?, exit_price=?,
        pnl=?, pnl_pct=?, result=? WHERE id=?
    """, (str(exit_time), exit_price, pnl, pnl_pct, result, trade_id))
    con.commit()


def manage_open_trade(con, symbol, m1):
    trade = get_open_trade(con, symbol)
    if not trade:
        return None
    trade_id, setup_key, signal_time, entry, sl, tp, quantity = trade
    entry, sl, tp, quantity = map(float, (entry, sl, tp, quantity))
    is_long = sl < entry
    after = m1[m1["time"] > pd.Timestamp(signal_time)]

    for _, candle in after.iterrows():
        if is_long:
            hit_sl = float(candle["low"]) <= sl
            hit_tp = float(candle["high"]) >= tp
        else:
            hit_sl = float(candle["high"]) >= sl
            hit_tp = float(candle["low"]) <= tp

        # Conservative assumption if both levels trade in one candle.
        if hit_sl:
            close_trade(con, trade_id, candle["time"], sl, "LOSS")
            return {"closed": True, "result": "LOSS", "exit": sl}
        if hit_tp:
            close_trade(con, trade_id, candle["time"], tp, "WIN")
            return {"closed": True, "result": "WIN", "exit": tp}

    last = float(m1.iloc[-1]["close"])
    signed_pct = ((last-entry)/entry*100) if is_long else ((entry-last)/entry*100)
    signed_pnl = ((last-entry) if is_long else (entry-last))*quantity
    return {
        "closed": False, "direction": "LONG" if is_long else "SHORT",
        "entry": entry, "sl": sl, "tp": tp, "last": last,
        "floating_pnl": signed_pnl, "floating_pct": signed_pct
    }


def open_paper_trade(con, symbol, signal):
    con.execute("""
        INSERT INTO trades
        (symbol, setup_key, signal_time, entry, stop_loss, take_profit,
         quantity, status)
        VALUES(?,?,?,?,?,?,?,'OPEN')
    """, (
        symbol, signal["setup_key"], signal["signal_time"].isoformat(),
        signal["entry"], signal["sl"], signal["tp"], PAPER_QUANTITY
    ))
    con.commit()


def performance_stats(con, symbol):
    rows = con.execute("""
        SELECT result, pnl, pnl_pct FROM trades
        WHERE symbol=? AND status='CLOSED'
    """, (symbol,)).fetchall()
    wins = sum(1 for r in rows if r[0] == "WIN")
    losses = sum(1 for r in rows if r[0] == "LOSS")
    total = wins + losses
    return {
        "trades": total, "wins": wins, "losses": losses,
        "win_rate": wins/total*100 if total else 0.0,
        "net_pnl": sum(float(r[1] or 0) for r in rows),
        "net_pct": sum(float(r[2] or 0) for r in rows)
    }


# ============================================================
# CHARTS: M15 MONTH STRUCTURE + M15 HEIKIN ASHI ENTRY VIEW
# ============================================================

def to_heikin_ashi(df):
    """Return a display-only Heikin Ashi copy; trading calculations stay on OHLC."""
    out = df.copy().reset_index(drop=True)
    ha_close = (out["open"] + out["high"] + out["low"] + out["close"]) / 4.0
    ha_open = np.zeros(len(out), dtype=float)
    if len(out):
        ha_open[0] = (float(out.loc[0, "open"]) + float(out.loc[0, "close"])) / 2.0
        for i in range(1, len(out)):
            ha_open[i] = (ha_open[i-1] + float(ha_close.iloc[i-1])) / 2.0
    out["ha_open"] = ha_open
    out["ha_close"] = ha_close
    out["ha_high"] = pd.concat(
        [out["high"], pd.Series(ha_open), ha_close], axis=1
    ).max(axis=1)
    out["ha_low"] = pd.concat(
        [out["low"], pd.Series(ha_open), ha_close], axis=1
    ).min(axis=1)
    return out


def draw_candles(ax, df, open_col="open", high_col="high", low_col="low",
                 close_col="close", width=0.88, wick_width=1.9):
    """Draw thick, high-contrast candles on evenly spaced x coordinates."""
    for i, row in df.iterrows():
        o, h, l, c = map(float, (
            row[open_col], row[high_col], row[low_col], row[close_col]
        ))
        color = "#159447" if c >= o else "#d52b35"
        ax.vlines(i, l, h, color=color, linewidth=wick_width, zorder=2)
        body_height = max(abs(c-o), max(h-l, 1e-9)*0.035)
        ax.add_patch(Rectangle(
            (i-width/2, min(o, c)), width, body_height,
            facecolor=color, edgecolor=color, linewidth=0.85, zorder=3
        ))


def style_time_axis(ax, df, tick_count=12):
    step = max(1, int(np.ceil(len(df) / tick_count)))
    ticks = list(range(0, len(df), step))
    if len(df) - 1 not in ticks:
        ticks.append(len(df)-1)
    ax.set_xticks(ticks)
    ax.set_xticklabels(
        [pd.Timestamp(df.loc[i, "time"]).strftime("%m-%d %H:%M") for i in ticks],
        fontsize=9, rotation=0
    )
    ax.grid(True, alpha=0.22, linewidth=0.8)
    ax.margins(x=0.015)


def make_m15_chart(name, m15, setup=None, candidate=None, lawful_hook=None):
    """M15 Heikin Ashi structure chart with A/B/C and correction levels."""
    if m15.empty:
        return None

    structure = setup if setup else candidate
    # Calculate HA recursively over the COMPLETE fetched M15 history first.
    # Show the full available M15 structure history so A, B and C remain visible.
    ha_all = to_heikin_ashi(m15.reset_index(drop=True))
    left = max(0, len(ha_all) - M15_CHART_CANDLES)
    df = ha_all.iloc[left:].reset_index(drop=True).copy()

    if df.empty:
        return None
    fig, ax = plt.subplots(figsize=(30, 14), dpi=220)
    fig.patch.set_facecolor("white")
    ax.set_facecolor("#fbfcfe")
    draw_candles(ax, df, open_col="ha_open", high_col="ha_high",
                 low_col="ha_low", close_col="ha_close", width=0.76, wick_width=1.65)

    if structure:
        direction = structure.get("direction", "")
        points = [("A", structure["a_idx"], structure["a"], "#2563eb", "bottom"),
                  ("B", structure["b_idx"], structure["b"], "#0f766e", "top"),
                  ("C", structure["c_idx"], structure["c"], "#d97706", "bottom" if direction == "LONG" else "top")]
        for label, raw_idx, price, color, valign in points:
            x = int(raw_idx)-left
            if 0 <= x < len(df):
                # Marker and label use the actual market level for this HA-identified node.
                marker_y = float(price)
                ax.scatter([x], [marker_y], s=95, color=color, edgecolors="white", linewidths=1.5, zorder=7)
                ax.annotate(f"{label}\n{float(price):,.2f}", (x, marker_y),
                    xytext=(0, -22 if valign == "bottom" else 14), textcoords="offset points",
                    ha="center", va="center", fontsize=12, fontweight="bold",
                    bbox={"boxstyle":"round,pad=0.30", "fc":"white", "ec":color, "lw":1.2, "alpha":0.97}, zorder=8)

        ax.plot([int(structure["a_idx"])-left, int(structure["b_idx"])-left],
                [float(structure["a"]), float(structure["b"])],
                color="#64748b", linewidth=2.0, linestyle="--", label="Main impulse A → B", zorder=4)
        ax.plot([int(structure["b_idx"])-left, int(structure["c_idx"])-left],
                [float(structure["b"]), float(structure["c"])],
                color="#d97706", linewidth=2.0, linestyle="-.", label="Correction B → C", zorder=4)
        target = float(structure["target"])
        ax.axhline(target, color="#2563eb", linestyle=":", linewidth=2.2,
                   label=f"86.4% correction-leg target  {target:,.2f}")

        # Show where the main A-B impulse has retraced 86.4%, plus the A-level
        # that represents the 100% invalidation boundary.
        a_price = float(structure["a"])
        b_price = float(structure["b"])
        if direction == "LONG":
            threshold_864 = b_price - 0.864 * (b_price - a_price)
        else:
            threshold_864 = b_price + 0.864 * (a_price - b_price)
        ax.axhline(threshold_864, color="#7c3aed", linestyle="--", linewidth=1.8,
                   label=f"86.4% main-leg correction threshold  {threshold_864:,.2f}")
        ax.axhline(a_price, color="#dc2626", linestyle="-", linewidth=1.35, alpha=0.85,
                   label=f"100% invalidation (A)  {a_price:,.2f}")
        status = "VALID SETUP" if setup else "CANDIDATE ONLY - NOT VALID FOR ENTRY"
        ax.set_title(f"NDS DOUBLE HOOK MTF | {name} | M15 | HEIKIN ASHI | {direction} | {status}",
                     fontsize=19, fontweight="bold", pad=18)
        ax.text(0.99, 0.98, f"Correction: {float(structure['retracement']):.2f}%",
                transform=ax.transAxes, ha="right", va="top", fontsize=14, fontweight="bold",
                bbox={"boxstyle":"round,pad=0.35", "fc":"white", "ec":"#64748b", "alpha":0.95})
        y_values = [float(df["ha_low"].min()), float(df["ha_high"].max()),
                    float(structure["a"]), float(structure["b"]), float(structure["c"]),
                    target, threshold_864]
    else:
        ax.set_title(f"NDS DOUBLE HOOK MTF | {name} | M15 | HEIKIN ASHI | NO CANDIDATE FOUND",
                     fontsize=19, fontweight="bold", pad=18)
        ax.text(0.5, 0.96, "No valid A-B-C trade setup; M15 hooks are still monitored",
                transform=ax.transAxes, ha="center", va="top", fontsize=11,
                bbox={"boxstyle":"round,pad=0.35", "fc":"white", "ec":"#64748b"})
        y_values = [float(df["ha_low"].min()), float(df["ha_high"].max())]

    # Always plot the newest M15 hook, even when there is no A-B-C candidate.
    if lawful_hook:
        hook_points = [
            ("N1", lawful_hook.get("n1_idx"), lawful_hook.get("n1")),
            ("1", lawful_hook.get("node1_idx"), lawful_hook.get("node1")),
            ("N2", lawful_hook.get("n2_idx"), lawful_hook.get("n2")),
            ("N3", lawful_hook.get("n3_idx"), lawful_hook.get("n3")),
        ]
        hook_color = "#16a34a" if lawful_hook["direction"] == "LONG" else "#dc2626"
        hook_x, hook_y = [], []
        for label, raw_idx, price in hook_points:
            if raw_idx is None or price is None:
                continue
            x = int(raw_idx) - left
            if 0 <= x < len(df):
                hook_x.append(x)
                hook_y.append(float(price))
                ax.scatter([x], [float(price)], s=145, marker="D",
                           color=hook_color, edgecolors="white", linewidths=1.5, zorder=10)
                ax.annotate(f"{label}\\n{float(price):,.2f}", (x, float(price)),
                            xytext=(0, 20 if label in ("N1", "N2") else -25),
                            textcoords="offset points", ha="center", fontsize=11,
                            fontweight="bold",
                            bbox={"boxstyle":"round,pad=0.25", "fc":"white",
                                  "ec":hook_color, "lw":1.2}, zorder=11)
        if len(hook_x) > 1:
            ax.plot(hook_x, hook_y, color=hook_color, linewidth=2.2,
                    linestyle="--", marker="o", zorder=9,
                    label=f"Newest {lawful_hook['direction']} M15 hook")
        ratio_text = (f"{lawful_hook['ratio']:.2f}%"
                      if lawful_hook.get("ratio") is not None else "forming")
        ax.text(0.01, 0.97,
                f"NEWEST M15 {lawful_hook['direction']} HOOK | {lawful_hook['status']} | "
                f"Return: {ratio_text}",
                transform=ax.transAxes, ha="left", va="top", fontsize=12,
                fontweight="bold",
                bbox={"boxstyle":"round,pad=0.35", "fc":"white",
                      "ec":hook_color, "alpha":0.96}, zorder=12)
        y_values.extend(hook_y)

    low_y, high_y = min(y_values), max(y_values)
    pad = max((high_y-low_y)*0.10, abs(high_y)*0.0004)
    ax.set_ylim(low_y-pad, high_y+pad)
    ax.set_xlim(-1, len(df))
    style_time_axis(ax, df, tick_count=16)
    ax.set_ylabel("Heikin Ashi price", fontsize=14)
    ax.set_xlabel("UTC time", fontsize=13)
    handles, labels = ax.get_legend_handles_labels()
    if handles:
        ax.legend(loc="upper left", fontsize=11, framealpha=0.97, ncol=2)
    ax.tick_params(axis="both", labelsize=11)
    fig.tight_layout()
    path = CHART_DIR / f"nds_{name.lower()}_m15.png"
    fig.savefig(path, dpi=220, bbox_inches="tight")
    plt.close(fig)
    return path


def make_m1_chart(name, m1, setup=None, pattern=None, trade=None):
    """Large, zoomed M1 entry chart with the last 150 Heikin Ashi candles."""
    if m1.empty:
        return None

    ha_all = to_heikin_ashi(m1.reset_index(drop=True))
    offset = max(0, len(ha_all) - M1_CHART_CANDLES)
    df = ha_all.tail(M1_CHART_CANDLES).reset_index(drop=True).copy()
    if df.empty:
        return None

    fig, ax = plt.subplots(figsize=(25, 12), dpi=200)
    fig.patch.set_facecolor("white")
    ax.set_facecolor("#ffffff")
    draw_candles(
        ax, df, open_col="ha_open", high_col="ha_high", low_col="ha_low",
        close_col="ha_close", width=0.90, wick_width=2.0
    )

    # Draw every independently detected positive and negative M1 hook.
    # This section also runs when no complete two-hook setup is selected.
    if pattern:
        from matplotlib.patches import Arc
        for hook in pattern.get("all_hooks", []):
            idxs3 = hook.get("node_indices", [])
            prices3 = hook.get("node_prices", [])
            if len(idxs3) != 3 or len(prices3) != 3:
                continue
            xs3 = [int(i) - offset for i in idxs3]
            if not all(0 <= x < len(df) for x in xs3) or xs3[2] <= xs3[0]:
                continue
            is_long_hook = hook.get("direction") == "LONG"
            hook_color = "#00a651" if is_long_hook else "#e11d48"
            x1, x2 = xs3[0], xs3[2]
            segment = df.iloc[x1:x2 + 1]
            candle_span = max(float(df["ha_high"].max()-df["ha_low"].min()), 1e-8)
            local_span = max(float(segment["ha_high"].max()-segment["ha_low"].min()),
                             candle_span * 0.045, 1e-8)
            arc_height = local_span * 1.15
            endpoint_y = float(prices3[1])
            if is_long_hook:
                center_y = endpoint_y - arc_height * 0.48
                theta1, theta2 = 0, 180
                node_label = "POSITIVE HOOK"
            else:
                center_y = endpoint_y + arc_height * 0.48
                theta1, theta2 = 180, 360
                node_label = "NEGATIVE HOOK"
            ax.add_patch(Arc(
                ((x1+x2)/2.0, center_y), width=max(x2-x1, 1.0),
                height=arc_height, angle=0, theta1=theta1, theta2=theta2,
                color=hook_color, linewidth=3.0, alpha=0.88, zorder=5
            ))
            ax.plot(xs3, prices3, color=hook_color, linewidth=1.8,
                    linestyle="--", marker="o", markersize=5.5,
                    markeredgecolor="white", markeredgewidth=0.8, zorder=6)
            ax.annotate(
                f"{node_label} | {hook.get('hook_ratio', 0.0):.0f}%",
                (xs3[1], float(prices3[1])),
                xytext=(0, 20 if is_long_hook else -24),
                textcoords="offset points", ha="center", va="center",
                fontsize=8.5, fontweight="bold", color=hook_color,
                bbox={"boxstyle":"round,pad=0.25", "fc":"white",
                      "ec":hook_color, "lw":1.2, "alpha":0.96}, zorder=9
            )

        # Draw ALL complete two-hook patterns as a lighter overlay too.
        for item in pattern.get("all_patterns", [pattern]):
            idxs = item.get("node_indices", [])
            prices_all = item.get("node_prices", [])
            if len(idxs) != 5 or len(prices_all) != 5:
                continue
            xs = [int(i) - offset for i in idxs]
            if not all(0 <= x < len(df) for x in xs):
                continue
            is_long = item.get("direction") == "LONG"
            color_all = "#16a34a" if is_long else "#dc2626"
            for left_i, right_i, apex_i in ((0, 2, 1), (2, 4, 3)):
                x1, x2 = xs[left_i], xs[right_i]
                if x2 <= x1:
                    continue
                segment = df.iloc[x1:x2 + 1]
                seg_low = float(segment["ha_low"].min())
                seg_high = float(segment["ha_high"].max())
                span_all = max(seg_high-seg_low,
                               float(df["ha_high"].max()-df["ha_low"].min())*0.025, 1e-8)
                height_all = span_all * 1.05
                apex_y_all = float(prices_all[apex_i])
                if is_long:
                    center_y_all = apex_y_all - height_all * 0.48
                    theta1_all, theta2_all = 0, 180
                else:
                    center_y_all = apex_y_all + height_all * 0.48
                    theta1_all, theta2_all = 180, 360
                ax.add_patch(Arc(
                    ((x1+x2)/2.0, center_y_all),
                    width=max(x2-x1, 1.0), height=height_all,
                    angle=0, theta1=theta1_all, theta2=theta2_all,
                    color=color_all, linewidth=1.35, alpha=0.22, zorder=2.2
                ))
            ax.plot(xs, [float(v) for v in prices_all],
                    color=color_all, linewidth=0.75, linestyle=":",
                    marker=".", markersize=2.0, alpha=0.25, zorder=2.3)

    # Draw the selected hook pattern with stronger styling and labels.
    # Monitoring-only payloads have no selected breakout level to annotate.
    if pattern and pattern.get("status") != "MONITORING":
        from matplotlib.patches import Arc
        labels = pattern.get("node_labels", [])
        indices = pattern.get("node_indices", [])
        prices = pattern.get("node_prices", [])
        node_types = pattern.get("node_types", [])
        hook_x = [int(i) - offset for i in indices]
        arc_color = "#16a34a" if pattern.get("direction") == "LONG" else "#dc2626"

        if len(hook_x) >= 4 and len(prices) >= 4 and all(-1 <= x < len(df) for x in hook_x):
            # Two arcs span L1-to-L2 and L2-to-L3 (or H1-to-H2-to-H3).
            # The intermediate pivot is the measured apex/trough.
            for left_i, right_i, apex_i in ((0, 2, 1), (2, 4, 3)):
                x1, x2 = hook_x[left_i], hook_x[right_i]
                if x1 < 0 or x2 >= len(df) or x2 <= x1:
                    continue
                segment = df.iloc[x1:x2 + 1]
                seg_low = float(segment["ha_low"].min())
                seg_high = float(segment["ha_high"].max())
                span = max(seg_high - seg_low, float(df["ha_high"].max() - df["ha_low"].min()) * 0.035, 1e-8)
                center_x = (x1 + x2) / 2.0
                width = max(x2 - x1, 1.0)
                height = span * 1.25
                apex_y = float(prices[apex_i])
                # Keep the visual arch anchored to the detected price apex.
                if pattern.get("direction") == "LONG":
                    center_y = apex_y - height * 0.48
                    theta1, theta2 = 0, 180
                else:
                    center_y = apex_y + height * 0.48
                    theta1, theta2 = 180, 360
                arc = Arc((center_x, center_y), width=width, height=height,
                          angle=0, theta1=theta1, theta2=theta2,
                          color=arc_color, linewidth=2.5, alpha=0.42,
                          zorder=2.5)
                ax.add_patch(arc)

            # Keep a light connector between the four confirmed pivot nodes.
            ax.plot(hook_x, [float(v) for v in prices], color=arc_color,
                    linewidth=1.0, linestyle="--", marker="o", markersize=3.0,
                    alpha=0.38, zorder=2.6, label="Two-hook nodes")

        for label, raw_idx, price, node_type in zip(labels, indices, prices, node_types):
            x = int(raw_idx) - offset
            if 0 <= x < len(df):
                is_high = node_type == "H"
                marker_y = float(df.loc[x, "ha_high"] if is_high else df.loc[x, "ha_low"])
                color = "#b91c1c" if is_high else "#047857"
                ax.scatter([x], [marker_y], s=78, color=color,
                           edgecolors="white", linewidths=1.2, zorder=7)
                ax.annotate(
                    f"{label}\n{float(price):,.2f}", (x, marker_y),
                    xytext=(0, 17 if is_high else -22),
                    textcoords="offset points", ha="center", va="center",
                    fontsize=8.5, fontweight="bold",
                    bbox={"boxstyle":"round,pad=0.24", "fc":"white",
                          "ec":color, "lw":1.0, "alpha":0.92}, zorder=8
                )

        trigger_idx = pattern.get("breakout_idx", pattern.get("trigger_idx"))
        if trigger_idx is not None:
            x = int(trigger_idx) - offset
            if 0 <= x < len(df):
                ax.scatter([x], [float(df.loc[x, "ha_close"])],
                           s=100, color="#d97706", edgecolors="white",
                           linewidths=1.5, zorder=8)
                breakout_label = ("BUY BREAK" if pattern.get("direction") == "LONG" else "SELL BREAK") if pattern.get("status") in ("LONG", "SHORT") else "HOOK 2\nREADY"
                ax.annotate(breakout_label, (x, float(df.loc[x, "ha_close"])),
                            xytext=(0, 24), textcoords="offset points",
                            ha="center", va="center", fontsize=9,
                            fontweight="bold",
                            bbox={"boxstyle":"round,pad=0.25", "fc":"white",
                                  "ec":"#d97706", "lw":1.2}, zorder=9)

        ax.axhline(float(pattern["trigger_level"]), color="#0891b2",
                   linestyle="-.", linewidth=2.0,
                   label=f"HOOK BREAK  {float(pattern['trigger_level']):,.2f}")
        ratio_values = pattern.get("hook_ratios", [0.0, 0.0])
        hook_state = ("BREAKOUT CONFIRMED" if pattern.get("status") in ("LONG", "SHORT", "BREAKOUT_ONLY")
                      else "WAITING FOR CLOSE BREAK")
        ax.text(
            0.99, 0.985,
            f"{pattern.get('direction', 'M1')} | HOOK 1: {ratio_values[0]:.1f}% | "
            f"HOOK 2: {ratio_values[1]:.1f}%\n{hook_state} | "
            f"Break: {float(pattern['trigger_level']):,.2f}",
            transform=ax.transAxes, ha="right", va="top", fontsize=10,
            fontweight="bold", bbox={"boxstyle":"round,pad=0.4", "fc":"white",
                                      "ec":"#0891b2", "alpha":0.95}, zorder=12
        )

    # Keep nearby entry and stop visible. A distant M15 target is deliberately
    # excluded from the y-axis scaling so the M15 candles do not flatten.
    visible_prices = [float(df["ha_low"].min()), float(df["ha_high"].max())]
    if pattern:
        visible_prices += [float(pattern[k]) for k in ("n1", "n2", "n3", "n4", "n5", "trigger_level")
                           if pattern.get(k) is not None]
    if trade:
        for key, label, color in [
            ("entry", "ENTRY", "#0f766e"),
            ("sl", "STOP LOSS", "#dc2626"),
        ]:
            value = trade.get(key)
            if value is not None:
                value = float(value)
                # Include only levels reasonably close to the visible M1 range.
                candle_range = max(float(df["ha_high"].max()-df["ha_low"].min()), 1e-9)
                if float(df["ha_low"].min()) - candle_range*0.25 <= value <= float(df["ha_high"].max()) + candle_range*0.25:
                    ax.axhline(value, color=color, linestyle="--", linewidth=1.8,
                               label=f"{label}  {value:,.2f}")
                    visible_prices.append(value)

        target = trade.get("tp")
        if target is not None:
            target = float(target)
            # Show target in legend only when it is off-screen; never compress
            # the candle area to accommodate a far-away M15 objective.
            candle_low, candle_high = float(df["ha_low"].min()), float(df["ha_high"].max())
            if candle_low <= target <= candle_high:
                ax.axhline(target, color="#2563eb", linestyle=":", linewidth=1.8,
                           label=f"M15 TARGET  {target:,.2f}")
            else:
                ax.plot([], [], color="#2563eb", linestyle=":", linewidth=1.8,
                        label=f"M15 TARGET (off-scale)  {target:,.2f}")

    low_y, high_y = min(visible_prices), max(visible_prices)
    span = max(high_y-low_y, abs(high_y)*0.00015, 1e-6)
    pad = span * 0.10
    ax.set_ylim(low_y-pad, high_y+pad)
    ax.set_xlim(-1, len(df))
    style_time_axis(ax, df, tick_count=16)
    direction = setup.get("direction", "NO M15 SETUP") if setup else "M1 HOOK MONITORING / NO M15 ENTRY"
    ax.set_title(
        f"NDS DOUBLE HOOK MTF | {name} | M1 | HEIKIN ASHI | LAST 150 | {direction}",
        fontsize=17, fontweight="bold", pad=15
    )
    ax.set_ylabel("Heikin Ashi price", fontsize=12)
    ax.set_xlabel("UTC time", fontsize=11)
    if pattern or trade:
        ax.legend(loc="upper left", fontsize=9.5, ncol=2, framealpha=0.96)
    ax.tick_params(axis="both", labelsize=10)
    fig.tight_layout()

    path = CHART_DIR / f"nds_{name.lower()}_m1.png"
    fig.savefig(path, dpi=200, bbox_inches="tight")
    plt.close(fig)
    return path


def make_charts(name, m1, m15, setup=None, pattern=None, trade=None, candidate=None, lawful_hook=None):
    """Return the M15 structure chart followed by the M1 entry chart."""
    return (
        make_m15_chart(name, m15, setup, candidate, lawful_hook),
        make_m1_chart(name, m1, setup, pattern, trade),
    )


# ============================================================
# TELEGRAM
# ============================================================

def telegram_send_message(message):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        log.warning("Telegram secrets missing; report printed locally.")
        print(message)
        return
    url=f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    response=requests.post(url,data={
        "chat_id":TELEGRAM_CHAT_ID,"text":message,"parse_mode":"HTML"
    },timeout=REQUEST_TIMEOUT)
    response.raise_for_status()


def telegram_send_photo(path, caption):
    if not path or not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    url=f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendPhoto"
    with open(path,"rb") as photo:
        response=requests.post(
            url,data={"chat_id":TELEGRAM_CHAT_ID,"caption":caption[:1000]},
            files={"photo":photo},timeout=REQUEST_TIMEOUT
        )
    response.raise_for_status()


def fmt(value):
    return f"{float(value):,.4f}"


# ============================================================
# ANALYSIS
# ============================================================

def analyze_symbol(con, name, market):
    m1,m15=fetch_market_data(market)
    last=float(m1.iloc[-1]["close"])
    setup=detect_m15_setup(m15, con=con, symbol=name)
    candidate = None if setup else detect_m15_candidate(m15, con=con, symbol=name)
    open_before=get_open_trade(con,name)
    trade_status=None
    signal_text=""

    if open_before:
        trade_status=manage_open_trade(con,name,m1)
        if trade_status and trade_status["closed"]:
            signal_text=f"TRADE CLOSED {trade_status['result']} @ {fmt(trade_status['exit'])}"

    chart_setup = setup if setup is not None else candidate
    lawful_hook = detect_m15_lawful_hook(m15, chart_setup)
    pattern = detect_flag123(m1, setup)

    # A diagnostic M15 candidate may display M1 hooks, but it must never
    # authorize a paper entry. Only an active valid M15 setup can trade.
    if setup and pattern and pattern.get("status") in ("LONG","SHORT") and not get_open_trade(con,name):
        key=f"{setup['key']}|{pattern['signal_time'].isoformat()}|{pattern['direction']}"
        if key != get_last_signal_key(con,name):
            open_paper_trade(con,name,pattern)
            set_last_signal_key(con,name,key)
            signal_text=(
                f"{'🟢 LONG' if pattern['direction']=='LONG' else '🔴 SHORT'} PAPER SIGNAL\n"
                f"Entry: {fmt(pattern['entry'])}\n"
                f"SL: {fmt(pattern['sl'])}\nTP: {fmt(pattern['tp'])}\n"
                f"RR: {pattern['rr']:.2f}\n"
                f"M1 two-hook breakout confirmed\n"
                f"Time: {pattern['signal_time']}"
            )

    current=get_open_trade(con,name)
    stats=performance_stats(con,name)

    if setup:
        m15_text=(
            f"M15: <b>{setup['direction']} SETUP</b>\n"
            f"A {fmt(setup['a'])} | B {fmt(setup['b'])} | C {fmt(setup['c'])}\n"
            f"Correction: {setup['retracement']:.2f}%\n"
            f"86.4% target: {fmt(setup['target'])}"
        )
        if lawful_hook:
            hook_ratio = (f"{lawful_hook['ratio']:.2f}%"
                          if lawful_hook.get("ratio") is not None else "waiting for nodes")
            m15_text += (
                f"\nLawful M15 hook: {lawful_hook['status']}"
                f" | Return flag / impulse: {hook_ratio}"
            )
    else:
        if candidate:
            m15_text=(
                f"M15: <b>{candidate['direction']} CANDIDATE ONLY (NO ENTRY)</b>\n"
                f"A {fmt(candidate['a'])} | B {fmt(candidate['b'])} | C {fmt(candidate['c'])}\n"
                f"Correction: {candidate['retracement']:.2f}% (valid zone starts at 86.4%)\n"
                f"Projected 86.4% level: {fmt(candidate['target'])}"
            )
            if lawful_hook:
                hook_ratio = (f"{lawful_hook['ratio']:.2f}%"
                              if lawful_hook.get("ratio") is not None else "waiting for nodes")
                m15_text += (
                    f"\nLawful M15 hook: {lawful_hook['status']}"
                    f" | Return flag / impulse: {hook_ratio}"
                )
        else:
            m15_text="M15: <b>NO VALID SETUP OR CANDIDATE FOUND</b>"

    if lawful_hook:
        ratio_text = (f"{lawful_hook['ratio']:.2f}%"
                      if lawful_hook.get("ratio") is not None else "forming")
        m15_text += (
            f"\\n\\n<b>Newest M15 {lawful_hook['direction']} hook: "
            f"{lawful_hook['status']}</b>\\n"
            f"N1: {fmt(lawful_hook['n1'])}"
        )
        for label, key in (("1", "node1"), ("N2", "n2"), ("N3", "n3")):
            value = lawful_hook.get(key)
            if value is not None:
                m15_text += f" | {label}: {fmt(value)}"
        m15_text += f"\\nReturn ratio: {ratio_text}"

    if pattern and pattern.get("status") == "MONITORING":
        hook_counts = pattern.get("all_hooks", [])
        positive_count = sum(1 for h in hook_counts if h.get("direction") == "LONG")
        negative_count = sum(1 for h in hook_counts if h.get("direction") == "SHORT")
        m1_text = (
            f"M1: <b>HOOK MONITORING (BOTH DIRECTIONS)</b>\\n"
            f"Positive hooks: {positive_count} | Negative hooks: {negative_count}\\n"
            f"All confirmed M1 hook arcs are plotted independently of M15.\\n"
            f"No complete breakout setup; no entry signal."
        )
    elif pattern:
        nodes_text = " | ".join(
            f"{label}: {fmt(price)}"
            for label, price in zip(pattern.get("node_labels", []),
                                    pattern.get("node_prices", []))
        )
        if pattern["status"] == "BREAKOUT_ONLY":
            m1_text=(
                f"M1: <b>{pattern['direction']} BREAKOUT OBSERVED (DIAGNOSTIC ONLY)</b>\n"
                f"{nodes_text}\n"
                f"Hook ratios: {pattern['hook_ratios'][0]:.1f}% / {pattern['hook_ratios'][1]:.1f}%\n"
                f"Break level: {fmt(pattern['trigger_level'])} | Close: {fmt(pattern['entry'])}\n"
                f"No matching M15 setup, therefore no trade signal."
            )
        elif pattern["status"] == "WAIT_BREAKOUT":
            monitor_only = (setup is None or pattern["direction"] != setup["direction"])
            status_label = "TWO-HOOK MONITORING ONLY" if monitor_only else "TWO-HOOK SETUP WAITING"
            m1_text=(
                f"M1: <b>{status_label}</b> ({pattern['direction']})\n"
                f"{nodes_text}\n"
                f"Hook ratios: {pattern['hook_ratios'][0]:.1f}% / {pattern['hook_ratios'][1]:.1f}%\n"
                f"Break level: {fmt(pattern['trigger_level'])}\n"
                f"Waiting for an M1 candle to close beyond the hook boundary."
                + (" No matching M15 setup, so no entry signal." if monitor_only else "")
            )
        else:
            m1_text=(
                f"M1: <b>{pattern['direction']} TWO-HOOK CONFIRMED</b>\n"
                f"{nodes_text}\n"
                f"Hook ratios: {pattern['hook_ratios'][0]:.1f}% / {pattern['hook_ratios'][1]:.1f}%\n"
                f"Break level: {fmt(pattern['trigger_level'])}\n"
                f"Entry {fmt(pattern['entry'])} | RR {pattern['rr']:.2f}\n"
                f"M15 target: {fmt(pattern['tp'])}"
            )
    else:
        m1_text=(
            "M1: Scanning both directions continuously for geometric two-hook "
            "semicircles (50%-100% endpoint ratio). Hooks and closed-candle "
            "breakouts are charted; no entry without a valid M15 setup."
        )

    if current:
        _,_,_,entry,sl,tp,qty=current
        is_long=float(sl)<float(entry)
        floating=((last-float(entry))/float(entry)*100) if is_long else ((float(entry)-last)/float(entry)*100)
        direction="LONG" if is_long else "SHORT"
        open_text=(
            f"Open paper trade: <b>{direction}</b>\n"
            f"Entry {fmt(entry)} | SL {fmt(sl)} | TP {fmt(tp)}\n"
            f"Last {fmt(last)} | Floating PnL {floating:+.2f}%"
        )
        chart_trade={"entry":float(entry),"sl":float(sl),"tp":float(tp)}
    else:
        open_text="Open paper trade: none"
        chart_trade=None
        if pattern and pattern.get("status") in ("LONG","SHORT"):
            chart_trade={"entry":pattern["entry"],"sl":pattern["sl"],"tp":pattern["tp"]}

    report=(
        f"📊 <b>NDS DOUBLE HOOK MTF | {name}</b>\n"
        f"Market: {market['symbol']}\nLast: {fmt(last)}\n\n"
        f"{m15_text}\n\n{m1_text}\n\n{open_text}\n\n"
        f"<b>Closed paper performance</b>\n"
        f"Trades: {stats['trades']} | Wins: {stats['wins']} | Losses: {stats['losses']}\n"
        f"Win rate: {stats['win_rate']:.2f}%\n"
        f"Net PnL: {stats['net_pnl']:+.4f}\n"
        f"Sum of trade PnL%: {stats['net_pct']:+.2f}%\n\n"
        f"<i>Paper trading only. No live orders.</i>"
    )

    # Preserve the exact report text and chart images for inspection in Actions artifacts.
    report_dir = Path("reports")
    report_dir.mkdir(parents=True, exist_ok=True)
    clean_report = (report.replace("<b>", "").replace("</b>", "")
                    .replace("<i>", "").replace("</i>", ""))
    (report_dir / f"nds_{name.lower()}_report.txt").write_text(clean_report, encoding="utf-8")
    log.info("TELEGRAM REPORT | %s\\n%s", name, clean_report)

    charts=make_charts(name,m1,m15,setup,pattern,chart_trade,candidate,lawful_hook)
    return report,charts,signal_text


def main():
    con=db_connect()
    try:
        for name,market in MARKETS.items():
            try:
                report,charts,signal=analyze_symbol(con,name,market)
                telegram_send_message(report)
                for chart in charts:
                    if chart:
                        timeframe = (
                            "M15 | Heikin Ashi | structure"
                            if "_m15." in str(chart)
                            else "M1 | Heikin Ashi | last 150 candles"
                        )
                        telegram_send_photo(chart,f"NDS Double Hook MTF | {name} | {timeframe}")
                if signal:
                    log.info("%s",signal)
                    telegram_send_message(f"<b>{name} SIGNAL UPDATE</b>\n{signal}")
                log.info("Analysis completed for %s",name)
            except Exception as exc:
                log.exception("Analysis failed for %s",name)
                telegram_send_message(
                    f"⚠️ <b>NDS ERROR | {name}</b>\n{str(exc)[:700]}"
                )
    finally:
        con.close()


if __name__=="__main__":
    main()
