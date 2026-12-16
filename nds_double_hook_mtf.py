#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
NDS Double Hook MTF
M15: bullish impulse followed by bearish correction >= 86.4% of that impulse.
M1: two consecutive bullish hooks, then a close above both hook highs.
Paper trading only. No private API keys and no live orders.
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

# BTC: Kraken Spot. GOLD: Kraken Futures public chart API.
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

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID") or os.getenv("TELEGRAM_CHAT", "")

ATR_PERIOD = 14
PIVOT_LEFT = 3
PIVOT_RIGHT = 3
MIN_BULL_LEG_ATR = 2.0
MIN_BEAR_CORRECTION_ATR = 0.8
M15_RETRACE_TRIGGER = 0.864
M15_TP_RETRACE = 0.864

M1_HISTORY = 700
M15_HISTORY = 700
CHART_CANDLES = 120
PAPER_QUANTITY = 1.0

# No minimum RR filter is imposed by default. Set to 1.0, 1.5, etc. if desired.
MIN_RR = float(os.getenv("MIN_RR", "0"))
SIGNAL_LOOKBACK_MINUTES = 10  # workflow runs every 5 minutes

REQUEST_TIMEOUT = 25
USER_AGENT = "NDS-Double-Hook-MTF/1.0"


# ============================================================
# LOGGING / DATABASE
# ============================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
log = logging.getLogger("NDS")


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
    row = con.execute(
        """SELECT id, setup_key, signal_time, entry, stop_loss,
                  take_profit, quantity
           FROM trades
           WHERE symbol=? AND status='OPEN'
           ORDER BY id DESC LIMIT 1""",
        (symbol,)
    ).fetchone()
    return row


def get_last_signal_key(con, symbol):
    row = con.execute(
        "SELECT last_signal_key FROM signals WHERE symbol=?", (symbol,)
    ).fetchone()
    return row[0] if row else None


