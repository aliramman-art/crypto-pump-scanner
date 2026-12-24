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
PIVOT_LEFT = 3
PIVOT_RIGHT = 3
ATR_PERIOD = 14
MIN_FIRST_LEG_ATR = 3.0
MIN_PIVOT_SPAN_BARS = 6
MIN_PAIR_RATIO = 0.86
MAX_PAIR_RATIO = 1.14
FEE_PER_SIDE = 0.0005
SLIPPAGE_PER_SIDE = 0.0002
DBL = 1e-10
OUT = Path("nds_m15_backtest_output")
OUT.mkdir(exist_ok=True)
CSV_PATH = OUT / "trades_30d.csv"
DIAG_PATH = OUT / "flag_diagnostics.csv"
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



def add_atr(df):
    """Add Wilder-style ATR used to reject small, insignificant swings."""
    prev_close = df["close"].shift(1)
    tr = pd.concat([
        df["high"] - df["low"],
        (df["high"] - prev_close).abs(),
        (df["low"] - prev_close).abs(),
    ], axis=1).max(axis=1)
    df = df.copy()
    df["atr"] = tr.ewm(alpha=1.0 / ATR_PERIOD, adjust=False,
                       min_periods=ATR_PERIOD).mean()
    return df



def diagnose_candidates(pivots, df, out_path):
    """Diagnostic-only enumeration. It never changes detect_flags() or trade rules."""
    import csv
    from collections import Counter
    counts = Counter()
    rows = []
    atr = df["atr"].to_numpy(float)
    max_gap = 12
    refs = (3578.0, 3628.0, 3607.0, 3658.0)

    def reject(stage, pts, extra=None):
        counts[stage] += 1
        prices = [float(p["price"]) for p in pts]
        score = sum(abs(x-y) for x, y in zip(prices, refs))
        rows.append({
            "reject_reason": stage, "pattern": "".join(p["kind"] for p in pts),
            "A_idx": pts[0]["idx"], "A_time": str(df.iloc[pts[0]["idx"]]["time"]),
            "A": prices[0], "B_idx": pts[1]["idx"], "B_time": str(df.iloc[pts[1]["idx"]]["time"]),
            "B": prices[1], "C_idx": pts[2]["idx"], "C_time": str(df.iloc[pts[2]["idx"]]["time"]),
            "C": prices[2], "D_idx": pts[3]["idx"], "D_time": str(df.iloc[pts[3]["idx"]]["time"]),
            "D": prices[3], "reference_distance": score,
            **(extra or {})
        })

    for i, a in enumerate(pivots):
        for j in range(i+1, min(len(pivots), i+max_gap+1)):
            b = pivots[j]
            for k in range(j+1, min(len(pivots), j+max_gap+1)):
                c = pivots[k]
                for l in range(k+1, min(len(pivots), k+max_gap+1)):
                    d = pivots[l]
                    pts = (a,b,c,d)
                    if not (a["kind"] != b["kind"] and c["kind"] == a["kind"] and d["kind"] == b["kind"]):
                        continue
                    counts["ALTERNATING_4POINT_SEQUENCES"] += 1
                    if d["idx"]-a["idx"] < MIN_PIVOT_SPAN_BARS:
                        reject("POINT_SPAN_TOO_SHORT", pts); continue
                    if any(p["idx"] >= len(atr) or pd.isna(atr[p["idx"]]) or atr[p["idx"]] <= DBL for p in pts):
                        reject("ATR_UNAVAILABLE", pts); continue
                    segment = pivots[i:l+1]
                    if a["kind"] == "L":
                        first=b["price"]-a["price"]; correction=b["price"]-c["price"]; second=d["price"]-c["price"]
                        if c["price"] <= a["price"]:
                            reject("CORRECTION_BROKE_A",pts); continue
                        if d["price"] <= b["price"]:
                            reject("SECOND_LEG_DID_NOT_CLEAR_B",pts); continue
                        first_leg=df.iloc[a["idx"]:b["idx"]+1]
                        correction_leg=df.iloc[b["idx"]:c["idx"]+1]
                        second_leg=df.iloc[c["idx"]:d["idx"]+1]
                        if a["price"] > float(first_leg["low"].min())+DBL:
                            reject("A_NOT_LOWEST_LOW",pts); continue
                        if b["price"] < float(first_leg["high"].max())-DBL:
                            reject("B_NOT_HIGHEST_HIGH",pts); continue
                        if c["price"] > float(correction_leg["low"].min())+DBL:
                            reject("C_NOT_LOWEST_LOW",pts); continue
                        if d["price"] < float(second_leg["high"].max())-DBL:
                            reject("D_NOT_HIGHEST_HIGH",pts); continue
                    else:
                        first=a["price"]-b["price"]; correction=c["price"]-b["price"]; second=c["price"]-d["price"]
                        if c["price"] >= a["price"]:
                            reject("CORRECTION_BROKE_A",pts); continue
                        if d["price"] >= b["price"]:
                            reject("SECOND_LEG_DID_NOT_CLEAR_B",pts); continue
                        first_leg=df.iloc[a["idx"]:b["idx"]+1]
                        correction_leg=df.iloc[b["idx"]:c["idx"]+1]
                        second_leg=df.iloc[c["idx"]:d["idx"]+1]
                        if a["price"] < float(first_leg["high"].max())-DBL:
                            reject("A_NOT_HIGHEST_HIGH",pts); continue
                        if b["price"] > float(first_leg["low"].min())+DBL:
                            reject("B_NOT_LOWEST_LOW",pts); continue
                        if c["price"] < float(correction_leg["high"].max())-DBL:
                            reject("C_NOT_HIGHEST_HIGH",pts); continue
                        if d["price"] > float(second_leg["low"].min())+DBL:
                            reject("D_NOT_LOWEST_LOW",pts); continue
                    base=float(pd.Series(atr[a["idx"]:b["idx"]+1]).dropna().mean())
                    if base <= DBL or first <= DBL or first/base < MIN_FIRST_LEG_ATR:
                        reject("LEG1_BELOW_ATR_FILTER",pts,{"leg1":first,"leg1_atr":first/base if base>DBL else 0}); continue
                    if correction < first/3.0:
                        reject("CORRECTION_BELOW_33_PERCENT",pts,{"leg1":first,"correction":correction,"correction_pct":100*correction/first if first>DBL else 0}); continue
                    if second <= DBL:
                        reject("LEG2_NOT_POSITIVE",pts,{"leg1":first,"correction":correction,"leg2":second}); continue
                    ratio=second/first
                    if not MIN_PAIR_RATIO <= ratio <= MAX_PAIR_RATIO:
                        reject("LEG2_RATIO_OUT_OF_RANGE",pts,{"leg1":first,"correction":correction,"leg2":second,"leg2_ratio":ratio}); continue
                    counts["VALID_BY_RULES"] += 1
                    reject("VALID_BY_RULES",pts,{"leg1":first,"correction":correction,"leg2":second,"correction_pct":100*correction/first,"leg2_ratio":ratio,"leg1_atr":first/base})

    rows.sort(key=lambda r:r["reference_distance"])
    fields = sorted({key for row in rows for key in row})
    with open(out_path,"w",newline="",encoding="utf-8") as fh:
        writer=csv.DictWriter(fh,fieldnames=fields); writer.writeheader(); writer.writerows(rows[:500])
    summary = " | ".join(f"{k}={v}" for k,v in sorted(counts.items()))
    nearest = rows[:5]
    return summary, nearest, len(rows)

