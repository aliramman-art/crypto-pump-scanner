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
SYMBOL = "PF_XAUUSD"
TIMEFRAME = "15m"
BAR_SECONDS = 900
HISTORY = 3000
CHART_BARS = 220
PIVOT_LEFT = 1
PIVOT_RIGHT = 1
MIN_PAIR_RATIO = 0.86
MAX_PAIR_RATIO = 1.14
DBL = 1e-10

CHART_DIR = Path("nds_m15_flag_charts")
CHART_DIR.mkdir(exist_ok=True)
CHART_PATH = CHART_DIR / "nds_m15_flags.png"
TOKEN = os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("TELEGRAM_TOKEN", "")
CHAT = os.getenv("TELEGRAM_CHAT_ID") or os.getenv("TELEGRAM_CHAT", "")

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger("NDS-M15-FLAG")
SESSION = requests.Session()
SESSION.headers["User-Agent"] = "NDS-M15-Flag-Monitor/1.0"


def fetch_candles():
    """Fetch up to 30 days of closed M15 candles in bounded API windows."""
    now = int(datetime.now(timezone.utc).timestamp())
    start = now - HISTORY * BAR_SECONDS
    url = f"https://futures.kraken.com/api/charts/v1/trade/{SYMBOL}/{TIMEFRAME}"
    data = []
    # Keep each request bounded; some chart endpoints cap the returned candle count.
    chunk_seconds = 700 * BAR_SECONDS
    cursor = start
    while cursor < now:
        chunk_end = min(now, cursor + chunk_seconds)
        response = SESSION.get(
            url, params={"from": cursor, "to": chunk_end, "count": 700}, timeout=30
        )
        response.raise_for_status()
        payload = response.json()
        rows = payload.get("candles", payload.get("data", []))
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
        cursor = chunk_end
    df = (pd.DataFrame(data).drop_duplicates("time").sort_values("time")
          .reset_index(drop=True))
    if df.empty:
        raise RuntimeError(f"Kraken returned no {TIMEFRAME} candles for {SYMBOL}")
    now_ts = pd.Timestamp.now(tz="UTC")
    df = df[df["time"] + pd.Timedelta(seconds=BAR_SECONDS) <= now_ts].reset_index(drop=True)
    if len(df) < 2000:
        raise RuntimeError(
            f"Insufficient one-month history: received {len(df)} closed candles; "
            "need at least 2000 to evaluate a 30-day sample."
        )
    log.info("Loaded %d closed M15 candles from %s to %s",
             len(df), df.iloc[0]["time"], df.iloc[-1]["time"])
    return df.tail(HISTORY).reset_index(drop=True)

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
        if times.iloc[i] - times.iloc[i-PIVOT_LEFT] != expected:
            continue
        if times.iloc[i+PIVOT_RIGHT] - times.iloc[i] != expected:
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


def detect_flags(pivots):
    """Correction >= one-third of leg 1; leg 2 is 86%-114% of leg 1.
    The 86% level is the opposite-direction target measured on leg 2."""
    flags = []
    for i in range(len(pivots) - 3):
        a, b, c, d = pivots[i:i+4]
        pattern = a["kind"] + b["kind"] + c["kind"] + d["kind"]
        if len({x["idx"] for x in (a, b, c, d)}) != 4:
            continue
        if pattern == "LHLH":
            first = b["price"] - a["price"]
            correction = b["price"] - c["price"]
            second = d["price"] - c["price"]
            if first <= DBL or correction < first / 3.0 or second <= DBL or c["price"] <= a["price"]:
                continue
            ratio = second / first
            if MIN_PAIR_RATIO <= ratio <= MAX_PAIR_RATIO:
                flags.append({"type":"POSITIVE", "points":[a,b,c,d], "first":first,
                    "correction":correction, "second":second, "correction_pct":correction/first*100,
                    "second_ratio":ratio, "target_86":d["price"] - 0.86*second})
        elif pattern == "HLHL":
            first = a["price"] - b["price"]
            correction = c["price"] - b["price"]
            second = c["price"] - d["price"]
            if first <= DBL or correction < first / 3.0 or second <= DBL or c["price"] >= a["price"]:
                continue
            ratio = second / first
            if MIN_PAIR_RATIO <= ratio <= MAX_PAIR_RATIO:
                flags.append({"type":"NEGATIVE", "points":[a,b,c,d], "first":first,
                    "correction":correction, "second":second, "correction_pct":correction/first*100,
                    "second_ratio":ratio, "target_86":d["price"] + 0.86*second})
    unique = {}
    for flag in flags:
        key = (flag["type"], tuple(x["idx"] for x in flag["points"]))
        unique[key] = flag
    return sorted(unique.values(), key=lambda f: f["points"][-1]["idx"])


