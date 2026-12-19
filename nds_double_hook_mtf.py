#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
NDS DOUBLE HOOK MTF - BOOK-BASED FLAG123 VERSION

Filename and workflow contract preserved:
  nds_double_hook_mtf.py
  nds_double_hook.yml
  DB: nds_double_hook.sqlite3

Strategy:
  M15: identify a confirmed directional swing sequence and a deep correction
       between 86.4% and 100% of the preceding impulse.
  M1: in the M15 direction, identify a 1-2-3 structure:
       LONG  = low(1) -> high(2) -> higher low(3), then close above node 2.
       SHORT = high(1) -> low(2) -> lower high(3), then close below node 2.
  Filters: leg symmetry and M15 86.4% correction zone.
  Execution: paper trading only. No private exchange keys and no live orders.

Important:
  "Flag123" is operationalized explicitly as the three-node pullback plus
  break of node 2. This is a rule-based implementation, not a claim that
  profitability is guaranteed. Validate it with historical data before use.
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

M15_HISTORY = 700
M1_HISTORY = 700
CHART_CANDLES = 100

# M15 impulse and correction filters
MIN_IMPULSE_ATR = 2.0
MIN_CORRECTION_ATR = 0.8
MIN_BEAR_CORRECTION_ATR = MIN_CORRECTION_ATR
RETRACE_MIN = 0.864
RETRACE_MAX = 1.0

# Symmetry: shorter/longer measured leg ratio must be at least this value.
# 0.50 means the two legs may differ by up to 2:1.
SYMMETRY_MIN_RATIO = 0.50

SIGNAL_LOOKBACK_MINUTES = 10
PAPER_QUANTITY = 1.0
MIN_RR = float(os.getenv("MIN_RR", "0"))
REQUEST_TIMEOUT = 25
USER_AGENT = "NDS-Double-Hook-MTF/2.0"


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
    return clean_closed_candles(df, int(interval)).tail(
        M1_HISTORY if int(interval) == 1 else M15_HISTORY
    ).reset_index(drop=True)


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
        m1 = fetch_spot_ohlc(market["symbol"], 1)
        m15 = fetch_spot_ohlc(market["symbol"], 15)
    else:
        m1 = fetch_futures_ohlc(market["symbol"], "1m")
        m15 = fetch_futures_ohlc(market["symbol"], "15m")
    if len(m1) < 80 or len(m15) < 40:
        raise RuntimeError(f"Insufficient candles: M1={len(m1)}, M15={len(m15)}")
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
# M15: DIRECTION + DEEP CORRECTION SETUP
# ============================================================

