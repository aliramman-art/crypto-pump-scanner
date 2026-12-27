#!/usr/bin/env python3
"""Find consecutive, similarly sized H4 flags and send an annotated candlestick chart."""
import os, json, logging, hashlib
from datetime import datetime, timezone
import requests
import pandas as pd
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle

BASE = "https://data-api.binance.vision/api/v3/klines"
SYMBOL = "BTCUSDT"
INTERVAL = "4h"
CANDLE_LIMIT = 1000
PIVOT_LEFT = 2
PIVOT_RIGHT = 2
LEG_RATIO_MIN = 0.86
LEG_RATIO_MAX = 1.14
FLAG_SIZE_RATIO_MIN = 0.86
FLAG_SIZE_RATIO_MAX = 1.14
MIN_LEG1_PCT = 0.50
MIN_FLAG_SIZE_PCT = 0.75
MAX_FLAG_AGE_DAYS = 180
CHART_DIR = "h4_equal_flags_charts"
STATE_FILE = "h4_equal_flags_state.json"
TOKEN = os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("TELEGRAM_TOKEN")
CHAT = os.getenv("TELEGRAM_CHAT_ID") or os.getenv("TELEGRAM_CHAT")
COLORS = ["#00d4ff", "#ff4d9d", "#ffd166", "#a78bfa", "#7ee081",
          "#ff8c42", "#4dd0b0", "#f472b6", "#c4f15b", "#60a5fa"]
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


def fetch_candles():
    r = requests.get(BASE, params={"symbol": SYMBOL, "interval": INTERVAL,
                                   "limit": CANDLE_LIMIT}, timeout=30)
    r.raise_for_status()
    rows = r.json()
    cols = ["open_ms", "open", "high", "low", "close", "volume",
            "close_ms", "quote_volume", "trades", "taker_base",
            "taker_quote", "ignore"]
    df = pd.DataFrame(rows, columns=cols)
    for c in ("open", "high", "low", "close", "volume"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df["time"] = pd.to_datetime(df["open_ms"], unit="ms", utc=True)
    # The currently forming H4 candle must never create a confirmed pivot.
    now = pd.Timestamp.now(tz="UTC")
    df = df[df["time"] + pd.Timedelta(hours=4) <= now]
    return df.dropna(subset=["open", "high", "low", "close"]).reset_index(drop=True)


def find_pivots(df):
    raw = []
    for i in range(PIVOT_LEFT, len(df) - PIVOT_RIGHT):
        lo = float(df.low.iloc[i])
        hi = float(df.high.iloc[i])
        lows = df.low.iloc[i-PIVOT_LEFT:i+PIVOT_RIGHT+1]
        highs = df.high.iloc[i-PIVOT_LEFT:i+PIVOT_RIGHT+1]
        if lo == float(lows.min()) and lo < float(df.low.iloc[i-PIVOT_LEFT:i].min()):
            raw.append({"i": i, "kind": "L", "price": lo, "time": df.time.iloc[i]})
        if hi == float(highs.max()) and hi > float(df.high.iloc[i-PIVOT_LEFT:i].max()):
            raw.append({"i": i, "kind": "H", "price": hi, "time": df.time.iloc[i]})
    raw.sort(key=lambda p: (p["i"], p["kind"]))
    # Keep one pivot per swing: if two same-side pivots occur consecutively,
    # retain only the more extreme one.
    pivots = []
    for p in raw:
        if pivots and pivots[-1]["kind"] == p["kind"]:
            more_extreme = (p["price"] < pivots[-1]["price"] if p["kind"] == "L"
                            else p["price"] > pivots[-1]["price"])
            if more_extreme:
                pivots[-1] = p
        else:
            pivots.append(p)
    return pivots


def detect_flags(df):
    piv = find_pivots(df)
    flags = []
    cutoff = pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=MAX_FLAG_AGE_DAYS)
    for j in range(len(piv) - 3):
        a, b, c, d = piv[j:j+4]
        if not (a["kind"] == c["kind"] and b["kind"] == d["kind"]
                and a["kind"] != b["kind"]):
            continue
        if not (a["i"] < b["i"] < c["i"] < d["i"]):
            continue
        if a["kind"] == "L":
            direction = "BULL"
            leg1 = b["price"] - a["price"]
            correction = b["price"] - c["price"]
            leg2 = d["price"] - c["price"]
        else:
            direction = "BEAR"
            leg1 = a["price"] - b["price"]
            correction = c["price"] - b["price"]
            leg2 = c["price"] - d["price"]
        if min(leg1, correction, leg2) <= 0:
            continue
        leg_ratio = leg2 / leg1
        total_size = abs(d["price"] - a["price"])
        leg1_pct = leg1 / a["price"] * 100 if a["price"] else 0
        total_pct = total_size / a["price"] * 100 if a["price"] else 0
        if not (LEG_RATIO_MIN <= leg_ratio <= LEG_RATIO_MAX):
            continue
        if leg1_pct < MIN_LEG1_PCT or total_pct < MIN_FLAG_SIZE_PCT:
            continue
        if d["time"] < cutoff:
            continue
        flags.append({
            "direction": direction, "A": a, "B": b, "C": c, "D": d,
            "leg_ratio": leg_ratio, "size": total_size, "size_pct": total_pct,
            "id": f'{direction}_{int(a["time"].timestamp())}_{int(d["time"].timestamp())}'
        })
    return flags


