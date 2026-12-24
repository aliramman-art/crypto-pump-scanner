#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""NDS M15 Flag Monitor: independent visual study of valid positive/negative flags."""
import os
import logging
from datetime import datetime, timezone
from pathlib import Path
from io import BytesIO

import requests
import pandas as pd
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle, FancyArrowPatch

VERSION = "2.0.0"
SYMBOLS = ("PF_XAUUSD", "PF_XBTUSD")
TIMEFRAME = "15m"
BAR_SECONDS = 900
HISTORY = 700
CHART_BARS = 220
PIVOT_LEFT = 3
PIVOT_RIGHT = 3
ATR_PERIOD = 14
MIN_FIRST_LEG_ATR = 3.0
MIN_PIVOT_SPAN_BARS = 6
MIN_PAIR_RATIO = 0.86
MAX_PAIR_RATIO = 1.14
DBL = 1e-10

CHART_DIR = Path("nds_m15_flag_charts")
CHART_DIR.mkdir(exist_ok=True)
DIAG_PATH = CHART_DIR / "nds_m15_flag_diagnostics.csv"
TOKEN = os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("TELEGRAM_TOKEN", "")
CHAT = os.getenv("TELEGRAM_CHAT_ID") or os.getenv("TELEGRAM_CHAT", "")

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger("NDS-M15-FLAG")
SESSION = requests.Session()
SESSION.headers["User-Agent"] = "NDS-M15-Flag-Monitor/1.0"


def fetch_candles(symbol):
    now = int(datetime.now(timezone.utc).timestamp())
    start = now - HISTORY * BAR_SECONDS
    url = f"https://futures.kraken.com/api/charts/v1/trade/{symbol}/{TIMEFRAME}"
    response = SESSION.get(
        url, params={"from": start, "to": now, "count": HISTORY}, timeout=30
    )
    response.raise_for_status()
    payload = response.json()
    rows = payload.get("candles", payload.get("data", []))
    data = []
    for candle in rows:
        try:
            raw_time = int(candle["time"])
            ts = raw_time // 1000 if raw_time > 10_000_000_000 else raw_time
            data.append({
                "time": pd.to_datetime(ts, unit="s", utc=True),
                "open": float(candle["open"]),
                "high": float(candle["high"]),
                "low": float(candle["low"]),
                "close": float(candle["close"]),
            })
        except (KeyError, TypeError, ValueError):
            continue
    df = (pd.DataFrame(data).drop_duplicates("time").sort_values("time")
          .reset_index(drop=True))
    if df.empty:
        raise RuntimeError(f"Kraken returned no {TIMEFRAME} candles for {symbol}")
    now_ts = pd.Timestamp.now(tz="UTC")
    df = df[df["time"] + pd.Timedelta(seconds=BAR_SECONDS) <= now_ts].reset_index(drop=True)
    if len(df) < 20:
        raise RuntimeError(f"Not enough closed M15 candles: {len(df)}")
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
    """Confirmed 1/1 wick pivots, reduced to one clean alternating swing sequence."""
    highs = df["high"].to_numpy(float)
    lows = df["low"].to_numpy(float)
    times = pd.to_datetime(df["time"], utc=True)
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
        lh, rh = highs[i-PIVOT_LEFT:i], highs[i+1:i+PIVOT_RIGHT+1]
        ll, rl = lows[i-PIVOT_LEFT:i], lows[i+1:i+PIVOT_RIGHT+1]
        ih = highs[i] >= max(lh) and highs[i] > max(rh)
        il = lows[i] <= min(ll) and lows[i] < min(rl)
        if ih and il:
            kind = "L" if df.loc[i, "close"] >= df.loc[i, "open"] else "H"
            price = lows[i] if kind == "L" else highs[i]
            raw.append({"idx": i, "kind": kind, "price": float(price), "time": df.loc[i, "time"]})
        elif ih:
            raw.append({"idx": i, "kind": "H", "price": float(highs[i]), "time": df.loc[i, "time"]})
        elif il:
            raw.append({"idx": i, "kind": "L", "price": float(lows[i]), "time": df.loc[i, "time"]})
    clean = []
    for point in raw:
        if not clean or clean[-1]["kind"] != point["kind"]:
            clean.append(point)
        elif ((point["kind"] == "H" and point["price"] >= clean[-1]["price"]) or
              (point["kind"] == "L" and point["price"] <= clean[-1]["price"])):
            clean[-1] = point
    return clean