def prune_nested_flags(flags):
    """Select strong flags as a strictly chronological, non-overlapping sequence.

    A new flag may begin only after the previous selected flag's D candle.
    If several candidates compete for the same price interval, keep the
    strongest one; never keep nested or partially overlapping structures.
    """
    ranked = sorted(
        flags,
        key=lambda f: (
            f["first_atr"],
            f["first"],
            f["points"][-1]["idx"] - f["points"][0]["idx"],
        ),
        reverse=True,
    )
    selected = []
    for candidate in ranked:
        ca = candidate["points"][0]["idx"]
        cd = candidate["points"][-1]["idx"]
        # Strict inequality: sharing even one candle means overlap.
        if any(
            not (cd < kept["points"][0]["idx"] or ca > kept["points"][-1]["idx"])
            for kept in selected
        ):
            continue
        selected.append(candidate)

    selected.sort(key=lambda f: f["points"][0]["idx"])
    # Enforce forward continuation explicitly after ranking.
    sequence = []
    last_d = -1
    for candidate in selected:
        a_idx = candidate["points"][0]["idx"]
        d_idx = candidate["points"][-1]["idx"]
        if a_idx > last_d:
            sequence.append(candidate)
            last_d = d_idx
    return sequence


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
        if times.iloc[i] - times.iloc[i-PIVOT_LEFT] != expected * PIVOT_LEFT:
            continue
        if times.iloc[i+PIVOT_RIGHT] - times.iloc[i] != expected * PIVOT_RIGHT:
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