def find_equal_consecutive_runs(flags):
    # A new flag must start after the previous flag has completed: no overlap.
    pairs = []
    for i in range(len(flags) - 1):
        first, second = flags[i], flags[i+1]
        if second["A"]["i"] <= first["D"]["i"]:
            continue
        ratio = second["size"] / first["size"] if first["size"] else 0
        if FLAG_SIZE_RATIO_MIN <= ratio <= FLAG_SIZE_RATIO_MAX:
            pairs.append((first, second, ratio))
    # Merge adjacent matching pairs into runs without duplicating flags.
    runs = []
    for first, second, ratio in pairs:
        if runs and runs[-1][-1][1]["id"] == first["id"]:
            runs[-1].append((first, second, ratio))
        else:
            runs.append([(first, second, ratio)])
    return runs


def draw_chart(df, runs, flags_override=None):
    os.makedirs(CHART_DIR, exist_ok=True)
    all_flags = list(flags_override) if flags_override is not None else []
    if flags_override is None:
        for run in runs:
            for first, second, _ in run:
                for f in (first, second):
                    if not any(x["id"] == f["id"] for x in all_flags):
                        all_flags.append(f)
    start_i = max(0, min(f["A"]["i"] for f in all_flags) - 12)
    end_i = min(len(df), max(f["D"]["i"] for f in all_flags) + 18)
    view = df.iloc[start_i:end_i].reset_index(drop=True)
    fig, ax = plt.subplots(figsize=(19, 10), dpi=170)
    ax.set_facecolor("#0b1220")
    fig.patch.set_facecolor("#0b1220")
    candle_w = 0.62
    for i, row in view.iterrows():
        up = row.close >= row.open
        color = "#22c55e" if up else "#ef4444"
        ax.vlines(i, row.low, row.high, color=color, linewidth=1.0, zorder=2)
        bottom = min(row.open, row.close)
        height = max(abs(row.close-row.open), max(row.close, row.open)*0.00003)
        ax.add_patch(Rectangle((i-candle_w/2, bottom), candle_w, height,
                               facecolor=color, edgecolor=color, linewidth=0.5, zorder=2))
    def x_of(point):
        return point["i"] - start_i
    for n, flag in enumerate(all_flags):
        color = COLORS[n % len(COLORS)]
        pts = [flag[k] for k in ("A", "B", "C", "D")]
        xs = [x_of(p) for p in pts]
        ys = [p["price"] for p in pts]
        ax.plot(xs, ys, color=color, linewidth=2.8, marker="o",
                markersize=7, zorder=5)
        for label, x, y, p in zip(("A", "B", "C", "D"), xs, ys, pts):
            offset = 13 if label in ("A", "C") else -20
            ax.annotate(f'{label}\n{y:,.1f}', (x, y), xytext=(0, offset),
                        textcoords="offset points", ha="center",
                        fontsize=10, fontweight="bold", color=color,
                        bbox=dict(boxstyle="round,pad=.2", fc="#111827",
                                  ec=color, alpha=.92), zorder=8)
        ax.text(xs[1], max(ys) if flag["direction"] == "BULL" else min(ys),
                f' F{n+1} {flag["direction"]}\nA-D={flag["size"]:,.1f}',
                color=color, fontsize=10, fontweight="bold",
                ha="center", va="bottom" if flag["direction"] == "BULL" else "top",
                bbox=dict(boxstyle="round,pad=.25", fc="#111827", ec=color, alpha=.88),
                zorder=9)
    ticks = list(range(0, len(view), max(1, len(view)//12)))
    ax.set_xticks(ticks)
    ax.set_xticklabels([view.time.iloc[t].strftime("%m-%d %H:%M") for t in ticks],
                       rotation=25, ha="right", color="#cbd5e1")
    ax.tick_params(axis="y", colors="#cbd5e1")
    ax.grid(alpha=.16, color="#94a3b8")
    ax.set_ylabel("BTC price (USDT)", color="#cbd5e1", fontsize=12)
    ax.set_title("BTCUSDT | H4 | CONSECUTIVE EQUAL-SIZE FLAGS",
                 color="white", fontsize=20, fontweight="bold", pad=16)
    for spine in ax.spines.values():
        spine.set_color("#475569")
    fig.tight_layout()
    path = os.path.join(CHART_DIR, "latest_equal_flags_h4.png")
    fig.savefig(path, bbox_inches="tight", facecolor=fig.get_facecolor())
    plt.close(fig)
    return path, all_flags


def send_photo(path, caption):
    if not TOKEN or not CHAT:
        logging.warning("Telegram secrets are missing; chart was created locally only.")
        return False
    url = f"https://api.telegram.org/bot{TOKEN}/sendPhoto"
    with open(path, "rb") as photo:
        r = requests.post(url, data={"chat_id": CHAT, "caption": caption[:1024]},
                          files={"photo": photo}, timeout=45)
    r.raise_for_status()
    return True


def main():
    df = fetch_candles()
    if len(df) < 80:
        raise RuntimeError(f"Not enough closed H4 candles: {len(df)}")
    flags = detect_flags(df)
    runs = find_equal_consecutive_runs(flags)
    logging.info("Closed H4 candles=%d valid flags=%d matching runs=%d",
                 len(df), len(flags), len(runs))
    if not flags:
        logging.info("No valid H4 flags found; nothing to chart.")
        return
    if not runs:
        logging.info("No matching consecutive pairs; creating a chart of all %d valid flags.", len(flags))
        path, drawn = draw_chart(df, [], flags_override=flags)
    else:
        path, drawn = draw_chart(df, runs)
    signature_data = "|".join(
        f'{f["id"]}:{f["size"]:.8f}' for f in drawn
    )
    signature = hashlib.sha256(signature_data.encode()).hexdigest()
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            state = json.load(f)
    except Exception:
        state = {}
    if state.get("last_signature") == signature:
        logging.info("Same chart signature already sent; skipping duplicate Telegram alert.")
        return
    pairs_count = sum(len(run) for run in runs)
    if runs:
        caption = (f"BTCUSDT H4 | {len(drawn)} flags in {len(runs)} equal-size consecutive run(s)\\n"
                   f"Leg2/Leg1: {LEG_RATIO_MIN:.2f}-{LEG_RATIO_MAX:.2f} | "
                   f"A-D size ratio: {FLAG_SIZE_RATIO_MIN:.2f}-{FLAG_SIZE_RATIO_MAX:.2f}\\n"
                   f"Matching adjacent pairs: {pairs_count}")
    else:
        caption = (f"BTCUSDT H4 | All {len(drawn)} valid flags (different colors)\\n"
                   "No consecutive non-overlapping equal-size pair found.\\n"
                   f"Each flag: Leg2/Leg1 {LEG_RATIO_MIN:.2f}-{LEG_RATIO_MAX:.2f}; "
                   f"minimum A-D size {MIN_FLAG_SIZE_PCT:.2f}%")
    if send_photo(path, caption):
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump({"last_signature": signature,
                       "sent_at": datetime.now(timezone.utc).isoformat()},
                      f, indent=2)
        logging.info("Chart sent to Telegram.")
    else:
        logging.info("Chart not sent because Telegram is not configured.")


if __name__ == "__main__":
    main()