def valid_leg_balance(legs):
    sizes = [abs(float(x)) for x in legs]
    if not sizes or min(sizes) <= DBL:
        return False, None
    smallest, largest = min(sizes), max(sizes)
    ratio_min = smallest / largest
    ratio_max = largest / smallest
    valid = ratio_min >= MIN_PAIR_RATIO and ratio_max <= MAX_PAIR_RATIO
    return valid, (ratio_min, ratio_max)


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

def trade_levels(df, flag):
    """Use the same confirmed-pivot entry and 86% TP / half-distance SL as the backtest."""
    d = flag["points"][-1]
    entry_i = d.get("confirm_idx", d["idx"]) + PIVOT_RIGHT + 1
    if entry_i >= len(df):
        return None
    entry = float(df.iloc[entry_i].open)
    side = "SHORT" if flag["type"] == "POSITIVE" else "LONG"
    target = float(flag["target_86"])
    reward = entry - target if side == "SHORT" else target - entry
    if reward <= DBL:
        return None
    risk = reward * 0.5
    stop = entry + risk if side == "SHORT" else entry - risk
    return {"side": side, "entry": entry, "target": target, "stop": stop, "risk": risk}

def make_chart(df, flags, symbol):
    latest_flags = sorted(flags, key=lambda f: f["points"][-1]["idx"])[-3:]
    if latest_flags:
        first_idx = min(f["points"][0]["idx"] for f in latest_flags)
        last_idx = max(f["points"][-1]["idx"] for f in latest_flags)
        start = max(0, first_idx - 35)
        end = min(len(df), max(last_idx + 35, start + 90))
        if end - start < 90:
            start = max(0, end - 90)
    else:
        end = len(df)
        start = max(0, end - CHART_BARS)
    chart_path = CHART_DIR / f"nds_m15_flags_{symbol.lower()}.png"
    view = df.iloc[start:end].reset_index(drop=True)
    fig, ax = plt.subplots(figsize=(25, 14), dpi=170)
    width = 0.68
    for i, row in view.iterrows():
        up = row["close"] >= row["open"]
        candle_color = "#15966b" if up else "#d94b4b"
        ax.vlines(i, row["low"], row["high"], color=candle_color, linewidth=1.35, zorder=2)
        body_low = min(row["open"], row["close"])
        body_h = max(abs(row["close"] - row["open"]), (row["high"] - row["low"]) * 0.008, 0.01)
        ax.add_patch(Rectangle((i-width/2, body_low), width, body_h,
                               facecolor=candle_color, edgecolor=candle_color,
                               linewidth=0.8, zorder=3))

    visible_count = 0
    for n, flag in enumerate(latest_flags, start=1):
        pts = flag["points"]
        if pts[-1]["idx"] < start or pts[0]["idx"] >= len(df):
            continue
        color = plt.cm.hsv((n * 0.61803398875) % 1.0)
        xs = [p["idx"] - start for p in pts]
        ys = [p["price"] for p in pts]
        for j in range(3):
            arc = FancyArrowPatch(
                (xs[j], ys[j]), (xs[j+1], ys[j+1]),
                arrowstyle="-", connectionstyle="arc3,rad=0.13",
                linewidth=4.0, color=color, zorder=8
            )
            ax.add_patch(arc)
        ax.scatter(xs, ys, s=125, color=color, edgecolors="white",
                   linewidths=1.8, zorder=10, label=f"FLAG {n} {flag['type']}")
        for label, x, y, p in zip(("A", "B", "C", "D"), xs, ys, pts):
            ax.annotate(f"{label}  {y:.2f}", (x, y),
                        xytext=(0, 15 if p["kind"] == "L" else -22),
                        textcoords="offset points", ha="center",
                        va="bottom" if p["kind"] == "L" else "top",
                        fontsize=10, fontweight="bold", color=color,
                        bbox={"boxstyle": "round,pad=.22", "fc": "white",
                              "ec": color, "lw": 1.2, "alpha": .96}, zorder=10)
        target = float(flag["target_86"])
        x_right = min(len(view)-1, xs[-1] + 24)
        ax.hlines(target, xs[-1], x_right,
                  color=color, linestyle="--", linewidth=2.2, zorder=6)
        levels = trade_levels(df, flag)
        direction = "SHORT" if flag["type"] == "POSITIVE" else "LONG"
        ax.annotate(f"{n} | {direction} TP 86%\\n{target:.2f}", (xs[-1], target),
                    xytext=(10, 0), textcoords="offset points", ha="left", va="center",
                    fontsize=9, color=color,
                    bbox={"boxstyle": "round,pad=.25", "fc": "white",
                          "ec": color, "lw": 1.0, "alpha": .96}, zorder=11)
        if levels:
            stop = levels["stop"]
            ax.hlines(stop, xs[-1], x_right, color=color, linestyle=":", linewidth=2.0, zorder=6)
            ax.annotate(f"SL half TP distance\\n{stop:.2f}", (xs[-1], stop),
                        xytext=(10, 0), textcoords="offset points", ha="left", va="center",
                        fontsize=8, color=color,
                        bbox={"boxstyle": "round,pad=.22", "fc": "white",
                              "ec": color, "lw": 1.0, "alpha": .94}, zorder=11)
        visible_count += 1

    ax.set_title(
        f"NDS M15 MAJOR FLAGS (LAST 3) | {symbol} | LEG1 >= {MIN_FIRST_LEG_ATR:.1f} ATR | LEG2/LEG1 0.86–1.14", fontsize=18, fontweight="bold"
    )
    ax.set_ylabel("Price")
    ax.set_xlabel("UTC time")
    ticks = list(range(0, len(view), max(1, len(view)//12)))
    ax.set_xticks(ticks)
    ax.set_xticklabels([view.loc[i, "time"].strftime("%m-%d %H:%M") for i in ticks],
                       rotation=35, ha="right")
    ax.grid(True, alpha=.18)
    ax.margins(x=.025)
    ax.text(0.01, 0.985,
            "Only the last three valid flags are displayed",
            transform=ax.transAxes, ha="left", va="top", fontsize=11,
            bbox={"boxstyle": "round,pad=.35", "fc": "white", "ec": "#555555", "alpha": .95})
    if visible_count:
        ax.legend(loc="upper right", fontsize=9, ncol=2)
    fig.tight_layout()
    fig.savefig(chart_path, dpi=220, bbox_inches="tight", facecolor="white",
                pil_kwargs={"compress_level": 1})
    plt.close(fig)
    return chart_path


def send_telegram(text):
    if not TOKEN or not CHAT:
        log.warning("Telegram secrets missing; report printed only.")
        print(text)
        return
    response = SESSION.post(
        f"https://api.telegram.org/bot{TOKEN}/sendMessage",
        data={"chat_id": CHAT, "text": text, "parse_mode": "HTML"},
        timeout=30,
    )
    response.raise_for_status()
    result = response.json()
    if not result.get("ok"):
        raise RuntimeError(f"Telegram sendMessage rejected: {result}")


def send_photo(path, caption):
    if not TOKEN or not CHAT:
        log.warning("Telegram secrets missing; chart not sent.")
        return
    from PIL import Image
    image = Image.open(path).convert("RGB")
    image.thumbnail((6000, 3500), Image.Resampling.LANCZOS)
    buffer = BytesIO()
    image.save(buffer, format="JPEG", quality=91, optimize=True)
    buffer.seek(0)
    response = SESSION.post(
        f"https://api.telegram.org/bot{TOKEN}/sendPhoto",
        data={"chat_id": CHAT, "caption": caption[:1000]},
        files={"photo": ("nds_m15_flags.jpg", buffer, "image/jpeg")},
        timeout=60,
    )
    response.raise_for_status()
    result = response.json()
    if not result.get("ok"):
        raise RuntimeError(f"Telegram sendPhoto rejected: {result}")


def main():
    log.info("NDS M15 FLAG MONITOR v%s starting | %s", VERSION, ", ".join(SYMBOLS))
    for symbol in SYMBOLS:
        try:
            log.info("Scanning %s", symbol)
            df = add_atr(fetch_candles(symbol))
            pivots = find_pivots(df)
            flags = detect_flags(pivots, df)
            positive = [f for f in flags if f["type"] == "POSITIVE"]
            negative = [f for f in flags if f["type"] == "NEGATIVE"]
            latest_flags = sorted(flags, key=lambda f: f["points"][-1]["idx"])[-3:]
            diag_summary, nearest, diag_total = ("gold-reference diagnostics only", [], 0)
            if symbol == "PF_XAUUSD":
                diag_summary, nearest, diag_total = diagnose_candidates(pivots, df, DIAG_PATH)
            chart = make_chart(df, flags, symbol)
            lines = [
                f"📊 <b>NDS M15 FLAG MONITOR v{VERSION}</b>",
                f"🪙 Symbol: <b>{symbol}</b>",
                "🕒 Timeframe: <b>M15</b>",
                f"🟢 Positive valid flags: <b>{len(positive)}</b>",
                f"🔴 Negative valid flags: <b>{len(negative)}</b>",
                f"🧭 Last valid flags displayed: <b>{len(latest_flags)}</b>",
                "📏 Major structure: leg 1 >= 3 ATR; correction >= 1/3; leg 2 = 86%-114% of leg 1",
                "🎯 Positive flag: SHORT target = 86% retracement of leg 2",
                "🎯 Negative flag: LONG target = 86% retracement of leg 2",
                "🖼️ Chart: last three valid flags, A-B-C-D curved lines.",
                "🧪 Visual study only | No orders or trade execution",
            ]
            if symbol == "PF_XAUUSD":
                lines.extend([
                    f"🔎 Diagnostic candidates: <b>{diag_total}</b>",
                    f"🧾 Rejection stages: {diag_summary}",
                ])
            for idx, flag in enumerate(latest_flags, start=1):
                pts = flag["points"]
                lines.append(
                    f"\\n<b>FLAG {idx} {flag['type']}</b> | "
                    f"A {pts[0]['price']:.2f} → B {pts[1]['price']:.2f} → "
                    f"C {pts[2]['price']:.2f} → D {pts[3]['price']:.2f} | "
                    f"correction {flag['correction_pct']:.1f}% of leg1 | "
                    f"leg2/leg1 {flag['second_ratio']:.3f} | leg1 size {flag['first_atr']:.2f} ATR"
                )
                levels = trade_levels(df, flag)
                if levels:
                    lines.append(
                        f"{levels['side']} | Entry: <b>{levels['entry']:.2f}</b> | "
                        f"TP (86% retracement of leg 2): <b>{levels['target']:.2f}</b> | "
                        f"SL (half TP distance): <b>{levels['stop']:.2f}</b>"
                    )
                else:
                    lines.append(
                        f"{'SHORT' if flag['type']=='POSITIVE' else 'LONG'} | "
                        f"TP (86% retracement of leg 2): <b>{flag['target_86']:.2f}</b> | "
                        "SL unavailable: entry candle missing or TP already passed."
                    )
            report = "\\n".join(lines)
            print(report.replace("<b>", "").replace("</b>", ""), flush=True)
            if symbol == "PF_XAUUSD":
                print("DIAGNOSTIC SUMMARY:", diag_summary, flush=True)
                print("NEAREST REFERENCE CANDIDATES:", nearest[:5], flush=True)
            send_telegram(report)
            send_photo(
                chart,
                f"NDS M15 LAST TWO FLAGS | {symbol} | positive {len(positive)} / negative {len(negative)}"
            )
            log.info("%s completed: candles=%d pivots=%d flags=%d",
                     symbol, len(df), len(pivots), len(flags))
        except Exception:
            log.exception("Failed to scan %s", symbol)
            send_telegram(f"⚠️ <b>NDS M15 FLAG MONITOR</b> | {symbol} scan failed. Check GitHub Actions logs.")

if __name__ == "__main__":
    main()
