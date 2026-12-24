#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Standalone 30-day historical backtest for NDS M15 flags. Paper research only."""
import os, csv, logging
from datetime import datetime, timezone
from pathlib import Path
import requests
import pandas as pd

SYMBOL = "PF_XAUUSD"
TIMEFRAME = "15m"
BAR_SECONDS = 900
HISTORY = 2880
PIVOT_LEFT = 1
PIVOT_RIGHT = 1
MIN_PAIR_RATIO = 0.86
MAX_PAIR_RATIO = 1.14
STOP_BUFFER_RATIO = 0.0005
FEE_PER_SIDE = 0.0005
SLIPPAGE_PER_SIDE = 0.0002
DBL = 1e-10
OUT = Path("nds_m15_backtest_output")
OUT.mkdir(exist_ok=True)
CSV_PATH = OUT / "trades_30d.csv"
TOKEN = os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("TELEGRAM_TOKEN", "")
CHAT = os.getenv("TELEGRAM_CHAT_ID") or os.getenv("TELEGRAM_CHAT", "")
logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger("NDS-M15-BACKTEST")
S = requests.Session()
S.headers["User-Agent"] = "NDS-M15-Backtest/1.0"


def fetch_candles():
    now = int(datetime.now(timezone.utc).timestamp())
    start = now - HISTORY * BAR_SECONDS
    url = f"https://futures.kraken.com/api/charts/v1/trade/{SYMBOL}/{TIMEFRAME}"
    rows_all = []
    # Fetch overlapping bounded windows; deduplication removes overlap.
    chunk = 650 * BAR_SECONDS
    cursor = start
    while cursor < now:
        end = min(now, cursor + chunk)
        response = S.get(url, params={"from": cursor, "to": end, "count": 700}, timeout=30)
        response.raise_for_status()
        payload = response.json()
        rows_all.extend(payload.get("candles", payload.get("data", [])))
        cursor = end
    parsed = []
    for x in rows_all:
        try:
            t = int(x["time"])
            t = t // 1000 if t > 10_000_000_000 else t
            parsed.append({"time": pd.to_datetime(t, unit="s", utc=True),
                           "open": float(x["open"]), "high": float(x["high"]),
                           "low": float(x["low"]), "close": float(x["close"])})
        except (KeyError, TypeError, ValueError):
            continue
    df = pd.DataFrame(parsed)
    if df.empty:
        raise RuntimeError("Kraken returned no candle data.")
    df = df.drop_duplicates("time").sort_values("time").reset_index(drop=True)
    df = df[df["time"] + pd.Timedelta(seconds=BAR_SECONDS) <= pd.Timestamp.now(tz="UTC")]
    df = df.reset_index(drop=True)
    if len(df) < 2000:
        raise RuntimeError(f"Only {len(df)} closed candles received; at least 2000 required for a 30-day test.")
    return df.tail(HISTORY).reset_index(drop=True)


def find_pivots(df):
    highs, lows = df.high.to_numpy(float), df.low.to_numpy(float)
    times = pd.to_datetime(df.time, utc=True)
    diffs = times.diff().dropna()
    positive = diffs[diffs > pd.Timedelta(0)]
    if positive.empty:
        return []
    expected = positive.mode().iloc[0]
    raw = []
    for i in range(PIVOT_LEFT, len(df) - PIVOT_RIGHT):
        if times.iloc[i] - times.iloc[i-PIVOT_LEFT] != expected:
            continue
        if times.iloc[i+PIVOT_RIGHT] - times.iloc[i] != expected:
            continue
        ih = highs[i] >= max(highs[i-PIVOT_LEFT:i]) and highs[i] > max(highs[i+1:i+PIVOT_RIGHT+1])
        il = lows[i] <= min(lows[i-PIVOT_LEFT:i]) and lows[i] < min(lows[i+1:i+PIVOT_RIGHT+1])
        if ih and il:
            kind = "L" if df.iloc[i].close >= df.iloc[i].open else "H"
            raw.append({"idx": i, "kind": kind, "price": float(lows[i] if kind == "L" else highs[i])})
        elif ih:
            raw.append({"idx": i, "kind": "H", "price": float(highs[i])})
        elif il:
            raw.append({"idx": i, "kind": "L", "price": float(lows[i])})
    clean = []
    for p in raw:
        if not clean or clean[-1]["kind"] != p["kind"]:
            clean.append(p)
        elif ((p["kind"] == "H" and p["price"] >= clean[-1]["price"]) or
              (p["kind"] == "L" and p["price"] <= clean[-1]["price"])):
            clean[-1] = p
    return clean