def detect_m15_setup(m15):
    """
    LONG:
      A = confirmed swing low, B = later swing high, C = later swing low.
      Correction (B-C)/(B-A) must be 86.4% to less than 100%.

    SHORT:
      A = confirmed swing high, B = later swing low, C = later swing high.
      Correction (C-B)/(A-B) must be 86.4% to less than 100%.

    A full break of A invalidates the old setup.
    """
    df = add_atr(m15).reset_index(drop=True)
    highs, lows = find_pivots(df)
    candidates = []

    # Long impulse and bearish correction
    for a in lows:
        for b in highs:
            if b <= a:
                continue
            pa, pb = float(df.loc[a, "low"]), float(df.loc[b, "high"])
            leg = pb - pa
            atr = df.loc[a, "atr"]
            if leg <= 0 or pd.isna(atr) or atr <= 0 or leg / atr < MIN_IMPULSE_ATR:
                continue
            for c in lows:
                if c <= b:
                    continue
                pc = float(df.loc[c, "low"])
                retr = (pb - pc) / leg
                atr_c = df.loc[c, "atr"]
                if not (RETRACE_MIN <= retr < RETRACE_MAX):
                    continue
                if pd.isna(atr_c) or atr_c <= 0 or (pb-pc)/atr_c < MIN_CORRECTION_ATR:
                    continue
                if len(df) - 1 - c > 80:
                    continue
                candidates.append({
                    "direction": "LONG", "a_idx": a, "b_idx": b, "c_idx": c,
                    "a": pa, "b": pb, "c": pc,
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
            leg = pa - pb
            atr = df.loc[a, "atr"]
            if leg <= 0 or pd.isna(atr) or atr <= 0 or leg / atr < MIN_IMPULSE_ATR:
                continue
            for c in highs:
                if c <= b:
                    continue
                pc = float(df.loc[c, "high"])
                retr = (pc - pb) / leg
                atr_c = df.loc[c, "atr"]
                if not (RETRACE_MIN <= retr < RETRACE_MAX):
                    continue
                if pd.isna(atr_c) or atr_c <= 0 or (pc-pb)/atr_c < MIN_BEAR_CORRECTION_ATR:
                    continue
                if len(df) - 1 - c > 80:
                    continue
                candidates.append({
                    "direction": "SHORT", "a_idx": a, "b_idx": b, "c_idx": c,
                    "a": pa, "b": pb, "c": pc,
                    "retracement": retr * 100,
                    "target": pc - 0.864 * (pc-pb),
                    "a_time": df.loc[a, "time"], "b_time": df.loc[b, "time"],
                    "c_time": df.loc[c, "time"],
                    "key": f"S|{df.loc[a,'time'].isoformat()}|{df.loc[b,'time'].isoformat()}|{df.loc[c,'time'].isoformat()}"
                })

    if not candidates:
        return None
    return max(candidates, key=lambda x: x["c_idx"])


# ============================================================
# M1: FLAG123 IN THE M15 DIRECTION
# ============================================================

def symmetry_ok(first_leg, second_leg):
    if first_leg <= 0 or second_leg <= 0:
        return False, 0.0
    ratio = min(first_leg, second_leg) / max(first_leg, second_leg)
    return ratio >= SYMMETRY_MIN_RATIO, ratio


def detect_flag123(m1, setup):
    """
    LONG nodes: 1=L, 2=H, 3=L where node 3 is above node 1.
    Trigger: a recent CLOSED candle closes above node 2.

    SHORT nodes: 1=H, 2=L, 3=H where node 3 is below node 1.
    Trigger: a recent CLOSED candle closes below node 2.

    A wick is allowed to cross the invalidation level; a candle CLOSE beyond
    node 1 invalidates the setup before the breakout.
    """
    df = m1.reset_index(drop=True).copy()
    highs, lows = find_pivots(df)
    nodes = ordered_nodes(df, highs, lows)
    correction_time = pd.Timestamp(setup["c_time"])
    nodes = [n for n in nodes if pd.Timestamp(df.loc[n[0], "time"]) >= correction_time]
    if len(nodes) < 3:
        return None

    direction = setup["direction"]
    cutoff = pd.Timestamp.now(tz="UTC") - pd.Timedelta(minutes=SIGNAL_LOOKBACK_MINUTES)
    candidates = []

    for k in range(len(nodes)-2):
        n1, n2, n3 = nodes[k:k+3]
        i1, t1, p1 = n1
        i2, t2, p2 = n2
        i3, t3, p3 = n3
        if not (i1 < i2 < i3):
            continue

        if direction == "LONG":
            if (t1, t2, t3) != ("L", "H", "L"):
                continue
            if not (p3 > p1 and p2 > p1):
                continue
            # Close below node 1 before breakout invalidates the pattern.
            if (df.loc[i1:i3, "close"] < p1).any():
                continue
            ok, sym = symmetry_ok(p2-p1, p2-p3)
            trigger_level = p2
            stop = min(p1, p3)
        else:
            if (t1, t2, t3) != ("H", "L", "H"):
                continue
            if not (p3 < p1 and p1 > p2):
                continue
            if (df.loc[i1:i3, "close"] > p1).any():
                continue
            ok, sym = symmetry_ok(p1-p2, p3-p2)
            trigger_level = p2
            stop = max(p1, p3)

        if not ok:
            continue

        # A setup is only actionable if it is recent and its trigger candle
        # closed after node 3. No replay of old breakouts.
        for j in range(i3+1, len(df)):
            candle_time = pd.Timestamp(df.loc[j, "time"])
            if candle_time < cutoff:
                continue
            close = float(df.loc[j, "close"])
            triggered = close > trigger_level if direction == "LONG" else close < trigger_level
            if not triggered:
                continue

            entry = close
            target = float(setup["target"])
            if direction == "LONG":
                if not (stop < entry < target):
                    continue
                risk, reward = entry-stop, target-entry
            else:
                if not (target < entry < stop):
                    continue
                risk, reward = stop-entry, entry-target

            rr = reward/risk if risk > 0 else 0.0
            if rr < MIN_RR:
                continue

            candidates.append({
                "direction": direction,
                "n1_idx": i1, "n2_idx": i2, "n3_idx": i3,
                "n1": p1, "n2": p2, "n3": p3,
                "trigger_level": trigger_level,
                "entry": entry, "sl": stop, "tp": target, "rr": rr,
                "symmetry": sym,
                "signal_time": df.loc[j, "time"],
                "signal_idx": j,
                "setup_key": setup["key"],
                "status": direction
            })
            break

    if candidates:
        return max(candidates, key=lambda x: x["signal_idx"])

    # Show the latest valid, not-yet-triggered Flag123 as a waiting structure.
    waiting = []
    for k in range(len(nodes)-2):
        n1, n2, n3 = nodes[k:k+3]
        i1, t1, p1 = n1
        i2, t2, p2 = n2
        i3, t3, p3 = n3
        if direction == "LONG" and (t1,t2,t3) == ("L","H","L") and p3 > p1:
            ok, sym = symmetry_ok(p2-p1, p2-p3)
            stop = min(p1,p3)
        elif direction == "SHORT" and (t1,t2,t3) == ("H","L","H") and p3 < p1:
            ok, sym = symmetry_ok(p1-p2, p3-p2)
            stop = max(p1,p3)
        else:
            continue
        if not ok:
            continue
        waiting.append({
            "direction": direction, "n1_idx": i1, "n2_idx": i2, "n3_idx": i3,
            "n1": p1, "n2": p2, "n3": p3,
            "trigger_level": p2, "sl": stop, "tp": float(setup["target"]),
            "symmetry": sym, "status": "WAIT_BREAKOUT"
        })
    return max(waiting, key=lambda x: x["n3_idx"]) if waiting else None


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
# CHART
# ============================================================

def make_chart(name, m1, setup=None, pattern=None, trade=None):
    df = m1.tail(CHART_CANDLES).reset_index(drop=True)
    if df.empty:
        return None

    fig, ax = plt.subplots(figsize=(18, 10), dpi=170)
    ax.set_facecolor("#fbfcfe")
    width = 0.70
    offset = len(m1)-len(df)

    for i, row in df.iterrows():
        o,h,l,c = map(float, (row["open"],row["high"],row["low"],row["close"]))
        color = "#16a34a" if c >= o else "#dc2626"
        ax.vlines(i, l, h, color=color, linewidth=1.2, zorder=2)
        body_h = max(abs(c-o), max(h-l,1e-9)*0.025)
        ax.add_patch(Rectangle(
            (i-width/2, min(o,c)), width, body_h,
            facecolor=color, edgecolor=color, linewidth=0.7, zorder=3
        ))

    if setup:
        ax.axhline(setup["a"], color="#64748b", linestyle=":", linewidth=1.2,
                   label=f"M15 A {setup['a']:.2f}")
        ax.axhline(setup["b"], color="#0f766e", linestyle=":", linewidth=1.2,
                   label=f"M15 B {setup['b']:.2f}")
        ax.axhline(setup["c"], color="#a16207", linestyle=":", linewidth=1.2,
                   label=f"M15 C {setup['c']:.2f}")
        ax.axhline(setup["target"], color="#2563eb", linestyle="--", linewidth=1.8,
                   label=f"86.4% target {setup['target']:.2f}")

    if pattern:
        labels = [
            ("N1", pattern.get("n1"), pattern.get("n1_idx")),
            ("N2", pattern.get("n2"), pattern.get("n2_idx")),
            ("N3", pattern.get("n3"), pattern.get("n3_idx"))
        ]
        for label, price, idx in labels:
            if price is None or idx is None:
                continue
            x = idx-offset
            if 0 <= x < len(df):
                ax.scatter([x],[price],s=110,zorder=6,edgecolors="white",linewidths=1.2)
                ax.annotate(label,(x,price),xytext=(0,12),textcoords="offset points",
                            ha="center",fontsize=12,fontweight="bold",
                            bbox={"boxstyle":"round,pad=0.25","fc":"white","alpha":0.95})
        level = pattern.get("trigger_level")
        if level is not None:
            ax.axhline(level,color="#0891b2",linestyle="-.",linewidth=1.6,
                       label=f"Flag123 trigger {level:.2f}")

    if trade:
        for key,label,color in [
            ("entry","ENTRY","#0f766e"),("sl","SL","#dc2626"),("tp","TP","#2563eb")
        ]:
            if trade.get(key) is not None:
                ax.axhline(trade[key],color=color,linestyle="--",linewidth=1.8,
                           label=f"{label} {trade[key]:.2f}")

    # Keep chart zoomed to visible candles and structural nodes.
    vals = [float(df["low"].min()), float(df["high"].max())]
    if pattern:
        vals += [float(pattern[k]) for k in ("n1","n2","n3") if pattern.get(k) is not None]
    ymin,ymax=min(vals),max(vals)
    pad=max((ymax-ymin)*0.10,abs(ymax)*0.0005)
    ax.set_ylim(ymin-pad,ymax+pad)
    ax.set_xlim(-1,len(df))
    step=max(1,len(df)//10)
    ticks=list(range(0,len(df),step))
    ax.set_xticks(ticks)
    ax.set_xticklabels([df.loc[i,"time"].strftime("%H:%M") for i in ticks],fontsize=9)
    ax.grid(True,alpha=0.22)
    direction = setup["direction"] if setup else "NO M15 SETUP"
    ax.set_title(f"NDS DOUBLE HOOK MTF | {name} | M1 | {direction}",
                 fontsize=15,fontweight="bold")
    ax.set_ylabel("Price")
    ax.legend(loc="upper left",fontsize=8,ncol=2)
    fig.tight_layout()

    path=CHART_DIR/f"nds_{name.lower()}_m1.png"
    fig.savefig(path,dpi=170,bbox_inches="tight")
    plt.close(fig)
    return path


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
    setup=detect_m15_setup(m15)
    open_before=get_open_trade(con,name)
    trade_status=None
    signal_text=""

    if open_before:
        trade_status=manage_open_trade(con,name,m1)
        if trade_status and trade_status["closed"]:
            signal_text=f"TRADE CLOSED {trade_status['result']} @ {fmt(trade_status['exit'])}"

    pattern=detect_flag123(m1,setup) if setup else None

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
                f"Symmetry: {pattern['symmetry']:.2f}\n"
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
        m15_text="M15: <b>NO VALID DIRECTIONAL SETUP</b>"

    if pattern:
        if pattern["status"]=="WAIT_BREAKOUT":
            m1_text=(
                f"M1: <b>FLAG123 WAITING</b> ({pattern['direction']})\n"
                f"N1 {fmt(pattern['n1'])} | N2 {fmt(pattern['n2'])} | N3 {fmt(pattern['n3'])}\n"
                f"Break level: {fmt(pattern['trigger_level'])}\n"
                f"Symmetry ratio: {pattern['symmetry']:.2f}"
            )
        else:
            m1_text=(
                f"M1: <b>{pattern['direction']} FLAG123 CONFIRMED</b>\n"
                f"N1 {fmt(pattern['n1'])} | N2 {fmt(pattern['n2'])} | N3 {fmt(pattern['n3'])}\n"
                f"Entry {fmt(pattern['entry'])} | RR {pattern['rr']:.2f}"
            )
    else:
        m1_text="M1: Waiting for a valid Flag123 in M15 direction."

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

    chart=make_chart(name,m1,setup,pattern,chart_trade)
    return report,chart,signal_text


def main():
    con=db_connect()
    try:
        for name,market in MARKETS.items():
            try:
                report,chart,signal=analyze_symbol(con,name,market)
                telegram_send_message(report)
                if chart:
                    telegram_send_photo(chart,f"NDS Double Hook MTF | {name} | M1")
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
