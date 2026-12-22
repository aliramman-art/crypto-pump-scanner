#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
NDS DOUBLE HOOK MTF - NEWEST VALID M15 LEG + M1 SEMICIRCLE HOOKS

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
RETRACE_MIN = 0.864
RETRACE_MAX = 1.0

# M1 hook detection uses two confirmed swing lows/highs.
# Pivots use PIVOT_LEFT/PIVOT_RIGHT closed candles for confirmation.
SIGNAL_LOOKBACK_MINUTES = 15
PAPER_QUANTITY = 1.0
MIN_RR = float(os.getenv("MIN_RR", "0"))
REQUEST_TIMEOUT = 25
USER_AGENT = "NDS-Double-Hook-MTF/2.3-NEWEST-LEG-SEMICIRCLE"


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

def http_get(url, params=None):
    response = requests.get(
        url, params=params, timeout=REQUEST_TIMEOUT,
        headers={"User-Agent": USER_AGENT}
    )
    response.raise_for_status()
    return response.json()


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
            if leg <= 0 or pd.isna(atr) or atr <= 0 or leg / atr < MIN_IMPULSE_ATR:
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
            if pd.isna(atr_c) or atr_c <= 0 or (pb-pc)/atr_c < MIN_CORRECTION_ATR:
                continue
            # Search the entire fetched M15 history. A valid older setup must
            # remain selectable when no newer correction has reached 86.4%.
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
            if leg <= 0 or pd.isna(atr) or atr <= 0 or leg / atr < MIN_IMPULSE_ATR:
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
            if pd.isna(atr_c) or atr_c <= 0 or (pc-pb)/atr_c < MIN_BEAR_CORRECTION_ATR:
                continue
            # Do not discard an older eligible correction merely because it
            # is not among the newest chart candles.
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
    # Scan the complete available M15 history. If no very recent leg is
    # eligible, older eligible legs remain in this list and are fallback
    # candidates. Freshness wins among ALL eligible legs, never leg size.
    return max(candidates, key=lambda x: (x["c_idx"], x["b_idx"], x["a_idx"]))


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
                if leg <= 0 or pd.isna(atr_a) or atr_a <= 0 or leg/atr_a < MIN_IMPULSE_ATR:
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
                if pd.isna(atr_c) or atr_c <= 0 or corr_range/atr_c < MIN_CORRECTION_ATR:
                    continue
                target = (pc + 0.864*corr_range) if direction == "LONG" else (pc - 0.864*corr_range)
                candidates.append({
                    "direction": direction, "a_idx": a, "b_idx": b, "c_idx": c,
                    "a": pa, "b": pb, "c": pc,
                    "leg_atr_ratio": leg/float(atr_a),
                    "retracement": retr*100,
                    "target": target, "a_time": df.loc[a,"time"],
                    "b_time": df.loc[b,"time"], "c_time": df.loc[c,"time"],
                    # detect_flag123() uses this stable key even for chart-only
                    # candidates. Without it, diagnostic chart generation raises
                    # KeyError and prevents the charts from being sent.
                    "key": f"{direction[0]}|{df.loc[a,'time'].isoformat()}|{df.loc[b,'time'].isoformat()}|{df.loc[c,'time'].isoformat()}",
                })
    # Prefer the newest eligible (86.4% <= correction < 100%) candidate.
    # If none has reached 86.4%, show the newest diagnostic candidate only.
    return max(
        candidates,
        key=lambda x: (
            1 if RETRACE_MIN * 100 <= x["retracement"] < RETRACE_MAX * 100 else 0,
            x["c_idx"], x["b_idx"], x["a_idx"],
        ),
    ) if candidates else None


# ============================================================
# M1: TWO-HOOK COUNTER-TREND REVERSAL
# ============================================================