def detect_flags(pivots, df):
    """Detect flags from pivot-bounded legs, then anchor A/B/C/D to true candle extremes."""
    flags = []
    atr = df["atr"].to_numpy(float)
    max_pivot_gap = 12

    def extreme_point(start, end, column, kind, confirm_idx=None):
        # The interval comes from the confirmed swing pivots; the actual flag
        # point is the most extreme candle wick inside that interval.
        segment = df.iloc[start:end + 1]
        if segment.empty:
            return None
        idx = int(segment[column].idxmin() if column == "low"
                  else segment[column].idxmax())
        point = {
            "idx": idx,
            "kind": kind,
            "price": float(df.iloc[idx][column]),
        }
        if "time" in df.columns:
            point["time"] = df.iloc[idx]["time"]
        if confirm_idx is not None:
            point["confirm_idx"] = int(confirm_idx)
        return point

    for i, a0 in enumerate(pivots):
        for j in range(i + 1, min(len(pivots), i + max_pivot_gap + 1)):
            b0 = pivots[j]
            if b0["kind"] == a0["kind"]:
                continue
            for k in range(j + 1, min(len(pivots), j + max_pivot_gap + 1)):
                c0 = pivots[k]
                if c0["kind"] != a0["kind"]:
                    continue
                for l in range(k + 1, min(len(pivots), k + max_pivot_gap + 1)):
                    d0 = pivots[l]
                    if d0["kind"] != b0["kind"]:
                        continue
                    if d0["idx"] - a0["idx"] < MIN_PIVOT_SPAN_BARS:
                        continue
                    if any(not (0 <= p["idx"] < len(atr)) or not pd.notna(atr[p["idx"]])
                           or atr[p["idx"]] <= DBL for p in (a0, b0, c0, d0)):
                        continue

                    if a0["kind"] == "L":
                        # Bull flag: A=lowest low, B=highest high,
                        # C=lowest correction low, D=highest second-leg high.
                        a = extreme_point(a0["idx"], b0["idx"], "low", "L")
                        b = extreme_point(a0["idx"], b0["idx"], "high", "H")
                        c = extreme_point(b0["idx"], c0["idx"], "low", "L")
                        d = extreme_point(c0["idx"], d0["idx"], "high", "H",
                                          confirm_idx=d0["idx"])
                        flag_type = "POSITIVE"
                        if not all((a, b, c, d)):
                            continue
                        if not (a["idx"] < b["idx"] < c["idx"] < d["idx"]):
                            continue
                        first = b["price"] - a["price"]
                        correction = b["price"] - c["price"]
                        second = d["price"] - c["price"]
                        if c["price"] <= a["price"] or d["price"] <= b["price"]:
                            continue
                        target = d["price"] - 0.86 * second
                    else:
                        # Bear flag: exact inverse of the bullish structure.
                        a = extreme_point(a0["idx"], b0["idx"], "high", "H")
                        b = extreme_point(a0["idx"], b0["idx"], "low", "L")
                        c = extreme_point(b0["idx"], c0["idx"], "high", "H")
                        d = extreme_point(c0["idx"], d0["idx"], "low", "L",
                                          confirm_idx=d0["idx"])
                        flag_type = "NEGATIVE"
                        if not all((a, b, c, d)):
                            continue
                        if not (a["idx"] < b["idx"] < c["idx"] < d["idx"]):
                            continue
                        first = a["price"] - b["price"]
                        correction = c["price"] - b["price"]
                        second = c["price"] - d["price"]
                        if c["price"] >= a["price"] or d["price"] >= b["price"]:
                            continue
                        target = d["price"] + 0.86 * second

                    base_atr = float(pd.Series(
                        atr[a["idx"]:b["idx"] + 1]
                    ).dropna().mean())
                    if base_atr <= DBL or first <= DBL or first / base_atr < MIN_FIRST_LEG_ATR:
                        continue
                    if correction < first / 3.0 or second <= DBL:
                        continue
                    ratio = second / first
                    if not MIN_PAIR_RATIO <= ratio <= MAX_PAIR_RATIO:
                        continue

                    flags.append({
                        "type": flag_type, "points": [a, b, c, d],
                        "first": first, "correction": correction, "second": second,
                        "correction_pct": correction / first * 100,
                        "second_ratio": ratio, "first_atr": first / base_atr,
                        "target_86": target, "pivot_gap": (j-i, k-j, l-k),
                    })

    unique = {}
    for flag in flags:
        key = (flag["type"], tuple(p["idx"] for p in flag["points"]))
        unique[key] = flag
    return prune_nested_flags(list(unique.values()))

