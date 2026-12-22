#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
NDS DOUBLE HOOK MTF - H1 MAIN STRUCTURE + M5 TWO-HOOK ENTRY

Filename and workflow contract preserved:
  nds_double_hook_mtf.py
  nds_double_hook.yml
  DB: nds_double_hook.sqlite3

Strategy:
  H1: identify the main swing structure from Heikin Ashi candles; calculate
       A/B/C levels, retracements, targets and invalidation from real OHLC.
  M5: detect a two-hook reversal after the H1 correction.
      H1 LONG: two successively higher M5 lows, then a closed candle above
                the highs of both hooks confirms BUY.
      H1 SHORT: two successively lower M5 highs, then a closed candle below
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

# Main structure and entry use the original H1 / M5 timeframes.
H1_HISTORY = 700       # H1 structure history
M5_HISTORY = 700        # M5 entry / trade-management history
M5_CHART_CANDLES = 150  # Last 150 M5 candles
H1_CHART_CANDLES = 700 # Full available H1 structure history

# H1 impulse and correction filters
MIN_IMPULSE_ATR = 2.0
MIN_CORRECTION_ATR = 0.8
MIN_BEAR_CORRECTION_ATR = MIN_CORRECTION_ATR
# GOLD has a different volatility/price scale and was being filtered too
# aggressively by BTC's fixed ATR thresholds. These are independent filters.
GOLD_MIN_IMPULSE_ATR = float(os.getenv("GOLD_MIN_IMPULSE_ATR", "1.20"))
GOLD_MIN_CORRECTION_ATR = float(os.getenv("GOLD_MIN_CORRECTION_ATR", "0.40"))
RETRACE_MIN = 0.864
RETRACE_MAX = 1.0