def detect_flag123(m1, setup, chart_mode=False):
    """Detect the requested two-hook reversal on closed M1 candles.

    M15 LONG (the M1 correction is falling):
      L1 -> H1 -> L2 -> H2, with L2 > L1.
      BUY only when a later CLOSED M1 candle closes above max(H1, H2).

    M15 SHORT (the M1 correction is rising):
      H1 -> L1 -> H2 -> L2, with H2 < H1.
      SELL only when a later CLOSED M1 candle closes below min(L1, L2).

    The stop is beyond the two hook lows/highs. The M15 86.4% target is
    retained unchanged. Pivots are confirmed, and breakout is close-based,
    never wick-only.
    """
    if setup is None or m1 is None or m1.empty:
        return None

    df = m1.reset_index(drop=True).copy()
    highs, lows = find_pivots(df)
    nodes = ordered_nodes(df, highs, lows)
    correction_time = pd.Timestamp(setup["c_time"])
    if chart_mode:
        # Chart-only hooks must be visible in the actual last-150-candle chart.
        # An old M15 fallback candidate can predate the fetched M1 window, so
        # applying its C timestamp here would suppress every visible hook.
        chart_start = max(0, len(df) - M1_CHART_CANDLES)
        nodes = [n for n in nodes if int(n[0]) >= chart_start]
    else:
        # Trading hooks remain strictly after the M15 correction point.
        nodes = [n for n in nodes if pd.Timestamp(df.loc[n[0], "time"]) >= correction_time]
    if len(nodes) < 4:
        return None

    direction = setup["direction"]
    cutoff = pd.Timestamp.now(tz="UTC") - pd.Timedelta(minutes=SIGNAL_LOOKBACK_MINUTES)
    candidates = []
    waiting = []

    for k in range(len(nodes) - 3):
        seq = nodes[k:k+4]
        idxs = [int(n[0]) for n in seq]
        types = [n[1] for n in seq]
        prices = [float(n[2]) for n in seq]
        if any(idxs[j] >= idxs[j+1] for j in range(3)):
            continue

        if direction == "LONG":
            # Two higher lows, each followed by its hook high.
            if types != ["L", "H", "L", "H"]:
                continue
            low1, high1, low2, high2 = prices
            if not low2 > low1:
                continue
            break_level = max(high1, high2)
            stop = min(low1, low2)
            hook_labels = ["HOOK 1 LOW", "HOOK 1 HIGH", "HOOK 2 LOW", "HOOK 2 HIGH"]
            trade_direction = "LONG"
        else:
            # Two lower highs, each followed by its hook low.
            if types != ["H", "L", "H", "L"]:
                continue
            high1, low1, high2, low2 = prices
            if not high2 < high1:
                continue
            break_level = min(low1, low2)
            stop = max(high1, high2)
            hook_labels = ["HOOK 1 HIGH", "HOOK 1 LOW", "HOOK 2 HIGH", "HOOK 2 LOW"]
            trade_direction = "SHORT"

        pattern = {
            "direction": trade_direction,
            "node_labels": hook_labels,
            "node_indices": idxs,
            "node_prices": prices,
            "node_types": types,
            "n1_idx": idxs[0], "n2_idx": idxs[1],
            "n3_idx": idxs[2], "n4_idx": idxs[3],
            "n1": prices[0], "n2": prices[1],
            "n3": prices[2], "n4": prices[3],
            "hook1_price": prices[0], "hook2_price": prices[2],
            "trigger_idx": idxs[3],
            "trigger_level": float(break_level),
            "sl": float(stop),
            "tp": float(setup["target"]),
            "setup_key": setup["key"],
            "status": "WAIT_BREAKOUT",
        }

        # Only a candle AFTER the second hook's opposite node may trigger.
        for j in range(idxs[3] + 1, len(df)):
            candle_time = pd.Timestamp(df.loc[j, "time"])
            if candle_time < cutoff:
                continue
            close = float(df.loc[j, "close"])
            triggered = close > break_level if trade_direction == "LONG" else close < break_level
            if not triggered:
                continue

            entry = close
            target = float(setup["target"])
            if trade_direction == "LONG":
                if not (stop < entry < target):
                    continue
                risk, reward = entry - stop, target - entry
            else:
                if not (target < entry < stop):
                    continue
                risk, reward = stop - entry, entry - target
            rr = reward / risk if risk > 0 else 0.0
            if rr < MIN_RR:
                continue

            confirmed = dict(pattern)
            confirmed.update({
                "entry": entry, "sl": stop, "tp": target, "rr": rr,
                "signal_time": df.loc[j, "time"],
                "signal_idx": j, "breakout_idx": j, "status": trade_direction,
            })
            candidates.append(confirmed)
            break

        waiting.append(pattern)

    if candidates:
        return max(candidates, key=lambda x: x["signal_idx"])
    return max(waiting, key=lambda x: x["n4_idx"]) if waiting else None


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