def set_last_signal_key(con, symbol, key):
    con.execute(
        """INSERT INTO signals(symbol,last_signal_key) VALUES(?,?)
           ON CONFLICT(symbol) DO UPDATE SET last_signal_key=excluded.last_signal_key""",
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


def fetch_spot_ohlc(pair, interval):
    url = "https://api.kraken.com/0/public/OHLC"
    data = http_get(url, {"pair": pair, "interval": interval})
    if data.get("error"):
        raise RuntimeError(f"Kraken Spot error: {data['error']}")
    result = data.get("result", {})
    pair_key = next((k for k in result.keys() if k != "last"), None)
    if not pair_key:
        raise RuntimeError(f"No OHLC data returned for {pair}")
    rows = result[pair_key]
    df = pd.DataFrame(
        rows,
        columns=["time", "open", "high", "low", "close", "vwap", "volume", "count"]
    )
    df = df[["time", "open", "high", "low", "close", "volume"]].copy()
    df["time"] = pd.to_datetime(df["time"].astype(float), unit="s", utc=True)
    for col in ["open", "high", "low", "close", "volume"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    return clean_closed_candles(df, interval)


def fetch_futures_ohlc(symbol, resolution):
    # Kraken Futures public chart endpoint:
    # /api/charts/{price_type}/{symbol}/{resolution}
    now = int(datetime.now(timezone.utc).timestamp())
    minutes = 1 if resolution == "1m" else 15
    start = now - (M1_HISTORY if minutes == 1 else M15_HISTORY) * minutes * 60
    url = f"https://futures.kraken.com/api/charts/v1/trade/{symbol}/{resolution}"
    data = http_get(url, {"from": start, "to": now})

    candles = data.get("candles")
    if candles is None and isinstance(data.get("result"), dict):
        candles = data["result"].get("candles")
    if not candles:
        raise RuntimeError(f"No Futures candles returned for {symbol} {resolution}")

    df = pd.DataFrame(candles)
    rename = {
        "time": "time", "open": "open", "high": "high",
        "low": "low", "close": "close", "volume": "volume"
    }
    df = df.rename(columns=rename)
    required = ["time", "open", "high", "low", "close"]
    if not all(c in df.columns for c in required):
        raise RuntimeError(f"Unexpected Kraken Futures candle format: {list(df.columns)}")

    # Kraken Futures chart timestamps are normally milliseconds.
    raw_time = pd.to_numeric(df["time"], errors="coerce")
    unit = "ms" if raw_time.dropna().median() > 10**11 else "s"
    df["time"] = pd.to_datetime(raw_time, unit=unit, utc=True)
    if "volume" not in df:
        df["volume"] = 0.0
    for col in ["open", "high", "low", "close", "volume"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    return clean_closed_candles(df[["time", "open", "high", "low", "close", "volume"]], minutes)


def clean_closed_candles(df, interval_minutes):
    df = df.dropna(subset=["time", "open", "high", "low", "close"]).copy()
    df = df.sort_values("time").drop_duplicates("time").reset_index(drop=True)
    now = pd.Timestamp.now(tz="UTC")
    # Ignore the still-forming candle. Candle timestamp is its opening time.
    df = df[df["time"] + pd.Timedelta(minutes=interval_minutes) <= now]
    return df.reset_index(drop=True)


def fetch_market_data(market):
    kind = market["kind"]
    symbol = market["symbol"]
    if kind == "spot":
        m1 = fetch_spot_ohlc(symbol, 1)
        m15 = fetch_spot_ohlc(symbol, 15)
    else:
        m1 = fetch_futures_ohlc(symbol, "1m")
        m15 = fetch_futures_ohlc(symbol, "15m")
    if len(m1) < 100 or len(m15) < 50:
        raise RuntimeError(f"Not enough candles for {symbol}: M1={len(m1)}, M15={len(m15)}")
    return m1, m15


# ============================================================
# INDICATORS AND PIVOTS
# ============================================================

def add_atr(df, period=ATR_PERIOD):
    out = df.copy()
    prev_close = out["close"].shift(1)
    tr = pd.concat([
        out["high"] - out["low"],
        (out["high"] - prev_close).abs(),
        (out["low"] - prev_close).abs()
    ], axis=1).max(axis=1)
    out["atr"] = tr.rolling(period).mean()
    return out


def find_pivots(df, left=PIVOT_LEFT, right=PIVOT_RIGHT):
    """Confirmed fractal pivots. A pivot is only available after right bars close."""
    highs = []
    lows = []
    h = df["high"].to_numpy()
    l = df["low"].to_numpy()

    for i in range(left, len(df) - right):
        high_window = h[i-left:i+right+1]
        low_window = l[i-left:i+right+1]

        if h[i] == np.max(high_window) and np.sum(high_window == h[i]) == 1:
            highs.append(i)
        if l[i] == np.min(low_window) and np.sum(low_window == l[i]) == 1:
            lows.append(i)

    return highs, lows


# ============================================================
# M15 SETUP: BULLISH IMPULSE + DEEP BEARISH CORRECTION
# ============================================================

def detect_m15_setup(m15):
    """
    Returns latest valid:
      A = start of prior bullish impulse (swing low)
      B = end of bullish impulse (swing high)
      C = end/current low of bearish correction
      TP = 86.4% upward retracement of bearish correction C->B

    The bearish correction must retrace at least 86.4% of A->B.
    """
    data = add_atr(m15).reset_index(drop=True)
    pivot_highs, pivot_lows = find_pivots(data)

    candidates = []
    for a_idx in pivot_lows:
        a_price = float(data.loc[a_idx, "low"])
        atr_a = data.loc[a_idx, "atr"]
        if pd.isna(atr_a) or atr_a <= 0:
            continue

        for b_idx in pivot_highs:
            if b_idx <= a_idx:
                continue
            b_price = float(data.loc[b_idx, "high"])
            bull_range = b_price - a_price
            if bull_range <= 0 or bull_range / float(atr_a) < MIN_BULL_LEG_ATR:
                continue

            for c_idx in pivot_lows:
                if c_idx <= b_idx:
                    continue
                c_price = float(data.loc[c_idx, "low"])
                correction_range = b_price - c_price
                if correction_range <= 0:
                    continue

                retracement = correction_range / bull_range

                # A full break below A invalidates this bullish impulse/correction setup.
                if not (M15_RETRACE_TRIGGER <= retracement < 1.0):
                    continue

                atr_b = data.loc[b_idx, "atr"]
                if pd.isna(atr_b) or atr_b <= 0:
                    continue
                if correction_range / float(atr_b) < MIN_BEAR_CORRECTION_ATR:
                    continue

                # Use latest confirmed correction pivot; require the setup to be recent.
                age = len(data) - 1 - c_idx
                if age > 80:
                    continue

                tp = c_price + M15_TP_RETRACE * (b_price - c_price)
                candidates.append({
                    "a_idx": a_idx, "b_idx": b_idx, "c_idx": c_idx,
                    "a": a_price, "b": b_price, "c": c_price,
                    "correction_pct": retracement * 100.0,
                    "tp": tp,
                    "a_time": data.loc[a_idx, "time"],
                    "b_time": data.loc[b_idx, "time"],
                    "c_time": data.loc[c_idx, "time"],
                    "key": f"{data.loc[a_idx, 'time'].isoformat()}|{data.loc[b_idx, 'time'].isoformat()}|{data.loc[c_idx, 'time'].isoformat()}"
                })

    if not candidates:
        return None

    # Most recent correction pivot wins.
    return max(candidates, key=lambda x: x["c_idx"])


# ============================================================
# M1: TWO CONSECUTIVE BULLISH HOOKS
# ============================================================

def hook_is_valid(df, start_idx, high_idx, pullback_idx):
    """
    Hook definition:
      start swing low -> swing high -> pullback swing low.
    Wick may cross start, but no CLOSED candle may close below start.
    """
    if not (start_idx < high_idx < pullback_idx):
        return False

    start_price = float(df.loc[start_idx, "low"])
    high_price = float(df.loc[high_idx, "high"])
    pullback_price = float(df.loc[pullback_idx, "low"])

    if high_price <= start_price:
        return False

    closes = df.loc[start_idx:pullback_idx, "close"]
    if (closes < start_price).any():
        return False

    # A pullback must exist; avoid accepting a straight-line rise.
    if pullback_price >= high_price:
        return False

    return True


def detect_double_hook(m1, setup):
    """
    Finds two chained hooks:
      Hook 1: S1 -> H1 -> P1
      Hook 2: S2=P1 -> H2 -> P2
    Then waits for a RECENT closed M1 candle above max(H1,H2).

    S2 is the second hook's origin and is used as SL.
    """
    df = m1.reset_index(drop=True).copy()
    pivot_highs, pivot_lows = find_pivots(df)

    correction_time = pd.Timestamp(setup["c_time"])
    eligible_lows = [i for i in pivot_lows if df.loc[i, "time"] >= correction_time]
    eligible_highs = [i for i in pivot_highs if df.loc[i, "time"] >= correction_time]

    # Chronological deterministic scan. Stop at the first valid chained pair
    # for each S1, avoiding combinatorial nested searches.
    candidates = []

    for s1 in eligible_lows:
        first_hook = None

        for h1 in (x for x in eligible_highs if x > s1):
            for p1 in (x for x in eligible_lows if x > h1):
                if hook_is_valid(df, s1, h1, p1):
                    first_hook = (h1, p1)
                    break
            if first_hook:
                break

        if not first_hook:
            continue

        h1, p1 = first_hook
        s2 = p1
        second_hook = None

        for h2 in (x for x in eligible_highs if x > s2 and x != h1):
            for p2 in (x for x in eligible_lows if x > h2):
                if hook_is_valid(df, s2, h2, p2):
                    second_hook = (h2, p2)
                    break
            if second_hook:
                break

        if not second_hook:
            continue

        h2, p2 = second_hook
        breakout_level = max(
            float(df.loc[h1, "high"]),
            float(df.loc[h2, "high"])
        )

        candidates.append({
            "s1_idx": s1, "h1_idx": h1, "p1_idx": p1,
            "s2_idx": s2, "h2_idx": h2, "p2_idx": p2,
            "s1": float(df.loc[s1, "low"]),
            "h1": float(df.loc[h1, "high"]),
            "s2": float(df.loc[s2, "low"]),
            "h2": float(df.loc[h2, "high"]),
            "p2": float(df.loc[p2, "low"]),
            "breakout_level": breakout_level,
            "hook1_time": df.loc[h1, "time"],
            "hook2_time": df.loc[h2, "time"],
            "p2_time": df.loc[p2, "time"],
        })

    if not candidates:
        return None

    # Most recently completed double-hook structure.
    hook = max(candidates, key=lambda x: x["p2_idx"])
    now = pd.Timestamp.now(tz="UTC")
    cutoff = now - pd.Timedelta(minutes=SIGNAL_LOOKBACK_MINUTES)

    # Breakout must be on a recent CLOSED candle. Historical breakouts must
    # not be replayed as fresh signals on a later GitHub Actions run.
    for i in range(hook["p2_idx"] + 1, len(df)):
        candle = df.loc[i]
        candle_time = pd.Timestamp(candle["time"])
        if candle_time < cutoff:
            continue
        if float(candle["close"]) > hook["breakout_level"]:
            entry = float(candle["close"])
            sl = hook["s2"]
            tp = float(setup["tp"])

            if not (sl < entry < tp):
                continue

            risk = entry - sl
            reward = tp - entry
            rr = reward / risk if risk > 0 else 0.0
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
                "status": "BUY"
            }

    return {
        **hook,
        "status": "WAIT_BREAKOUT",
        "breakout_level": hook["breakout_level"],
        "sl": hook["s2"],
        "tp": float(setup["tp"])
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
    pnl = (exit_price - entry) * quantity
    pnl_pct = ((exit_price - entry) / entry) * 100.0 if entry else 0.0
    con.execute(
        """UPDATE trades
           SET status='CLOSED', exit_time=?, exit_price=?, pnl=?, pnl_pct=?, result=?
           WHERE id=?""",
        (str(exit_time), exit_price, pnl, pnl_pct, result, trade_id)
    )
    con.commit()


def manage_open_trade(con, symbol, m1):
    trade = get_open_trade(con, symbol)
    if not trade:
        return None

    trade_id, setup_key, signal_time, entry, sl, tp, quantity = trade
    entry = float(entry)
    sl = float(sl)
    tp = float(tp)
    quantity = float(quantity)

    after = m1[m1["time"] > pd.Timestamp(signal_time)]
    exit_info = None

    for _, candle in after.iterrows():
        hit_sl = float(candle["low"]) <= sl
        hit_tp = float(candle["high"]) >= tp

        # Conservative rule: if both levels are touched in one candle, count SL first.
        if hit_sl:
            close_trade(con, trade_id, candle["time"], sl, "LOSS")
            exit_info = ("LOSS", sl)
            break
        if hit_tp:
            close_trade(con, trade_id, candle["time"], tp, "WIN")
            exit_info = ("WIN", tp)
            break

    if exit_info:
        return {"closed": True, "result": exit_info[0], "exit": exit_info[1]}

    last_price = float(m1.iloc[-1]["close"])
    floating_pnl = (last_price - entry) * quantity
    floating_pct = ((last_price - entry) / entry) * 100.0
    return {
        "closed": False,
        "entry": entry, "sl": sl, "tp": tp,
        "last": last_price,
        "floating_pnl": floating_pnl,
        "floating_pct": floating_pct,
        "rr": (tp-entry)/(entry-sl) if entry > sl else 0.0
    }


def open_paper_trade(con, symbol, signal):
    con.execute(
        """INSERT INTO trades
           (symbol, setup_key, signal_time, entry, stop_loss, take_profit,
            quantity, status)
           VALUES(?,?,?,?,?,?,?,'OPEN')""",
        (
            symbol, signal["setup_key"], signal["signal_time"].isoformat(),
            signal["entry"], signal["sl"], signal["tp"], PAPER_QUANTITY
        )
    )
    con.commit()


def performance_stats(con, symbol):
    rows = con.execute(
        """SELECT result, pnl, pnl_pct FROM trades
           WHERE symbol=? AND status='CLOSED'""",
        (symbol,)
    ).fetchall()
    wins = sum(1 for r in rows if r[0] == "WIN")
    losses = sum(1 for r in rows if r[0] == "LOSS")
    total = wins + losses
    net_pnl = sum(float(r[1] or 0) for r in rows)
    win_rate = (wins / total * 100.0) if total else 0.0
    return {
        "trades": total, "wins": wins, "losses": losses,
        "win_rate": win_rate, "net_pnl": net_pnl
    }


# ============================================================
# CHART
# ============================================================

def make_chart(symbol, m1, setup=None, hook=None, trade=None):
    """Render a zoomed, high-resolution M1 candlestick chart."""
    df = m1.tail(CHART_CANDLES).reset_index(drop=True)
    if df.empty:
        return None

    # Larger canvas and high DPI make the Telegram image readable on phones.
    fig, ax = plt.subplots(figsize=(20, 11), dpi=180)
    fig.patch.set_facecolor("white")
    ax.set_facecolor("#fbfcfe")

    width = 0.72
    up_color = "#16a34a"       # green bullish candles
    down_color = "#dc2626"     # red bearish candles
    wick_width = 1.35

    for i, row in df.iterrows():
        o, h, l, c = map(float, [row["open"], row["high"], row["low"], row["close"]])
        color = up_color if c >= o else down_color
        body_bottom = min(o, c)
        # Keep doji bodies visible without materially changing their price.
        body_height = max(abs(c - o), max(h - l, 1e-8) * 0.035)
        ax.vlines(i, l, h, color=color, linewidth=wick_width, zorder=2)
        rect = Rectangle(
            (i - width / 2, body_bottom), width, body_height,
            facecolor=color, edgecolor=color, linewidth=0.9, alpha=0.92,
            zorder=3
        )
        ax.add_patch(rect)

    # Structural and trade levels are drawn, but they must NOT determine the
    # chart scale. A distant TP used to squash all candles into a thin strip.
    if setup:
        ax.axhline(setup["tp"], color="#2563eb", linestyle="--", linewidth=1.8,
                   label=f"M15 TP 86.4%: {setup['tp']:.2f}", zorder=1)
        ax.axhline(setup["a"], color="#64748b", linestyle=":", linewidth=1.2,
                   label=f"M15 A: {setup['a']:.2f}", zorder=1)
        ax.axhline(setup["b"], color="#0f766e", linestyle=":", linewidth=1.2,
                   label=f"M15 B: {setup['b']:.2f}", zorder=1)
        ax.axhline(setup["c"], color="#a16207", linestyle=":", linewidth=1.2,
                   label=f"M15 C: {setup['c']:.2f}", zorder=1)

    if hook:
        offset = len(m1) - len(df)
        point_colors = {"S1": "#0284c7", "H1": "#f59e0b", "S2": "#16a34a",
                        "H2": "#dc2626", "P2": "#9333ea"}
        points = [
            ("S1", hook.get("s1"), hook.get("s1_idx")),
            ("H1", hook.get("h1"), hook.get("h1_idx")),
            ("S2", hook.get("s2"), hook.get("s2_idx")),
            ("H2", hook.get("h2"), hook.get("h2_idx")),
            ("P2", hook.get("p2"), hook.get("p2_idx")),
        ]
        for label, price, idx in points:
            if price is not None and idx is not None:
                x = idx - offset
                if 0 <= x < len(df):
                    color = point_colors[label]
                    ax.scatter([x], [price], s=95, color=color, edgecolors="white",
                               linewidths=1.2, zorder=6)
                    ax.annotate(label, (x, price), xytext=(0, 11),
                                textcoords="offset points", ha="center",
                                fontsize=11, fontweight="bold", color=color,
                                bbox={"boxstyle": "round,pad=0.2", "fc": "white",
                                      "ec": color, "alpha": 0.9}, zorder=7)

        level = hook.get("breakout_level")
        if level is not None:
            ax.axhline(level, color="#0891b2", linestyle="-.", linewidth=1.7,
                       label=f"Breakout: {level:.2f}", zorder=1)

    if trade:
        trade_levels = [
            (trade.get("entry"), "ENTRY", "#0f766e"),
            (trade.get("sl"), "SL", "#dc2626"),
            (trade.get("tp"), "TP", "#2563eb"),
        ]
        for price, label, color in trade_levels:
            if price is not None:
                ax.axhline(price, color=color, linestyle="--", linewidth=2.0,
                           label=f"{label}: {price:.2f}", zorder=1)

    # Zoom strictly to recent candles and nearby hook points, not remote TP/SL.
    visible_prices = [df["low"].min(), df["high"].max()]
    if hook:
        for key in ("s1", "h1", "s2", "h2", "p2"):
            value = hook.get(key)
            if value is not None and np.isfinite(float(value)):
                visible_prices.append(float(value))
    y_min, y_max = min(visible_prices), max(visible_prices)
    span = max(y_max - y_min, abs(y_max) * 0.001)
    padding = span * 0.10
    ax.set_ylim(y_min - padding, y_max + padding)
    ax.set_xlim(-1, len(df))

    tick_step = max(1, len(df) // 8)
    ticks = list(range(0, len(df), tick_step))
    labels = [df.loc[i, "time"].strftime("%H:%M") for i in ticks]
    ax.set_xticks(ticks)
    ax.set_xticklabels(labels, rotation=0, ha="center", fontsize=10)
    ax.tick_params(axis="y", labelsize=10)
    ax.set_title(f"NDS Double Hook MTF | {symbol} | M1", fontsize=17,
                 fontweight="bold", pad=14)
    ax.set_ylabel("Price", fontsize=12, fontweight="bold")
    ax.set_xlabel("UTC Time", fontsize=11)
    ax.grid(True, color="#94a3b8", alpha=0.22, linewidth=0.8)
    ax.legend(loc="upper left", fontsize=9, framealpha=0.95, ncol=2)
    fig.tight_layout(pad=1.6)

    path = CHART_DIR / f"nds_{symbol.lower()}_m1.png"
    fig.savefig(path, dpi=180, bbox_inches="tight", facecolor="white")
    plt.close(fig)
    return path


# ============================================================
# TELEGRAM
# ============================================================

def telegram_send_message(text):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        log.warning("Telegram secrets are not configured; message printed only.")
        print(text)
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    response = requests.post(
        url,
        data={"chat_id": TELEGRAM_CHAT_ID, "text": text, "parse_mode": "HTML"},
        timeout=REQUEST_TIMEOUT
    )
    response.raise_for_status()


def telegram_send_photo(path, caption):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID or not path:
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendPhoto"
    with open(path, "rb") as photo:
        response = requests.post(
            url,
            data={"chat_id": TELEGRAM_CHAT_ID, "caption": caption[:1000]},
            files={"photo": photo},
            timeout=REQUEST_TIMEOUT
        )
    response.raise_for_status()


def fmt_price(value):
    return f"{float(value):,.4f}"


# ============================================================
# MAIN ANALYSIS
# ============================================================

def analyze_symbol(con, name, market):
    m1, m15 = fetch_market_data(market)
    last_price = float(m1.iloc[-1]["close"])

    setup = detect_m15_setup(m15)
    open_trade = get_open_trade(con, name)
    trade_status = None
    hook = None
    signal_text = ""

    if open_trade:
        trade_status = manage_open_trade(con, name, m1)
        if trade_status and trade_status["closed"]:
            signal_text = f"TRADE CLOSED: {trade_status['result']} @ {fmt_price(trade_status['exit'])}"
        elif trade_status:
            signal_text = (
                f"OPEN BUY | Entry {fmt_price(trade_status['entry'])} | "
                f"SL {fmt_price(trade_status['sl'])} | TP {fmt_price(trade_status['tp'])} | "
                f"Floating {trade_status['floating_pct']:+.2f}%"
            )

    if setup:
        hook = detect_double_hook(m1, setup)

        if hook and hook["status"] == "BUY" and not get_open_trade(con, name):
            last_key = get_last_signal_key(con, name)
            signal_key = f"{setup['key']}|{hook['signal_time'].isoformat()}"
            if signal_key != last_key:
                open_paper_trade(con, name, hook)
                set_last_signal_key(con, name, signal_key)
                signal_text = (
                    f"🟢 <b>BUY SIGNAL</b>\n"
                    f"Entry: {fmt_price(hook['entry'])}\n"
                    f"SL: {fmt_price(hook['sl'])}\n"
                    f"TP: {fmt_price(hook['tp'])}\n"
                    f"RR: {hook['rr']:.2f}\n"
                    f"Signal time: {hook['signal_time']}"
                )
                trade_status = {
                    "closed": False,
                    "entry": hook["entry"], "sl": hook["sl"], "tp": hook["tp"],
                    "last": last_price,
                    "floating_pnl": 0.0, "floating_pct": 0.0,
                    "rr": hook["rr"]
                }

    stats = performance_stats(con, name)
    current_open = get_open_trade(con, name)

    if setup:
        m15_text = (
            f"M15 setup: <b>VALID</b>\n"
            f"A: {fmt_price(setup['a'])} | B: {fmt_price(setup['b'])} | C: {fmt_price(setup['c'])}\n"
            f"Correction: {setup['correction_pct']:.2f}%\n"
            f"TP (86.4% upward retrace of bearish leg): {fmt_price(setup['tp'])}"
        )
    else:
        m15_text = "M15 setup: <b>NOT FOUND</b>"

    if hook:
        if hook["status"] == "BUY":
            m1_text = (
                f"M1: <b>BREAKOUT CONFIRMED</b>\n"
                f"H1: {fmt_price(hook['h1'])} | H2: {fmt_price(hook['h2'])}\n"
                f"S2 / SL: {fmt_price(hook['s2'])}"
            )
        else:
            m1_text = (
                f"M1: <b>WAITING FOR BREAKOUT</b>\n"
                f"H1: {fmt_price(hook['h1'])} | H2: {fmt_price(hook['h2'])}\n"
                f"Breakout above: {fmt_price(hook['breakout_level'])}\n"
                f"S2 / SL: {fmt_price(hook['s2'])}"
            )
    else:
        m1_text = "M1: Waiting for two valid bullish hooks."

    if current_open:
        _, _, _, entry, sl, tp, qty = current_open
        floating_pct = ((last_price - float(entry)) / float(entry)) * 100.0
        floating_pnl = (last_price - float(entry)) * float(qty)
        open_text = (
            f"Open paper trade: <b>BUY</b>\n"
            f"Entry: {fmt_price(entry)} | SL: {fmt_price(sl)} | TP: {fmt_price(tp)}\n"
            f"Last: {fmt_price(last_price)}\n"
            f"Floating PnL: {floating_pnl:+.4f} ({floating_pct:+.2f}%)"
        )
    else:
        open_text = "Open paper trade: none"

    report = (
        f"📊 <b>NDS DOUBLE HOOK MTF | {name}</b>\n"
        f"Market: {market['symbol']}\n"
        f"Last price: {fmt_price(last_price)}\n\n"
        f"{m15_text}\n\n"
        f"{m1_text}\n\n"
        f"{open_text}\n\n"
        f"<b>Performance (closed trades)</b>\n"
        f"Trades: {stats['trades']} | Wins: {stats['wins']} | Losses: {stats['losses']}\n"
        f"Win rate: {stats['win_rate']:.2f}%\n"
        f"Net PnL (quote units, qty={PAPER_QUANTITY}): {stats['net_pnl']:+.4f}\n"
        f"\n<i>Paper trading only. No live orders.</i>"
    )

    chart_trade = None
    if current_open:
        chart_trade = {
            "entry": float(current_open[3]),
            "sl": float(current_open[4]),
            "tp": float(current_open[5])
        }
    elif hook and hook.get("status") == "BUY":
        chart_trade = {"entry": hook["entry"], "sl": hook["sl"], "tp": hook["tp"]}

    chart = make_chart(name, m1, setup, hook, chart_trade)
    return report, chart, signal_text


def main():
    con = db_connect()
    reports = []

    for name, market in MARKETS.items():
        try:
            report, chart, signal_text = analyze_symbol(con, name, market)
            reports.append((report, chart, signal_text))
            log.info("Analysis completed for %s", name)
        except Exception as exc:
            log.exception("Analysis failed for %s", name)
            reports.append((
                f"⚠️ <b>NDS ERROR | {name}</b>\n{str(exc)[:800]}",
                None,
                ""
            ))

    for report, chart, signal_text in reports:
        # Every workflow run sends the status report.
        telegram_send_message(report)
        if chart:
            telegram_send_photo(chart, "NDS M1 chart | Paper trading")
        if signal_text:
            log.info("%s", signal_text)

    con.close()


if __name__ == "__main__":
    main()