# M5 hook detection uses two confirmed swing lows/highs.
# Pivots use PIVOT_LEFT/PIVOT_RIGHT closed candles for confirmation.
SIGNAL_LOOKBACK_MINUTES = 30
PAPER_QUANTITY = 1.0
MIN_RR = float(os.getenv("MIN_RR", "0"))
REQUEST_TIMEOUT = 25
HTTP_MAX_RETRIES = 4
HTTP_BACKOFF_FACTOR = 1.0
USER_AGENT = "NDS-Flag-Hook-MTF/3.0-H1-M5"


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
        CREATE TABLE IF NOT EXISTS invalidated_h1_legs (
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
    history = M5_HISTORY if int(interval) == 1 else H1_HISTORY
    return clean_closed_candles(df, int(interval)).tail(history).reset_index(drop=True)


def fetch_futures_ohlc(symbol, resolution):
    now = int(datetime.now(timezone.utc).timestamp())
    minutes = {"5m": 5, "1h": 60}.get(resolution)
    if minutes is None:
        raise ValueError(f"Unsupported futures resolution: {resolution}")
    history = M5_HISTORY if minutes == 5 else H1_HISTORY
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
        m5 = fetch_spot_ohlc(market["symbol"], 5)   # M5 confirmation candles
        h1 = fetch_spot_ohlc(market["symbol"], 60)  # H1 main hook candles
    else:
        m5 = fetch_futures_ohlc(market["symbol"], "5m")
        h1 = fetch_futures_ohlc(market["symbol"], "1h")
    if len(m5) < 80 or len(h1) < 80:
        raise RuntimeError(
            f"Insufficient candles: M5={len(m5)}, H1={len(h1)}"
        )
    return m5, h1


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
# H1: NEW FLAG-HOOK STRUCTURE (NO A/B/C)
# ============================================================

def detect_h1_lawful_hook(h1):
    """Return the newest H1 flag-hook, including developing formations.

    LONG: prior swing low -> N1 high -> node 1 higher high ->
          N2 and N3 lows below N1.
    SHORT: prior swing high -> N1 low -> node 1 lower low ->
           N2 and N3 highs above N1.
    Return size / initial flag size must be 86.4% to strictly below 100%.
    """
    if h1 is None or h1.empty:
        return None
    df = h1.reset_index(drop=True).copy()
    ha = to_heikin_ashi(df)
    pivots = df.copy()
    pivots["high"] = ha["ha_high"].to_numpy(dtype=float)
    pivots["low"] = ha["ha_low"].to_numpy(dtype=float)
    highs, lows = find_pivots(pivots)
    candidates = []

    for direction in ("LONG", "SHORT"):
        anchors = highs if direction == "LONG" else lows
        starts = lows if direction == "LONG" else highs
        first_nodes = highs if direction == "LONG" else lows
        return_nodes = lows if direction == "LONG" else highs
        anchor_col = "high" if direction == "LONG" else "low"
        start_col = "low" if direction == "LONG" else "high"

        for n1_idx in anchors:
            prior = [i for i in starts if i < n1_idx]
            if not prior:
                continue
            start_idx = int(prior[-1])
            start_price = float(df.loc[start_idx, start_col])
            n1 = float(df.loc[n1_idx, anchor_col])

            node1 = None
            for i in first_nodes:
                if i <= n1_idx:
                    continue
                p = float(df.loc[i, anchor_col])
                if (direction == "LONG" and p > n1) or (direction == "SHORT" and p < n1):
                    node1 = (int(i), p)
                    break

            n2 = n3 = None
            if node1:
                for i in return_nodes:
                    if i <= node1[0]:
                        continue
                    p = float(df.loc[i, start_col])
                    if (direction == "LONG" and p < n1) or (direction == "SHORT" and p > n1):
                        n2 = (int(i), p)
                        break
            if n2:
                for i in return_nodes:
                    if i <= n2[0]:
                        continue
                    p = float(df.loc[i, start_col])
                    if (direction == "LONG" and p < n1) or (direction == "SHORT" and p > n1):
                        n3 = (int(i), p)
                        break

            last_idx = (n3 or n2 or node1 or (int(n1_idx), n1))[0]
            ratio = target = None
            if node1 and n3:
                base = (n1 - start_price) if direction == "LONG" else (start_price - n1)
                returned = (node1[1] - n3[1]) if direction == "LONG" else (n3[1] - node1[1])
                if base > 0:
                    ratio = returned / base * 100.0
                    target = (n3[1] + 0.864 * (node1[1] - n3[1])
                              if direction == "LONG"
                              else n3[1] - 0.864 * (n3[1] - node1[1]))

            complete = n3 is not None
            valid = complete and ratio is not None and 86.4 <= ratio < 100.0
            status = "VALID" if valid else ("OUT_OF_RANGE" if complete else "DEVELOPING")
            candidates.append({
                "direction": direction, "start_idx": start_idx, "start": start_price,
                "n1_idx": int(n1_idx), "n1": n1,
                "node1_idx": node1[0] if node1 else None,
                "node1": node1[1] if node1 else None,
                "n2_idx": n2[0] if n2 else None, "n2": n2[1] if n2 else None,
                "n3_idx": n3[0] if n3 else None, "n3": n3[1] if n3 else None,
                "ratio": ratio, "target": target, "status": status, "last_idx": last_idx,
                "n3_time": df.loc[n3[0], "time"] if n3 else None,
                "key": f"{direction}|{df.loc[n1_idx, 'time'].isoformat()}|{df.loc[last_idx, 'time'].isoformat()}",
            })
    if not candidates:
        return None
    return max(candidates, key=lambda x: (x["last_idx"], x["status"] == "VALID", x["n1_idx"]))


# ============================================================
# M5: TWO-HOOK COUNTER-TREND REVERSAL
# ============================================================

def detect_flag123(m5, setup=None):
    """Continuously detect and chart M5 two-hook patterns, with or without H1.

    If a valid H1 setup exists, only its direction is considered and a closed
    M5 breakout can become a trade signal. Without a valid H1 setup, both
    directions are scanned and hooks/breakouts remain diagnostic only.

    LONG hooks: L1-H1-L2-H2-L3, with L1 < L2 < L3.
    SHORT hooks: H1-L1-H2-L2-H3, with H1 > H2 > H3.
    Each hook endpoint must cover 50%-100% of its own start-to-apex/trough
    distance. Wicks beyond the second endpoint are allowed; a CLOSE beyond it
    invalidates the pair.
    """
    if m5 is None or m5.empty:
        return None

    df = m5.reset_index(drop=True).copy()
    highs, lows = find_pivots(df)
    nodes = ordered_nodes(df, highs, lows)
    # M5 monitoring is independent of H1: never hide hooks merely because
    # their pivots began before the current H1 correction point. For safety,
    # only a hook pair formed after H1 C may authorize a trade (checked below).
    visible_start = max(0, len(df) - M5_CHART_CANDLES)
    nodes = [n for n in nodes if int(n[0]) >= visible_start]

    # Build a display-only inventory of every directional M5 hook.
    # This runs regardless of H1 setup and does not affect trade validation.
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
    # only when its direction agrees with the active H1 setup.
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
                "formed_after_h1_c": (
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
                      pattern.get("formed_after_h1_c", False)):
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

    # Preserve every detected M5 pattern for charting; this does not change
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
    # With an active H1 setup, keep showing the matching-direction hook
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
    # The chart can still display every independently detected M5 hook.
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


def manage_open_trade(con, symbol, m5):
    trade = get_open_trade(con, symbol)
    if not trade:
        return None
    trade_id, setup_key, signal_time, entry, sl, tp, quantity = trade
    entry, sl, tp, quantity = map(float, (entry, sl, tp, quantity))
    is_long = sl < entry
    after = m5[m5["time"] > pd.Timestamp(signal_time)]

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

    last = float(m5.iloc[-1]["close"])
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
# CHARTS: H1 MONTH STRUCTURE + H1 HEIKIN ASHI ENTRY VIEW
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


def make_h1_chart(name, h1, hook=None):
    """H1 Heikin Ashi chart showing the latest flag-hook nodes only."""
    if h1 is None or h1.empty:
        return None
    ha = to_heikin_ashi(h1.reset_index(drop=True))
    left = max(0, len(ha) - H1_CHART_CANDLES)
    df = ha.iloc[left:].reset_index(drop=True).copy()
    fig, ax = plt.subplots(figsize=(30, 14), dpi=220)
    fig.patch.set_facecolor("white")
    ax.set_facecolor("#fbfcfe")
    draw_candles(ax, df, open_col="ha_open", high_col="ha_high",
                 low_col="ha_low", close_col="ha_close", width=0.72, wick_width=1.5)
    visible = [float(df["ha_low"].min()), float(df["ha_high"].max())]
    if hook:
        color = "#16a34a" if hook["direction"] == "LONG" else "#dc2626"
        points = [
            ("START", hook.get("start_idx"), hook.get("start")),
            ("N1", hook.get("n1_idx"), hook.get("n1")),
            ("1", hook.get("node1_idx"), hook.get("node1")),
            ("N2", hook.get("n2_idx"), hook.get("n2")),
            ("N3", hook.get("n3_idx"), hook.get("n3")),
        ]
        xs, ys = [], []
        for label, raw_idx, price in points:
            if raw_idx is None or price is None:
                continue
            x = int(raw_idx) - left
            if 0 <= x < len(df):
                y = float(price)
                xs.append(x); ys.append(y); visible.append(y)
                ax.scatter([x], [y], s=150, marker="D", color=color,
                           edgecolors="white", linewidths=1.5, zorder=10)
                ax.annotate(
                    f"{label}\\n{y:,.2f}", (x, y),
                    xytext=(0, 20 if label in ("START", "N2") else -25),
                    textcoords="offset points", ha="center", fontsize=11,
                    fontweight="bold",
                    bbox={"boxstyle":"round,pad=0.28", "fc":"white", "ec":color, "lw":1.2},
                    zorder=11
                )
        if len(xs) > 1:
            ax.plot(xs, ys, color=color, linewidth=2.4, linestyle="--",
                    marker="o", zorder=9, label="Newest H1 flag-hook")
        ratio = f"{hook['ratio']:.2f}%" if hook.get("ratio") is not None else "forming"
        ax.text(0.01, 0.98,
                f"NEWEST H1 {hook['direction']} FLAG-HOOK | {hook['status']} | Return: {ratio}",
                transform=ax.transAxes, ha="left", va="top", fontsize=13,
                fontweight="bold",
                bbox={"boxstyle":"round,pad=0.4", "fc":"white", "ec":color, "alpha":0.97},
                zorder=12)
        if hook.get("target") is not None:
            target = float(hook["target"])
            ax.axhline(target, color="#2563eb", linestyle=":", linewidth=2.0,
                       label=f"86.4% H1 target {target:,.2f}")
            visible.append(target)
    else:
        ax.text(0.5, 0.97, "No confirmed H1 flag-hook nodes yet",
                transform=ax.transAxes, ha="center", va="top", fontsize=12,
                bbox={"boxstyle":"round,pad=0.35", "fc":"white", "ec":"#64748b"})
    lo, hi = min(visible), max(visible)
    span = max(hi-lo, abs(hi)*0.00015, 1e-6)
    ax.set_ylim(lo-span*0.10, hi+span*0.10)
    ax.set_xlim(-1, len(df))
    style_time_axis(ax, df, tick_count=18)
    ax.set_title(f"NDS FLAG-HOOK SYSTEM | {name} | H1 | HEIKIN ASHI",
                 fontsize=19, fontweight="bold", pad=18)
    ax.set_ylabel("Heikin Ashi price", fontsize=12)
    ax.set_xlabel("UTC time", fontsize=11)
    ax.legend(loc="upper left", fontsize=10, framealpha=0.95)
    ax.tick_params(axis="both", labelsize=10)
    fig.tight_layout()
    path = CHART_DIR / f"nds_{name.lower()}_h1.png"
    fig.savefig(path, dpi=200, bbox_inches="tight")
    plt.close(fig)
    return path



def make_m5_chart(name, m5, setup=None, pattern=None, trade=None):
    """Large, zoomed M5 entry chart with the last 150 Heikin Ashi candles."""
    if m5.empty:
        return None

    ha_all = to_heikin_ashi(m5.reset_index(drop=True))
    offset = max(0, len(ha_all) - M5_CHART_CANDLES)
    df = ha_all.tail(M5_CHART_CANDLES).reset_index(drop=True).copy()
    if df.empty:
        return None

    fig, ax = plt.subplots(figsize=(25, 12), dpi=200)
    fig.patch.set_facecolor("white")
    ax.set_facecolor("#ffffff")
    draw_candles(
        ax, df, open_col="ha_open", high_col="ha_high", low_col="ha_low",
        close_col="ha_close", width=0.90, wick_width=2.0
    )

    # Draw every independently detected positive and negative M5 hook.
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
            f"{pattern.get('direction', 'M5')} | HOOK 1: {ratio_values[0]:.1f}% | "
            f"HOOK 2: {ratio_values[1]:.1f}%\n{hook_state} | "
            f"Break: {float(pattern['trigger_level']):,.2f}",
            transform=ax.transAxes, ha="right", va="top", fontsize=10,
            fontweight="bold", bbox={"boxstyle":"round,pad=0.4", "fc":"white",
                                      "ec":"#0891b2", "alpha":0.95}, zorder=12
        )

    # Keep nearby entry and stop visible. A distant H1 target is deliberately
    # excluded from the y-axis scaling so the H1 candles do not flatten.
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
                # Include only levels reasonably close to the visible M5 range.
                candle_range = max(float(df["ha_high"].max()-df["ha_low"].min()), 1e-9)
                if float(df["ha_low"].min()) - candle_range*0.25 <= value <= float(df["ha_high"].max()) + candle_range*0.25:
                    ax.axhline(value, color=color, linestyle="--", linewidth=1.8,
                               label=f"{label}  {value:,.2f}")
                    visible_prices.append(value)

        target = trade.get("tp")
        if target is not None:
            target = float(target)
            # Show target in legend only when it is off-screen; never compress
            # the candle area to accommodate a far-away H1 objective.
            candle_low, candle_high = float(df["ha_low"].min()), float(df["ha_high"].max())
            if candle_low <= target <= candle_high:
                ax.axhline(target, color="#2563eb", linestyle=":", linewidth=1.8,
                           label=f"H1 TARGET  {target:,.2f}")
            else:
                ax.plot([], [], color="#2563eb", linestyle=":", linewidth=1.8,
                        label=f"H1 TARGET (off-scale)  {target:,.2f}")

    low_y, high_y = min(visible_prices), max(visible_prices)
    span = max(high_y-low_y, abs(high_y)*0.00015, 1e-6)
    pad = span * 0.10
    ax.set_ylim(low_y-pad, high_y+pad)
    ax.set_xlim(-1, len(df))
    style_time_axis(ax, df, tick_count=16)
    direction = setup.get("direction", "NO H1 SETUP") if setup else "M5 HOOK MONITORING / NO H1 ENTRY"
    ax.set_title(
        f"NDS DOUBLE HOOK MTF | {name} | M5 | HEIKIN ASHI | LAST 150 | {direction}",
        fontsize=17, fontweight="bold", pad=15
    )
    ax.set_ylabel("Heikin Ashi price", fontsize=12)
    ax.set_xlabel("UTC time", fontsize=11)
    if pattern or trade:
        ax.legend(loc="upper left", fontsize=9.5, ncol=2, framealpha=0.96)
    ax.tick_params(axis="both", labelsize=10)
    fig.tight_layout()

    path = CHART_DIR / f"nds_{name.lower()}_m5.png"
    fig.savefig(path, dpi=200, bbox_inches="tight")
    plt.close(fig)
    return path


