#!/usr/bin/env python3
"""Ichimoku bearish-cross / Chikou confirmation pullback backtest for GOLD M1.

Paper backtest only. No order execution.
"""
from __future__ import annotations

import json
import logging
import math
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pandas as pd
import requests

SYMBOL = "PF_XAUUSD"
BASE_URL = "https://futures.kraken.com/api/charts/v1/trade"
RESOLUTION = "1m"
DAYS = 30
OUT = Path("gold_ichimoku_chikou_backtest")
FEE_PER_SIDE = float(os.getenv("FEE_PER_SIDE", "0.0005"))
SLIPPAGE = float(os.getenv("SLIPPAGE", "0.0001"))
PIVOT_LEFT = 2
PIVOT_RIGHT = 2
TIMEOUT = 30

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "gold-ichimoku-chikou-backtest/1.0"})


def fetch_history(days: int = DAYS) -> pd.DataFrame:
    """Fetch M1 candles in bounded chunks to cover the full 30-day window."""
    end = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    start = end - timedelta(days=days)
    # 3-day chunks stay below the exchange's per-request candle cap.
    cursor = start
    frames = []
    while cursor < end:
        chunk_end = min(cursor + timedelta(days=3), end)
        params = {
            "from": int(cursor.timestamp()),
            "to": int(chunk_end.timestamp()),
            "count": 4500,
        }
        last_error = None
        for attempt in range(1, 4):
            try:
                response = SESSION.get(
                    f"{BASE_URL}/{SYMBOL}/{RESOLUTION}", params=params, timeout=TIMEOUT
                )
                response.raise_for_status()
                rows = response.json().get("candles", [])
                if not rows:
                    raise RuntimeError(f"No candles returned for {cursor.isoformat()}")
                part = pd.DataFrame(rows)
                required = ["time", "open", "high", "low", "close"]
                missing = [c for c in required if c not in part.columns]
                if missing:
                    raise RuntimeError(f"Kraken response missing fields: {missing}")
                raw_time = pd.to_numeric(part["time"], errors="coerce")
                # Kraken chart timestamps are normally milliseconds; accept seconds too.
                unit = "ms" if raw_time.dropna().median() > 10**11 else "s"
                part["time"] = pd.to_datetime(raw_time, unit=unit, utc=True, errors="coerce")
                for col in ["open", "high", "low", "close"]:
                    part[col] = pd.to_numeric(part[col], errors="coerce")
                part = part.dropna(subset=required)
                part = part[(part["time"] >= pd.Timestamp(cursor)) &
                            (part["time"] < pd.Timestamp(chunk_end))]
                frames.append(part[required])
                break
            except Exception as exc:
                last_error = exc
                logging.warning("Fetch %s attempt %d failed: %s", cursor, attempt, exc)
                if attempt < 3:
                    time.sleep(attempt * 2)
        else:
            raise RuntimeError(f"Could not fetch interval {cursor}: {last_error}")
        cursor = chunk_end

    if not frames:
        raise RuntimeError("Kraken returned no M1 candles.")
    df = pd.concat(frames, ignore_index=True)
    df = df.drop_duplicates("time").sort_values("time").reset_index(drop=True)
    # Exclude the currently forming minute.
    cutoff = pd.Timestamp(end)
    df = df[df["time"] < cutoff].reset_index(drop=True)
    if len(df) < 1000:
        raise RuntimeError(f"Insufficient history: only {len(df)} candles received.")
    logging.info("Fetched %d M1 candles from %s to %s", len(df), df.time.iloc[0], df.time.iloc[-1])
    return df


def add_ichimoku(df: pd.DataFrame) -> pd.DataFrame:
    high, low = df["high"], df["low"]
    tenkan = (high.rolling(9).max() + low.rolling(9).min()) / 2
    kijun = (high.rolling(26).max() + low.rolling(26).min()) / 2
    out = df.copy()
    out["tenkan"] = tenkan
    out["kijun"] = kijun
    # Chikou is current close plotted 26 candles back. To test it crossing
    # below the cross price, compare its current value with the close at cross.
    return out


def touched_line(row: pd.Series) -> bool:
    for name in ("tenkan", "kijun"):
        value = row[name]
        if pd.notna(value) and row["low"] <= value <= row["high"]:
            return True
    return False