def backtest_flags(df, flags):
    """Causal bar-by-bar simulation. D is known after its right confirmation candle;
    entry is next candle open. Stop is 0.05% of leg 2 beyond D.
    Both touched in one candle => conservative stop-first. Costs are assumptions:
    0.05% fee + 0.02% slippage per side.
    """
    FEE_PER_SIDE = 0.0005
    SLIPPAGE_PER_SIDE = 0.0002
    STOP_BUFFER = 0.0005
    candidates = []
    for flag in flags:
        d_idx = int(flag["points"][-1]["idx"])
        entry_idx = d_idx + PIVOT_RIGHT + 1
        if entry_idx >= len(df):
            continue
        direction = "SHORT" if flag["type"] == "POSITIVE" else "LONG"
        d_price = float(flag["points"][-1]["price"])
        buffer = max(float(flag["second"]) * STOP_BUFFER, 0.05)
        stop = d_price + buffer if direction == "SHORT" else d_price - buffer
        target = float(flag["target_86"])
        entry = float(df.iloc[entry_idx]["open"])
        if direction == "SHORT" and not (target < entry < stop):
            continue
        if direction == "LONG" and not (stop < entry < target):
            continue
        candidates.append({
            "entry_idx": entry_idx, "direction": direction, "entry": entry,
            "stop": stop, "target": target, "flag": flag,
        })
    candidates.sort(key=lambda x: (x["entry_idx"], x["flag"]["points"][-1]["idx"]))
    trades = []
    next_free_idx = 0
    for candidate in candidates:
        if candidate["entry_idx"] < next_free_idx:
            continue
        direction = candidate["direction"]
        entry_idx = candidate["entry_idx"]
        entry = candidate["entry"]
        stop = candidate["stop"]
        target = candidate["target"]
        exit_idx = None
        exit_price = None
        result = "OPEN"
        for j in range(entry_idx, len(df)):
            bar = df.iloc[j]
            o, h, l = float(bar["open"]), float(bar["high"]), float(bar["low"])
            if direction == "SHORT":
                stop_hit, target_hit = h >= stop, l <= target
                if stop_hit and target_hit:
                    exit_idx, exit_price, result = j, max(o, stop), "LOSS"
                    break
                if stop_hit:
                    exit_idx, exit_price, result = j, max(o, stop), "LOSS"
                    break
                if target_hit:
                    exit_idx, exit_price, result = j, min(o, target), "WIN"
                    break
            else:
                stop_hit, target_hit = l <= stop, h >= target
                if stop_hit and target_hit:
                    exit_idx, exit_price, result = j, min(o, stop), "LOSS"
                    break
                if stop_hit:
                    exit_idx, exit_price, result = j, min(o, stop), "LOSS"
                    break
                if target_hit:
                    exit_idx, exit_price, result = j, max(o, target), "WIN"
                    break
        if exit_idx is None:
            trades.append({
                "direction": direction, "entry_time": df.iloc[entry_idx]["time"],
                "entry": entry, "stop": stop, "target": target,
                "exit_time": None, "exit": float(df.iloc[-1]["close"]),
                "status": "OPEN", "net_pnl": None, "r_multiple": None,
            })
            next_free_idx = len(df)
            continue
        # Apply adverse slippage and round-trip percentage fees to the raw price PnL.
        gross = (entry - exit_price) if direction == "SHORT" else (exit_price - entry)
        costs = (entry + exit_price) * (FEE_PER_SIDE + SLIPPAGE_PER_SIDE)
        net = gross - costs
        risk = abs(entry - stop)
        r_mult = net / risk if risk > DBL else 0.0
        trades.append({
            "direction": direction, "entry_time": df.iloc[entry_idx]["time"],
            "entry": entry, "stop": stop, "target": target,
            "exit_time": df.iloc[exit_idx]["time"], "exit": exit_price,
            "status": "WIN" if net > 0 else "LOSS", "net_pnl": net,
            "r_multiple": r_mult,
        })
        next_free_idx = exit_idx + 1
    closed = [t for t in trades if t["status"] != "OPEN"]
    wins = [t for t in closed if t["net_pnl"] > 0]
    losses = [t for t in closed if t["net_pnl"] <= 0]
    gross_profit = sum(t["net_pnl"] for t in wins)
    gross_loss = abs(sum(t["net_pnl"] for t in losses))
    equity = 0.0
    peak = 0.0
    max_dd = 0.0
    for t in closed:
        equity += t["r_multiple"]
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)
    return {
        "trades": trades, "closed": closed, "open": [t for t in trades if t["status"] == "OPEN"],
        "count": len(closed), "wins": len(wins),
        "win_rate": (len(wins) / len(closed) * 100.0) if closed else 0.0,
        "net_points": sum(t["net_pnl"] for t in closed),
        "profit_factor": (gross_profit / gross_loss) if gross_loss > DBL else (float("inf") if gross_profit > 0 else 0.0),
        "max_drawdown_r": max_dd,
        "net_r": sum(t["r_multiple"] for t in closed),
    }