def make_charts(name, m5, h1, setup=None, pattern=None, trade=None, candidate=None, lawful_hook=None):
    return (
        make_h1_chart(name, h1, lawful_hook),
        make_m5_chart(name, m5, setup, pattern, trade),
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
    m5, h1 = fetch_market_data(market)
    last = float(m5.iloc[-1]["close"])
    h1_hook = detect_h1_lawful_hook(h1)
    h1_setup = None
    if h1_hook and h1_hook["status"] == "VALID":
        h1_setup = {
            "direction": h1_hook["direction"],
            "target": float(h1_hook["target"]),
            "c_time": pd.Timestamp(h1_hook["n3_time"]),
            "key": h1_hook["key"],
        }

    open_before = get_open_trade(con, name)
    signal_text = ""
    if open_before:
        trade_status = manage_open_trade(con, name, m5)
        if trade_status and trade_status["closed"]:
            signal_text = f"TRADE CLOSED {trade_status['result']} @ {fmt(trade_status['exit'])}"

    pattern = detect_flag123(m5, h1_setup)
    if (h1_setup and pattern and pattern.get("status") in ("LONG", "SHORT")
            and pattern["direction"] == h1_setup["direction"]
            and not get_open_trade(con, name)):
        key = f"{h1_setup['key']}|{pattern['signal_time'].isoformat()}|{pattern['direction']}"
        if key != get_last_signal_key(con, name):
            pattern["setup_key"] = key
            open_paper_trade(con, name, pattern)
            set_last_signal_key(con, name, key)
            signal_text = (
                f"{'🟢 LONG' if pattern['direction']=='LONG' else '🔴 SHORT'} PAPER SIGNAL\\n"
                f"Entry: {fmt(pattern['entry'])}\\nSL: {fmt(pattern['sl'])}\\n"
                f"TP: {fmt(pattern['tp'])}\\nRR: {pattern['rr']:.2f}\\n"
                f"H1 flag-hook + M5 two-hook breakout confirmed\\n"
                f"Time: {pattern['signal_time']}"
            )

    current = get_open_trade(con, name)
    stats = performance_stats(con, name)
    if h1_hook:
        ratio_text = f"{h1_hook['ratio']:.2f}%" if h1_hook.get("ratio") is not None else "forming"
        h1_text = (
            f"H1: <b>NEWEST {h1_hook['direction']} FLAG-HOOK | {h1_hook['status']}</b>\\n"
            f"START: {fmt(h1_hook['start'])} | N1: {fmt(h1_hook['n1'])}"
        )
        for label, key in (("1", "node1"), ("N2", "n2"), ("N3", "n3")):
            value = h1_hook.get(key)
            if value is not None:
                h1_text += f" | {label}: {fmt(value)}"
        h1_text += f"\\nReturn / initial flag: {ratio_text}"
        if h1_hook.get("target") is not None:
            h1_text += f"\\n86.4% target: {fmt(h1_hook['target'])}"
    else:
        h1_text = "H1: <b>WAITING FOR FIRST CONFIRMED FLAG-HOOK NODES</b>"

    if pattern and pattern.get("status") == "MONITORING":
        hooks = pattern.get("all_hooks", [])
        positive_count = sum(1 for h in hooks if h.get("direction") == "LONG")
        negative_count = sum(1 for h in hooks if h.get("direction") == "SHORT")
        m5_text = (
            f"M5: <b>SEMICIRCULAR HOOK MONITORING</b>\\n"
            f"Positive hooks: {positive_count} | Negative hooks: {negative_count}\\n"
            f"All confirmed M5 hooks are plotted independently of H1.\\n"
            f"No complete breakout; no entry."
        )
    elif pattern:
        nodes_text = " | ".join(
            f"{label}: {fmt(price)}"
            for label, price in zip(pattern.get("node_labels", []), pattern.get("node_prices", []))
        )
        if pattern["status"] == "BREAKOUT_ONLY":
            m5_text = (
                f"M5: <b>{pattern['direction']} BREAKOUT OBSERVED (NO VALID H1 HOOK)</b>\\n"
                f"{nodes_text}\\n"
                f"Hook ratios: {pattern['hook_ratios'][0]:.1f}% / {pattern['hook_ratios'][1]:.1f}%\\n"
                f"Break level: {fmt(pattern['trigger_level'])} | Close: {fmt(pattern['entry'])}\\n"
                f"No H1 authorization, therefore no entry."
            )
        elif pattern["status"] == "WAIT_BREAKOUT":
            aligned = bool(h1_setup and pattern["direction"] == h1_setup["direction"])
            m5_text = (
                f"M5: <b>{'H1-ALIGNED SETUP WAITING' if aligned else 'MONITORING ONLY'}</b> "
                f"({pattern['direction']})\\n"
                f"{nodes_text}\\n"
                f"Hook ratios: {pattern['hook_ratios'][0]:.1f}% / {pattern['hook_ratios'][1]:.1f}%\\n"
                f"Break level: {fmt(pattern['trigger_level'])}\\n"
                f"Waiting for an M5 candle to close beyond the hook boundary."
                + ("" if aligned else " No matching valid H1 hook.")
            )
        else:
            m5_text = (
                f"M5: <b>{pattern['direction']} TWO-HOOK CONFIRMED</b>\\n"
                f"{nodes_text}\\n"
                f"Hook ratios: {pattern['hook_ratios'][0]:.1f}% / {pattern['hook_ratios'][1]:.1f}%\\n"
                f"Break level: {fmt(pattern['trigger_level'])}\\n"
                f"Entry {fmt(pattern['entry'])} | RR {pattern['rr']:.2f}\\n"
                f"H1 target: {fmt(pattern['tp'])}"
            )
    else:
        m5_text = "M5: Scanning continuously for positive and negative semicircular two-hook patterns."

    if current:
        _, _, _, entry, sl, tp, qty = current
        is_long = float(sl) < float(entry)
        floating = ((last-float(entry))/float(entry)*100) if is_long else ((float(entry)-last)/float(entry)*100)
        direction = "LONG" if is_long else "SHORT"
        open_text = (
            f"Open paper trade: <b>{direction}</b>\\n"
            f"Entry {fmt(entry)} | SL {fmt(sl)} | TP {fmt(tp)}\\n"
            f"Last {fmt(last)} | Floating PnL {floating:+.2f}%"
        )
        chart_trade = {"entry": float(entry), "sl": float(sl), "tp": float(tp)}
    else:
        open_text = "Open paper trade: none"
        chart_trade = None
        if pattern and pattern.get("status") in ("LONG", "SHORT"):
            chart_trade = {"entry": pattern["entry"], "sl": pattern["sl"], "tp": pattern["tp"]}

    report = (
        f"📊 <b>NDS FLAG-HOOK MTF | {name}</b>\\n"
        f"Market: {market['symbol']} | Last: {fmt(last)}\\n\\n"
        f"{h1_text}\\n\\n{m5_text}\\n\\n{open_text}\\n\\n"
        f"<b>Closed paper performance</b>\\n"
        f"Trades: {stats['trades']} | Wins: {stats['wins']} | Losses: {stats['losses']}\\n"
        f"Win rate: {stats['win_rate']:.2f}%\\n"
        f"Net PnL: {stats['net_pnl']:+.4f}\\n"
        f"Sum of trade PnL%: {stats['net_pct']:+.2f}%\\n\\n"
        f"<i>Paper trading only. No live orders.</i>"
    )
    report_dir = Path("reports")
    report_dir.mkdir(parents=True, exist_ok=True)
    clean_report = (report.replace("<b>", "").replace("</b>", "")
                    .replace("<i>", "").replace("</i>", ""))
    (report_dir / f"nds_{name.lower()}_report.txt").write_text(clean_report, encoding="utf-8")
    log.info("TELEGRAM REPORT | %s\\n%s", name, clean_report)
    charts = make_charts(name, m5, h1, h1_setup, pattern, chart_trade, None, h1_hook)
    return report, charts, signal_text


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
                            "H1 | Heikin Ashi | structure"
                            if "_h1." in str(chart)
                            else "M5 | Heikin Ashi | last 150 candles"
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