def confirmed_pivot_high(df: pd.DataFrame, idx: int) -> bool:
    if idx < PIVOT_LEFT or idx + PIVOT_RIGHT >= len(df):
        return False
    value = df.at[idx, "high"]
    left = df.loc[idx-PIVOT_LEFT:idx-1, "high"]
    right = df.loc[idx+1:idx+PIVOT_RIGHT, "high"]
    return value > left.max() and value >= right.max()


def build_signals(df: pd.DataFrame) -> list[dict]:
    """State machine: bearish cross -> Chikou below cross price -> A -> retest ->
    break A and form B -> second Tenkan/Kijun retest -> short."""
    trades = []
    state = "WAIT_CROSS"
    cross_idx = None
    cross_price = None
    a_price = None
    first_retest_idx = None
    break_idx = None
    b_price = None
    b_idx = None
    swing_highs = []
    last_signal_end = -1

    for i in range(1, len(df)):
        row, prev = df.iloc[i], df.iloc[i-1]
        if any(pd.isna(row[x]) for x in ("tenkan", "kijun")):
            continue

        if state == "WAIT_CROSS":
            bearish_cross = prev["tenkan"] >= prev["kijun"] and row["tenkan"] < row["kijun"]
            if bearish_cross:
                state = "WAIT_CHIKOU"
                cross_idx = i
                cross_price = float(row["close"])
                swing_highs = []
            continue

        # Record confirmed swing highs after the cross for the eventual stop.
        pivot_idx = i - PIVOT_RIGHT
        if state != "WAIT_CROSS" and pivot_idx >= cross_idx + 1 and confirmed_pivot_high(df, pivot_idx):
            swing_highs.append((pivot_idx, float(df.at[pivot_idx, "high"])))

        if state == "WAIT_CHIKOU":
            # Option 2: Chikou value (current close) falls below price at the
            # Tenkan/Kijun cross candle, not merely below current market price.
            if float(row["close"]) < cross_price:
                a_price = float(row["close"])
                state = "WAIT_FIRST_RETEST"
            continue

        if state == "WAIT_FIRST_RETEST":
            if touched_line(row):
                first_retest_idx = i
                state = "WAIT_A_BREAK"
            continue

        if state == "WAIT_A_BREAK":
            if float(row["low"]) < a_price:
                break_idx = i
                b_idx = i
                b_price = float(row["low"])
                state = "TRACK_B"
            continue

        if state == "TRACK_B":
            if float(row["low"]) < b_price:
                b_price = float(row["low"])
                b_idx = i
            # A second touch marks the end of the downward leg and triggers entry.
            if i > break_idx and touched_line(row):
                entry = float(row["close"]) * (1.0 - SLIPPAGE)
                stop_candidates = [p for ix, p in swing_highs if ix < i]
                stop = stop_candidates[-1] if stop_candidates else float(
                    df.loc[cross_idx:i, "high"].max()
                )
                # A valid short requires the stop above entry and B below entry.
                if stop > entry and b_price < entry:
                    target = b_price
                    risk = stop - entry
                    reward = entry - target
                    trades.append({
                        "cross_time": df.at[cross_idx, "time"].isoformat(),
                        "a_time": df.at[cross_idx + (0 if cross_idx is None else 0), "time"].isoformat()
                            if cross_idx < len(df) else "",
                        "entry_time": row["time"].isoformat(),
                        "entry_index": i,
                        "cross_price": cross_price,
                        "A": a_price,
                        "B": target,
                        "entry": entry,
                        "stop": stop,
                        "risk": risk,
                        "reward": reward,
                        "rr": reward / risk if risk else 0.0,
                        "exit_index": None,
                        "exit_time": None,
                        "exit": None,
                        "result": None,
                        "pnl_points": None,
                        "pnl_r": None,
                    })
                    state = "IN_TRADE"
                else:
                    state = "WAIT_CROSS"
                    cross_idx = None
                    continue

        if state == "IN_TRADE":
            trade = trades[-1]
            # Start checking exits from the candle after entry. This avoids
            # assuming an intrabar order between entry and stop/target.
            if i <= trade["entry_index"]:
                continue
            hit_stop = float(row["high"]) >= trade["stop"]
            hit_target = float(row["low"]) <= trade["B"]
            if hit_stop or hit_target:
                # Conservative if both levels are touched in one candle.
                exit_price = trade["stop"] if hit_stop else trade["B"]
                exit_price *= (1.0 + SLIPPAGE)
                gross = trade["entry"] - exit_price
                fees = (trade["entry"] + exit_price) * FEE_PER_SIDE
                net = gross - fees
                trade.update({
                    "exit_index": i,
                    "exit_time": row["time"].isoformat(),
                    "exit": exit_price,
                    "result": "WIN" if net > 0 else "LOSS",
                    "pnl_points": net,
                    "pnl_r": net / trade["risk"] if trade["risk"] else 0.0,
                })
                state = "WAIT_CROSS"
                cross_idx = None
                cross_price = a_price = None
                first_retest_idx = break_idx = b_idx = None
                b_price = None
                swing_highs = []

    # Close any open trade at final candle close for mark-to-market reporting.
    if trades and trades[-1]["exit_index"] is None:
        trade = trades[-1]
        last = df.iloc[-1]
        exit_price = float(last["close"]) * (1.0 + SLIPPAGE)
        gross = trade["entry"] - exit_price
        fees = (trade["entry"] + exit_price) * FEE_PER_SIDE
        net = gross - fees
        trade.update({
            "exit_index": len(df)-1,
            "exit_time": last["time"].isoformat(),
            "exit": exit_price,
            "result": "OPEN_AT_END",
            "pnl_points": net,
            "pnl_r": net / trade["risk"] if trade["risk"] else 0.0,
        })
    return trades