def make_chart(df, flags):
    latest_flag = max(flags, key=lambda f: f["points"][-1]["idx"]) if flags else None
    if latest_flag:
        first_idx = latest_flag["points"][0]["idx"]
        last_idx = latest_flag["points"][-1]["idx"]
        start = max(0, first_idx - 35)
        end = min(len(df), max(last_idx + 45, start + 90))
        if end - start < 90:
            start = max(0, end - 90)
    else:
        end = len(df)
        start = max(0, end - CHART_BARS)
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
    latest_flags = [max(flags, key=lambda f: f['points'][-1]['idx'])] if flags else []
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
                   linewidths=1.8, zorder=10, label=f"LAST FLAG {flag['type']}")
        for label, x, y, p in zip(("A", "B", "C", "D"), xs, ys, pts):
            ax.annotate(f"{label}  {y:.2f}", (x, y),
                        xytext=(0, 15 if p["kind"] == "L" else -22),
                        textcoords="offset points", ha="center",
                        va="bottom" if p["kind"] == "L" else "top",
                        fontsize=10, fontweight="bold", color=color,
                        bbox={"boxstyle": "round,pad=.22", "fc": "white",
                              "ec": color, "lw": 1.2, "alpha": .96}, zorder=10)
        target = flag["target_86"]
        ax.hlines(target, xs[-1], min(len(view)-1, xs[-1] + 24),
                  color=color, linestyle="--", linewidth=2.2, zorder=6)
        direction = "SHORT target 86% of leg 2" if flag["type"] == "POSITIVE" else "LONG target 86% of leg 2"
        ax.annotate(f"{n} | {direction}\n{target:.2f}", (xs[-1], target),
                    xytext=(10, 0), textcoords="offset points", ha="left", va="center",
                    fontsize=9, color=color,
                    bbox={"boxstyle": "round,pad=.25", "fc": "white",
                          "ec": color, "lw": 1.0, "alpha": .96}, zorder=11)
        visible_count += 1

    ax.set_title(
        f"NDS M15 LAST VALID FLAG | {SYMBOL} | CORRECTION >= 1/3 | LEG2/LEG1 0.86–1.14", fontsize=18, fontweight="bold"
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
            "Only the latest valid flag is displayed",
            transform=ax.transAxes, ha="left", va="top", fontsize=11,
            bbox={"boxstyle": "round,pad=.35", "fc": "white", "ec": "#555555", "alpha": .95})
    if visible_count:
        ax.legend(loc="upper right", fontsize=9, ncol=2)
    fig.tight_layout()
    fig.savefig(CHART_PATH, dpi=220, bbox_inches="tight", facecolor="white",
                pil_kwargs={"compress_level": 1})
    plt.close(fig)
    return CHART_PATH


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
    log.info("NDS M15 FLAG MONITOR v%s starting | %s", VERSION, SYMBOL)
    df = fetch_candles()
    pivots = find_pivots(df)
    flags = detect_flags(pivots)
    bt = backtest_flags(df, flags)
    chart = make_chart(df, flags)
    positive = [f for f in flags if f["type"] == "POSITIVE"]
    negative = [f for f in flags if f["type"] == "NEGATIVE"]
    lines = [
        f"📊 <b>NDS M15 FLAG MONITOR v{VERSION}</b>",
        f"🪙 Symbol: <b>{SYMBOL}</b>",
        f"🕒 Timeframe: <b>M15</b>",
        f"🗓️ Backtest: <b>{len(df)} closed candles</b> | {df.iloc[0]['time'].strftime('%Y-%m-%d')} to {df.iloc[-1]['time'].strftime('%Y-%m-%d')}",
        f"🧪 Closed trades: <b>{bt['count']}</b> | Wins: <b>{bt['wins']}</b> | Win rate: <b>{bt['win_rate']:.1f}%</b>",
        f"💰 Net PnL: <b>{bt['net_points']:.2f} price points</b> | Net R: <b>{bt['net_r']:.2f}R</b>",
        f"📈 Profit factor: <b>{bt['profit_factor']:.2f}</b> | Max drawdown: <b>{bt['max_drawdown_r']:.2f}R</b> | Open at end: <b>{len(bt['open'])}</b>",
        "🛑 Stop: 0.05% of leg 2 beyond D | Costs assumed: 0.05% fee + 0.02% slippage per side",
        "⚠️ Research backtest, not a guarantee; win is counted after estimated costs.",
        f"🟢 Positive valid flags: <b>{len(positive)}</b>",
        f"🔴 Negative valid flags: <b>{len(negative)}</b>",
        "📏 Correction >= 1/3 of leg 1; leg 2 must be 86%-114% of leg 1",
        "🎯 Positive flag: SHORT target = 86% retracement of leg 2",
        "🎯 Negative flag: LONG target = 86% retracement of leg 2",
        "🖼️ Chart: focused around the latest valid flag only; A-B-C-D is drawn with a curved line.",
        "🧪 Visual study only | No orders or trade execution",
    ]
    latest_flags = [max(flags, key=lambda f: f['points'][-1]['idx'])] if flags else []
    for idx, flag in enumerate(latest_flags, start=1):
        pts = flag["points"]
        lines.append(
            f"\n<b>LAST FLAG {flag['type']}</b> | "
            f"A {pts[0]['price']:.2f} → B {pts[1]['price']:.2f} → "
            f"C {pts[2]['price']:.2f} → D {pts[3]['price']:.2f} | "
            f"correction {flag['correction_pct']:.1f}% of leg1 | "
            f"leg2/leg1 {flag['second_ratio']:.3f}"
        )
        lines.append(
            f"{'SHORT' if flag['type']=='POSITIVE' else 'LONG'} target (86% leg2): "
            f"<b>{flag['target_86']:.2f}</b>"
        )
    report = "\n".join(lines)
    print(report.replace("<b>", "").replace("</b>", ""), flush=True)
    send_telegram(report)
    send_photo(chart, f"NDS M15 LAST VALID FLAG | {SYMBOL} | positive {len(positive)} / negative {len(negative)}")
    log.info("Backtest: closed=%d wins=%d win_rate=%.1f%% net=%.2f PF=%.2f maxDD=%.2fR", bt["count"], bt["wins"], bt["win_rate"], bt["net_points"], bt["profit_factor"], bt["max_drawdown_r"])\n    log.info("Completed: candles=%d pivots=%d flags=%d", len(df), len(pivots), len(flags))


if __name__ == "__main__":
    main()