def detect_flags(pivots):
    found = []
    for i in range(len(pivots)-3):
        a,b,c,d = pivots[i:i+4]
        pattern = a["kind"] + b["kind"] + c["kind"] + d["kind"]
        if pattern == "LHLH":
            first, correction, second = b["price"]-a["price"], b["price"]-c["price"], d["price"]-c["price"]
            if first <= DBL or correction < first/3 or second <= DBL or c["price"] <= a["price"]:
                continue
            ratio = second/first
            if MIN_PAIR_RATIO <= ratio <= MAX_PAIR_RATIO:
                found.append({"type":"POSITIVE","points":[a,b,c,d],"first":first,
                              "correction":correction,"second":second,
                              "target":d["price"]-0.86*second})
        elif pattern == "HLHL":
            first, correction, second = a["price"]-b["price"], c["price"]-b["price"], c["price"]-d["price"]
            if first <= DBL or correction < first/3 or second <= DBL or c["price"] >= a["price"]:
                continue
            ratio = second/first
            if MIN_PAIR_RATIO <= ratio <= MAX_PAIR_RATIO:
                found.append({"type":"NEGATIVE","points":[a,b,c,d],"first":first,
                              "correction":correction,"second":second,
                              "target":d["price"]+0.86*second})
    return sorted(found, key=lambda f:f["points"][-1]["idx"])


def simulate(df, flags):
    # D is only confirmed after its right-hand candle closes. Entry is next candle open.
    candidates = []
    for f in flags:
        d = f["points"][-1]
        entry_i = d["idx"] + PIVOT_RIGHT + 1
        if entry_i >= len(df):
            continue
        side = "SHORT" if f["type"] == "POSITIVE" else "LONG"
        entry = float(df.iloc[entry_i].open)
        dprice = d["price"]
        pad = max(f["second"] * STOP_BUFFER_RATIO, 0.01)
        stop = dprice + pad if side == "SHORT" else dprice - pad
        risk = abs(entry - stop)
        if risk <= DBL:
            continue
        # Fixed 2:1 reward-to-risk: target distance is twice entry-to-stop distance.
        target = entry - 2.0 * risk if side == "SHORT" else entry + 2.0 * risk
        if side == "SHORT" and not target < entry < stop:
            continue
        if side == "LONG" and not stop < entry < target:
            continue
        candidates.append((entry_i, side, entry, stop, target, f))
    candidates.sort(key=lambda z:z[0])
    results, busy_until = [], -1
    for entry_i, side, entry, stop, target, f in candidates:
        if entry_i <= busy_until:
            continue
        exit_i, exit_px, outcome = None, None, "OPEN"
        for j in range(entry_i, len(df)):
            bar = df.iloc[j]
            if side == "SHORT":
                sh, th = float(bar.high) >= stop, float(bar.low) <= target
                if sh: exit_i, exit_px, outcome = j, max(float(bar.open), stop), "STOP"
                elif th: exit_i, exit_px, outcome = j, min(float(bar.open), target), "TARGET"
            else:
                sh, th = float(bar.low) <= stop, float(bar.high) >= target
                if sh: exit_i, exit_px, outcome = j, min(float(bar.open), stop), "STOP"
                elif th: exit_i, exit_px, outcome = j, max(float(bar.open), target), "TARGET"
            if exit_i is not None:
                break
        if exit_i is None:
            results.append({"side":side,"entry_time":df.iloc[entry_i].time.isoformat(),
                "entry":entry,"stop":stop,"target":target,"exit_time":"",
                "exit":float(df.iloc[-1].close),"outcome":"OPEN","net_points":"","R":""})
            busy_until = len(df)-1
            continue
        gross = entry-exit_px if side == "SHORT" else exit_px-entry
        costs = (entry+exit_px)*(FEE_PER_SIDE+SLIPPAGE_PER_SIDE)
        net = gross-costs
        risk = abs(entry-stop)
        r = net/risk if risk > DBL else 0.0
        # A target touch is a win only after costs; otherwise it is recorded as loss.
        final = "WIN" if net > 0 else "LOSS"
        results.append({"side":side,"entry_time":df.iloc[entry_i].time.isoformat(),
            "entry":entry,"stop":stop,"target":target,"exit_time":df.iloc[exit_i].time.isoformat(),
            "exit":exit_px,"outcome":final,"net_points":net,"R":r})
        busy_until = exit_i
    return results