def summarize(df: pd.DataFrame, trades: list[dict]) -> dict:
    closed = [t for t in trades if t["result"] in ("WIN", "LOSS")]
    wins = [t for t in closed if t["pnl_points"] > 0]
    losses = [t for t in closed if t["pnl_points"] <= 0]
    net = sum(t["pnl_points"] for t in trades)
    gross_profit = sum(t["pnl_points"] for t in wins)
    gross_loss = abs(sum(t["pnl_points"] for t in losses))
    return {
        "symbol": SYMBOL,
        "timeframe": "M1",
        "period_days": DAYS,
        "data_start_utc": df.time.iloc[0].isoformat(),
        "data_end_utc": df.time.iloc[-1].isoformat(),
        "candles": int(len(df)),
        "total_trades": len(trades),
        "closed_trades": len(closed),
        "wins": len(wins),
        "losses": len(losses),
        "open_at_end": len(trades) - len(closed),
        "win_rate_pct": round(100 * len(wins) / len(closed), 2) if closed else 0.0,
        "net_pnl_points": round(net, 5),
        "profit_factor": round(gross_profit / gross_loss, 4) if gross_loss else None,
        "avg_r": round(sum(t["pnl_r"] for t in trades) / len(trades), 4) if trades else 0.0,
        "fee_per_side": FEE_PER_SIDE,
        "slippage_fraction": SLIPPAGE,
        "chikou_rule": "current close falls below close of bearish Tenkan/Kijun cross candle",
        "stop_rule": "most recent confirmed 2-left/2-right swing high after cross; fallback highest high since cross",
        "same_candle_exit_rule": "stop loss takes priority over target",
    }


def save_outputs(df: pd.DataFrame, trades: list[dict], summary: dict) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(trades).to_csv(OUT / "trades.csv", index=False)
    (OUT / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    # Overview chart: close + Ichimoku lines and trade markers.
    fig, ax = plt.subplots(figsize=(18, 8), dpi=160)
    ax.plot(df["time"], df["close"], linewidth=0.55, label="Close")
    ax.plot(df["time"], df["tenkan"], linewidth=0.55, label="Tenkan 9")
    ax.plot(df["time"], df["kijun"], linewidth=0.55, label="Kijun 26")
    for t in trades:
        if t["entry_index"] < len(df):
            ax.scatter(df.at[t["entry_index"], "time"], t["entry"], marker="v", s=28)
            if t["exit_index"] is not None:
                ax.scatter(df.at[t["exit_index"], "time"], t["exit"], marker="x", s=28)
    ax.set_title("GOLD M1 | Ichimoku bearish cross + Chikou confirmation | 30D")
    ax.set_ylabel("Price (USD)")
    ax.grid(True, alpha=0.2)
    ax.legend(loc="best")
    fig.autofmt_xdate()
    fig.tight_layout()
    fig.savefig(OUT / "equity_and_signals.png", bbox_inches="tight")
    plt.close(fig)


def main() -> None:
    df = add_ichimoku(fetch_history())
    trades = build_signals(df)
    summary = summarize(df, trades)
    save_outputs(df, trades, summary)
    print(json.dumps(summary, indent=2))
    logging.info("Backtest outputs saved in %s", OUT)


if __name__ == "__main__":
    main()