def make_m15_chart(name, m15, setup=None, candidate=None):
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
        ax.text(0.5, 0.96, "No structurally valid A-B-C candidate in the scanned history",
                transform=ax.transAxes, ha="center", va="top", fontsize=11,
                bbox={"boxstyle":"round,pad=0.35", "fc":"white", "ec":"#64748b"})
        y_values = [float(df["ha_low"].min()), float(df["ha_high"].max())]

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

    # Mark both hooks and their breakout boundary on the M1 chart.
    if pattern:
        labels = pattern.get("node_labels", [])
        indices = pattern.get("node_indices", [])
        prices = pattern.get("node_prices", [])
        node_types = pattern.get("node_types", [])
        hook_x = [int(i) - offset for i in indices]
        if len(hook_x) >= 4 and all(-1 <= x < len(df) for x in hook_x):
            # Keep the real pivot markers, but draw each hook as a smooth,
            # schematic semicircle-like arc rather than a zig-zag connector.
            # These curves are visual guides only; detection and levels still
            # use confirmed pivots and real OHLC values.
            arc_color = "#16a34a" if pattern.get("direction") == "LONG" else "#dc2626"
            for arc_no, pair in enumerate(((0, 1), (2, 3)), start=1):
                i0, i1 = pair
                x0, x1 = float(hook_x[i0]), float(hook_x[i1])
                y0, y1 = float(prices[i0]), float(prices[i1])
                if x1 <= x0:
                    continue
                t = np.linspace(0.0, 1.0, 80)
                arc_x = x0 + (x1 - x0) * t
                base_y = y0 + (y1 - y0) * t
                visible_range = float(df["ha_high"].max()-df["ha_low"].min())
                height = max(abs(y1-y0), visible_range * 0.055)
                # A pronounced smooth half-arch between the two confirmed
                # hook pivots; purely visual, not used by the detector.
                bulge = height * 1.05 * np.sin(np.pi*t)
                arc_y = base_y + bulge if pattern.get("direction") == "LONG" else base_y - bulge
                ax.plot(arc_x, arc_y, color=arc_color, linewidth=4.2,
                        solid_capstyle="round", alpha=0.95, zorder=6,
                        label="Schematic hook semicircles" if arc_no == 1 else "_nolegend_")
                mid = len(t)//2
                ax.annotate(f"H{arc_no}", (arc_x[mid], arc_y[mid]),
                            xytext=(0, 13 if pattern.get("direction") == "LONG" else -17),
                            textcoords="offset points", ha="center", fontsize=10,
                            fontweight="bold", color=arc_color, zorder=9)
        for label, raw_idx, price, node_type in zip(labels, indices, prices, node_types):
            x = int(raw_idx) - offset
            if 0 <= x < len(df):
                is_high = node_type == "H"
                marker_y = float(df.loc[x, "ha_high"] if is_high else df.loc[x, "ha_low"])
                color = "#b91c1c" if is_high else "#047857"
                ax.scatter([x], [marker_y], s=125, color=color,
                           edgecolors="white", linewidths=1.8, zorder=8)
                ax.annotate(
                    f"{label}\n{float(price):,.2f}", (x, marker_y),
                    xytext=(0, 22 if is_high else -28),
                    textcoords="offset points", ha="center", va="center",
                    fontsize=9.5, fontweight="bold",
                    bbox={"boxstyle":"round,pad=0.30", "fc":"white",
                          "ec":color, "lw":1.35, "alpha":0.98}, zorder=9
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

    # Keep nearby entry and stop visible. A distant M15 target is deliberately
    # excluded from the y-axis scaling so the M15 candles do not flatten.
    visible_prices = [float(df["ha_low"].min()), float(df["ha_high"].max())]
    if pattern:
        visible_prices += [float(pattern[k]) for k in ("n1", "n2", "n3", "n4", "trigger_level")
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
    direction = setup.get("direction", "NO M15 SETUP") if setup else "NO M15 SETUP"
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


def make_charts(name, m1, m15, setup=None, pattern=None, trade=None, candidate=None):
    """Return the M15 structure chart followed by the M1 entry chart."""
    return (
        make_m15_chart(name, m15, setup, candidate),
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

    # Trading pattern is evaluated ONLY against a qualified M15 setup.
    # For charting, also evaluate the diagnostic M15 candidate so the M1
    # hook arcs remain visible while waiting for the 86.4% correction zone.
    pattern = detect_flag123(m1, setup) if setup else None
    chart_reference = setup if setup is not None else candidate
    # Chart-only pattern detection is independent of the old M15 C timestamp;
    # it scans the displayed M1 window. It can draw hooks but cannot trade.
    chart_pattern = detect_flag123(m1, chart_reference, chart_mode=True) if chart_reference else None
    if setup is None and chart_pattern is not None:
        # A diagnostic candidate may illustrate hooks, but must never display
        # or imply a tradable breakout before the M15 setup qualifies.
        chart_pattern = dict(chart_pattern)
        chart_pattern["status"] = "WAIT_BREAKOUT"
        chart_pattern.pop("breakout_idx", None)
        chart_pattern.pop("signal_idx", None)
        chart_pattern.pop("signal_time", None)
        chart_pattern.pop("entry", None)

    if pattern and pattern.get("status") in ("LONG","SHORT") and not get_open_trade(con,name):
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
    else:
        if candidate:
            m15_text=(
                f"M15: <b>{candidate['direction']} CANDIDATE ONLY (NO ENTRY)</b>\n"
                f"A {fmt(candidate['a'])} | B {fmt(candidate['b'])} | C {fmt(candidate['c'])}\n"
                f"Correction: {candidate['retracement']:.2f}% (valid zone starts at 86.4%)\n"
                f"Projected 86.4% level: {fmt(candidate['target'])}"
            )
        else:
            m15_text="M15: <b>NO VALID SETUP OR CANDIDATE FOUND</b>"

    if pattern:
        nodes_text = " | ".join(
            f"{label}: {fmt(price)}"
            for label, price in zip(pattern.get("node_labels", []),
                                    pattern.get("node_prices", []))
        )
        if pattern["status"] == "WAIT_BREAKOUT":
            m1_text=(
                f"M1: <b>TWO-HOOK SETUP WAITING</b> ({pattern['direction']})\n"
                f"{nodes_text}\n"
                f"Break level: {fmt(pattern['trigger_level'])}\n"
                f"Waiting for an M1 candle to close beyond the hook boundary."
            )
        else:
            m1_text=(
                f"M1: <b>{pattern['direction']} TWO-HOOK CONFIRMED</b>\n"
                f"{nodes_text}\n"
                f"Break level: {fmt(pattern['trigger_level'])}\n"
                f"Entry {fmt(pattern['entry'])} | RR {pattern['rr']:.2f}\n"
                f"M15 target: {fmt(pattern['tp'])}"
            )
    else:
        if setup:
            m1_text=(
                "M1: Waiting for two higher lows + hook-high breakout (BUY), "
                "or two lower highs + hook-low breakdown (SELL)."
            )
        elif candidate:
            m1_text=(
                "M1: Diagnostic only. Showing two-hook structure against the "
                "older/current M15 candidate; no entry is allowed until the "
                "M15 correction reaches 86.4%."
            )
        else:
            m1_text="M1: Waiting for a valid M15 A-B-C setup first."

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

    charts=make_charts(name,m1,m15,setup,chart_pattern,chart_trade,candidate)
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