def main():
    df = fetch_candles()
    pivots = find_pivots(df)
    flags = detect_flags(pivots)
    trades = simulate(df, flags)
    fields = ["side","entry_time","entry","stop","target","exit_time","exit","outcome","net_points","R"]
    with CSV_PATH.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        writer.writerows(trades)
    closed = [t for t in trades if t["outcome"] in ("WIN","LOSS")]
    wins = [t for t in closed if t["outcome"] == "WIN"]
    losses = [t for t in closed if t["outcome"] == "LOSS"]
    net = sum(float(t["net_points"]) for t in closed)
    gp = sum(float(t["net_points"]) for t in wins)
    gl = abs(sum(float(t["net_points"]) for t in losses))
    pf = gp/gl if gl > DBL else (float("inf") if gp > 0 else 0.0)
    eq, peak, maxdd = 0.0, 0.0, 0.0
    for t in closed:
        eq += float(t["R"]); peak = max(peak,eq); maxdd=max(maxdd,peak-eq)
    wr = 100*len(wins)/len(closed) if closed else 0.0
    report = (
        "NDS M15 FLAG BACKTEST | LAST 30 DAYS\n"
        f"Symbol: {SYMBOL} | Closed candles: {len(df)}\n"
        f"Period: {df.iloc[0].time} to {df.iloc[-1].time}\n"
        f"Detected flags: {len(flags)} | Trades: {len(trades)} | Closed: {len(closed)} | Open: {len(trades)-len(closed)}\n"
        f"Wins: {len(wins)} | Losses: {len(losses)} | Win rate: {wr:.2f}%\n"
        f"Net PnL: {net:.2f} price points | Net R: {sum(float(t['R']) for t in closed):.2f}R\n"
        f"Profit factor: {pf:.2f} | Max drawdown: {maxdd:.2f}R\n"
        f"Rules: entry next bar after 1/1 pivot confirmation; stop beyond D by 0.05% of leg 2; take profit at 2x entry-to-stop risk (RR 1:2).\n"
        f"Costs assumed: fee 0.05% + slippage 0.02% per side. Same-bar stop/target is stop-first.\n"
        "Research-only simulation. Results depend on these assumptions."
    )
    print(report, flush=True)
    if TOKEN and CHAT:
        resp = S.post(f"https://api.telegram.org/bot{TOKEN}/sendMessage",
                      data={"chat_id":CHAT,"text":report},timeout=30)
        resp.raise_for_status()
        if not resp.json().get("ok"): raise RuntimeError(f"Telegram error: {resp.text}")
    log.info("Backtest finished. Trades=%d closed=%d wins=%d winrate=%.2f%%",len(trades),len(closed),len(wins),wr)


if __name__ == "__main__":
    main()