def simulate(df, flags):
    # D is only confirmed after its right-hand candle closes. Entry is next candle open.
    candidates = []
    for f in flags:
        d = f["points"][-1]
        entry_i = d.get("confirm_idx", d["idx"]) + PIVOT_RIGHT + 1
        if entry_i >= len(df):
            continue
        side = "SHORT" if f["type"] == "POSITIVE" else "LONG"
        entry = float(df.iloc[entry_i].open)
        # TP is fixed at the 86% retracement of leg 2 from D toward C.
        target = float(f["target_86"])
        reward = entry - target if side == "SHORT" else target - entry
        if reward <= DBL:
            continue
        # SL distance is half the TP distance (reward:risk = 2:1).
        risk = reward * 0.5
        stop = entry + risk if side == "SHORT" else entry - risk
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
    df = add_atr(fetch_candles())
    pivots = find_pivots(df)
    flags = detect_flags(pivots, df)
    diag_summary, nearest, diag_total = diagnose_candidates(pivots, df, DIAG_PATH)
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
    win_r = sum(float(t["R"]) for t in wins)
    loss_r = abs(sum(float(t["R"]) for t in losses))
    pf_r = win_r/loss_r if loss_r > DBL else (float("inf") if win_r > 0 else 0.0)
    net_r = sum(float(t["R"]) for t in closed)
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
        f"Net PnL: {net:.2f} price points | Net R: {net_r:.2f}R\n"
        f"Profit factor (price points): {pf:.2f} | Profit factor (R): {pf_r:.2f} | Max drawdown: {maxdd:.2f}R\n"
        f"Rules: exact candle extremes for A/B/C/D; entry next bar after 3/3 pivot confirmation; leg 1 >= {MIN_FIRST_LEG_ATR:.1f} ATR; correction >= 1/3; leg 2 = 86%-114% of leg 1; overlapping smaller flags removed; take profit at the 86% retracement of leg 2 from D toward C; stop distance is half the entry-to-target distance (RR 1:2).\n"
        f"Costs assumed: fee 0.05% + slippage 0.02% per side. Same-bar stop/target is stop-first.\n"
        "Research-only simulation. Results depend on these assumptions."
    )
    print(report, flush=True)
    print("NEAREST REFERENCE CANDIDATES:", nearest[:5], flush=True)
    if TOKEN and CHAT:
        resp = S.post(f"https://api.telegram.org/bot{TOKEN}/sendMessage",
                      data={"chat_id":CHAT,"text":report},timeout=30)
        resp.raise_for_status()
        if not resp.json().get("ok"): raise RuntimeError(f"Telegram error: {resp.text}")
    log.info("Backtest finished. Trades=%d closed=%d wins=%d winrate=%.2f%%",len(trades),len(closed),len(wins),wr)


if __name__ == "__main__":
    main()
