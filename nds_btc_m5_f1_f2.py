import os
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path

import requests
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle, PathPatch
from matplotlib.path import Path as MplPath

VERSION = "5.0.0"
SYMBOL = "PF_XBTUSD"
TIMEFRAMES = [("5m", 5, "M5"), ("4h", 240, "H4")]
CANDLE_COUNT = 1000
PIVOT_LEFT = 2
PIVOT_RIGHT = 2
MIN_NODE_SPACING = 5
START_LEFT = 5
START_RIGHT = 5
LEG_TOLERANCE_PCT = 2.0
MIN_LEG_PCT = 0.75
MAX_STRUCTURE_AGE_HOURS = 48
CHART_DIR = "nds_btc_f1_f2_charts"
TOKEN = os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("TELEGRAM_TOKEN")
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID") or os.getenv("TELEGRAM_CHAT")
BASE = "https://futures.kraken.com/api/charts/v1/trade"
SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "NDS-BTC-M5-F1-F2/1.0", "Accept": "application/json"})

NAMES = ["START", "F1", "PULLBACK_1", "F2", "PULLBACK_2", "3"]


def utc_now():
    return datetime.now(timezone.utc)


def parse_time(value):
    if isinstance(value, (int, float)):
        value = float(value)
        if value > 10_000_000_000:
            value /= 1000
        return datetime.fromtimestamp(value, tz=timezone.utc)
    raw = str(value).strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def fetch_candles(interval, timeframe_minutes):
    end = utc_now()
    start = end - timedelta(minutes=timeframe_minutes * (CANDLE_COUNT + 20))
    url = f"{BASE}/{SYMBOL}/{interval}"
    step_seconds = timeframe_minutes * 60
    cursor = int(start.timestamp())
    end_s = int(end.timestamp())
    rows = {}
    for _ in range(8):
        response = SESSION.get(url, params={"from": cursor, "to": end_s, "count": 1000}, timeout=25)
        response.raise_for_status()
        payload = response.json()
        raw = payload.get("candles", [])
        if not raw:
            break
        stamps = []
        for c in raw:
            try:
                dt = parse_time(c["time"])
                row = {
                    "time": dt,
                    "open": float(c["open"]),
                    "high": float(c["high"]),
                    "low": float(c["low"]),
                    "close": float(c["close"]),
                }
                if row["high"] >= row["low"]:
                    rows[int(dt.timestamp() * 1000)] = row
                    stamps.append(int(dt.timestamp()))
            except (KeyError, TypeError, ValueError):
                continue
        if not stamps:
            break
        nxt = max(stamps) + step_seconds
        if nxt <= cursor or nxt >= end_s:
            break
        cursor = nxt
        if len(raw) < 1000 and not payload.get("more_candles"):
            break
    result = [rows[k] for k in sorted(rows)]
    # Only closed candles are used for pivot confirmation.
    now = utc_now()
    result = [r for r in result if r["time"] + timedelta(minutes=timeframe_minutes) <= now]
    return result[-CANDLE_COUNT:]


def pivots(rows):
    out = []
    for i in range(PIVOT_LEFT, len(rows) - PIVOT_RIGHT):
        highs = [rows[j]["high"] for j in range(i-PIVOT_LEFT, i+PIVOT_RIGHT+1)]
        lows = [rows[j]["low"] for j in range(i-PIVOT_LEFT, i+PIVOT_RIGHT+1)]
        is_h = rows[i]["high"] >= max(highs) and rows[i]["high"] > max(rows[j]["high"] for j in range(i-PIVOT_LEFT, i))
        is_l = rows[i]["low"] <= min(lows) and rows[i]["low"] < min(rows[j]["low"] for j in range(i-PIVOT_LEFT, i))
        if not is_h and not is_l:
            continue
        if is_h and is_l:
            kind = "H" if rows[i]["high"] - rows[i]["open"] >= rows[i]["open"] - rows[i]["low"] else "L"
        else:
            kind = "H" if is_h else "L"
        node = {"idx": i, "time": rows[i]["time"], "price": rows[i]["high"] if kind == "H" else rows[i]["low"], "type": kind}
        if out and out[-1]["type"] == kind:
            prev = out[-1]
            if (kind == "H" and node["price"] >= prev["price"]) or (kind == "L" and node["price"] <= prev["price"]):
                out[-1] = node
        else:
            out.append(node)
    return out


def start_is_extreme(rows, idx, kind):
    if idx < START_LEFT or idx + START_RIGHT >= len(rows):
        return False
    if kind == "L":
        v = rows[idx]["low"]
        return v < min(rows[j]["low"] for j in range(idx-START_LEFT, idx+START_RIGHT+1) if j != idx)
    v = rows[idx]["high"]
    return v > max(rows[j]["high"] for j in range(idx-START_LEFT, idx+START_RIGHT+1) if j != idx)


def pullback_pairs(segment, kind, direction):
    """Return sequential (1, 2) pullback pairs; enforce the directional 1/2 price rule."""
    nodes = [p for p in segment if p["type"] == kind]
    if len(nodes) < 2 or len(nodes) % 2:
        return None
    pairs = []
    for i in range(0, len(nodes), 2):
        one, two = nodes[i], nodes[i + 1]
        if direction == "BULLISH" and not two["price"] < one["price"]:
            return None
        if direction == "BEARISH" and not two["price"] > one["price"]:
            return None
        pairs.append({"one": one, "two": two})
    return pairs


def detect(rows, timeframe_minutes):
    """Find the main NDS sequence even while it is still forming.
    A valid open structure ends at pullback 2; node 3 is optional.
    """
    ps = pivots(rows)
    candidates = []
    min_node_spacing = MIN_NODE_SPACING if timeframe_minutes <= 15 else 1
    highs = [p for p in ps if p["type"] == "H"]
    lows = [p for p in ps if p["type"] == "L"]
    lookback = max(1, int(MAX_STRUCTURE_AGE_HOURS * 60 / timeframe_minutes))

    # Bullish: START low -> F1 high -> 1 low -> F2 higher high -> 2 lower low.
    for f1 in highs:
        start_left = max(0, f1["idx"] - lookback)
        if start_left >= f1["idx"]:
            continue
        start_idx = min(range(start_left, f1["idx"]), key=lambda i: rows[i]["low"])
        start = {"idx": start_idx, "time": rows[start_idx]["time"],
                 "price": rows[start_idx]["low"], "type": "L"}
        ones = [p for p in lows if f1["idx"] < p["idx"]]
        for one in ones:
            for f2 in highs:
                if f2["idx"] <= one["idx"] or f2["price"] <= f1["price"]:
                    continue
                twos = [p for p in lows if p["idx"] > f2["idx"] and p["price"] < one["price"]]
                for two in twos:
                    main = [start, f1, one, f2, two]
                    if any(main[k+1]["idx"] - main[k]["idx"] < min_node_spacing for k in range(len(main)-1)):
                        continue
                    section = rows[start["idx"]:two["idx"]+1]
                    if start["price"] > min(x["low"] for x in section):
                        continue
                    if f2["price"] < max(x["high"] for x in rows[f1["idx"]:two["idx"]+1]):
                        continue
                    three_opts = [p for p in highs if p["idx"] > two["idx"] and p["price"] > f2["price"]]
                    three = three_opts[-1] if three_opts else None
                    last_idx = three["idx"] if three else len(rows)-1
                    if last_idx <= two["idx"]:
                        continue
                    confirmed_at = rows[min((three["idx"] + PIVOT_RIGHT) if three else two["idx"], len(rows)-1)]["time"]
                    if (utc_now() - confirmed_at).total_seconds() > MAX_STRUCTURE_AGE_HOURS * 3600:
                        continue
                    candidates.append({
                        "direction": "BULLISH", "start": start, "f1": f1,
                        "pullback_one": one, "f2": f2, "pullback_two": two,
                        "three": three, "last_idx": last_idx,
                        "confirmed_at": confirmed_at,
                        "levels": [one["price"], two["price"], start["price"]],
                    })

    # Bearish mirror: START high -> F1 low -> 1 high -> F2 lower low -> 2 higher high.
    for f1 in lows:
        start_left = max(0, f1["idx"] - lookback)
        if start_left >= f1["idx"]:
            continue
        start_idx = max(range(start_left, f1["idx"]), key=lambda i: rows[i]["high"])
        start = {"idx": start_idx, "time": rows[start_idx]["time"],
                 "price": rows[start_idx]["high"], "type": "H"}
        ones = [p for p in highs if p["idx"] > f1["idx"]]
        for one in ones:
            for f2 in lows:
                if f2["idx"] <= one["idx"] or f2["price"] >= f1["price"]:
                    continue
                twos = [p for p in highs if p["idx"] > f2["idx"] and p["price"] > one["price"]]
                for two in twos:
                    main = [start, f1, one, f2, two]
                    if any(main[k+1]["idx"] - main[k]["idx"] < min_node_spacing for k in range(len(main)-1)):
                        continue
                    section = rows[start["idx"]:two["idx"]+1]
                    if start["price"] < max(x["high"] for x in section):
                        continue
                    if f2["price"] > min(x["low"] for x in rows[f1["idx"]:two["idx"]+1]):
                        continue
                    three_opts = [p for p in lows if p["idx"] > two["idx"] and p["price"] < f2["price"]]
                    three = three_opts[-1] if three_opts else None
                    last_idx = three["idx"] if three else len(rows)-1
                    if last_idx <= two["idx"]:
                        continue
                    confirmed_at = rows[min((three["idx"] + PIVOT_RIGHT) if three else two["idx"], len(rows)-1)]["time"]
                    if (utc_now() - confirmed_at).total_seconds() > MAX_STRUCTURE_AGE_HOURS * 3600:
                        continue
                    candidates.append({
                        "direction": "BEARISH", "start": start, "f1": f1,
                        "pullback_one": one, "f2": f2, "pullback_two": two,
                        "three": three, "last_idx": last_idx,
                        "confirmed_at": confirmed_at,
                        "levels": [one["price"], two["price"], start["price"]],
                    })

    if not candidates:
        return None
    # Prefer the most recently confirmed/formed main structure, not the
    # largest collection of nearby pivots.
    candidates.sort(key=lambda p: (p["pullback_two"]["time"], p["f2"]["time"]), reverse=True)
    return candidates[0]


def pattern_nodes(pattern):
    nodes = [
        ("START", pattern["start"]), ("F1", pattern["f1"]),
        ("1", pattern["pullback_one"]), ("F2", pattern["f2"]),
        ("2", pattern["pullback_two"]),
    ]
    if pattern.get("three") is not None:
        nodes.append(("3", pattern["three"]))
    return nodes

def fmt_price(x):
    return f"{x:,.2f}" if abs(x) >= 1000 else f"{x:.4f}"

def draw_chart(pattern, rows, timeframe_label):
    Path(CHART_DIR).mkdir(parents=True, exist_ok=True)
    nodes = pattern_nodes(pattern)
    current_idx = pattern.get("last_idx", len(rows)-1)
    left = max(0, pattern["start"]["idx"] - 30)
    right = min(len(rows), max(current_idx + 45, pattern["start"]["idx"] + 140))
    view = rows[left:right]
    fig, ax = plt.subplots(figsize=(16, 9))
    for x, candle in enumerate(view):
        color = "#16865b" if candle["close"] >= candle["open"] else "#d34b4b"
        ax.vlines(x, candle["low"], candle["high"], color=color, linewidth=1.0, zorder=2)
        body_y = min(candle["open"], candle["close"])
        body_h = max(abs(candle["close"] - candle["open"]), abs(candle["close"]) * 0.000015)
        ax.add_patch(Rectangle((x-0.32, body_y), 0.64, body_h,
                               facecolor=color, edgecolor=color, alpha=0.8, zorder=3))

    coords = [(node["idx"]-left, node["price"]) for _, node in nodes]
    path_color = "#16865b" if pattern["direction"] == "BULLISH" else "#bd4653"
    for i in range(len(coords)-1):
        (x0, y0), (x1, y1) = coords[i], coords[i+1]
        control = ((x0+x1)/2, (y0+y1)/2 + (1 if i % 2 == 0 else -1) *
                   max((max(y for _, y in coords)-min(y for _, y in coords))*0.035, 1e-9))
        curve = MplPath([(x0,y0), control, (x1,y1)],
                        [MplPath.MOVETO, MplPath.CURVE3, MplPath.CURVE3])
        ax.add_patch(PathPatch(curve, facecolor="none", edgecolor=path_color,
                               linewidth=2.6, zorder=4))

    # Continue the real market path in green to the latest closed candle when
    # node 3 has not yet been confirmed.
    # Show the real sequence of subsequent confirmed swings, rather than
    # drawing an artificial straight segment from node 2 to the latest candle.
    trace_start = pattern["pullback_two"]["idx"]
    tail_pivots = [p for p in pivots(rows)
                   if trace_start < p["idx"] <= current_idx]
    trace_points = [(trace_start-left, pattern["pullback_two"]["price"])]
    trace_points.extend((p["idx"]-left, p["price"]) for p in tail_pivots)
    if trace_points[-1][0] < current_idx-left:
        trace_points.append((current_idx-left, rows[current_idx]["close"]))
    if len(trace_points) > 1:
        ax.plot([p[0] for p in trace_points], [p[1] for p in trace_points],
                color=path_color, linewidth=2.4, alpha=0.95, zorder=4)

    for (name, node), (x, y) in zip(nodes, coords):
        ax.scatter([x], [y], s=85, zorder=6, edgecolors="white", linewidths=0.8)
        offset = 20 if name in ("START", "1", "2") else -30
        ax.annotate(f"{name}\n{fmt_price(y)}", (x,y), xytext=(0,offset),
                    textcoords="offset points", ha="center", va="center",
                    fontsize=9, fontweight="bold",
                    bbox={"boxstyle":"round,pad=0.25","fc":"white","ec":"#777777","alpha":0.92})

    # The three scenarios begin only AFTER price has made node 3 and
    # starts retracing away from that extreme. Each route branches from a
    # different depth of the same pullback, then curves back in the trend
    # direction. No scenarios are drawn while node 3 is still unconfirmed.
    if pattern.get("three") is not None:
        three = pattern["three"]
        start_price = pattern["start"]["price"]
        extreme = three["price"]
        full_range = abs(extreme - start_price)
        trend_sign = 1 if pattern["direction"] == "BULLISH" else -1
        # Illustrative pullback depths: shallow, medium and deep portions
        # of the START-to-3 range. These are scenario levels, not signals.
        pullback_depths = (1/3, 2/3, 1.0)
        scenario_colors = ["#bd4653", "#3567a8", "#57427f"]
        scenario_names = ["سناریو ۱", "سناریو ۲", "سناریو ۳"]
        horizon = max(12, min(45, int(240 / (5 if timeframe_label == "M5" else 240))))
        pullback_x0 = three["idx"] - left
        pullback_x1 = pullback_x0 + max(5, horizon // 3)
        deepest_level = extreme - trend_sign * full_range
        # Shared retracement path from the 3 extreme toward START.
        ax.plot([pullback_x0, pullback_x1],
                [extreme, deepest_level],
                color="#bd4653", linewidth=2.6, zorder=5)
        for depth, color, label in zip(pullback_depths, scenario_colors, scenario_names):
            level = extreme - trend_sign * full_range * depth
            branch_x = pullback_x0 + (pullback_x1 - pullback_x0) * depth
            # Rebound is a hypothetical continuation in the original trend direction.
            rebound = full_range * (0.25 + 0.25 * depth)
            xs = [branch_x, branch_x + horizon*0.22,
                  branch_x + horizon*0.58, branch_x + horizon]
            ys = [level, level + trend_sign*rebound*0.15,
                  level + trend_sign*rebound*0.72, level + trend_sign*rebound]
            path = MplPath([(xs[0],ys[0]),(xs[1],ys[1]),(xs[2],ys[2]),(xs[3],ys[3])],
                          [MplPath.MOVETO,MplPath.CURVE4,MplPath.CURVE4,MplPath.CURVE4])
            ax.add_patch(PathPatch(path, facecolor="none", edgecolor=color,
                                   linewidth=2.1, linestyle=(0,(5,3)), zorder=5))
            ax.annotate(label, (xs[-1],ys[-1]), xytext=(4,0), textcoords="offset points",
                        color=color, fontsize=8, va="center")

    direction_fa = "صعودی" if pattern["direction"] == "BULLISH" else "نزولی"
    stage = "نقطه 3 تأیید شده" if pattern.get("three") is not None else "ساختار باز؛ ادامه تا آخرین کندل"
    ax.set_title(f"NDS BTC {timeframe_label} | {direction_fa} | {stage}", fontsize=14, weight="bold")
    ax.set_xlabel(f"Closed {timeframe_label} candles")
    ax.set_ylabel("BTC price")
    ax.grid(True, alpha=0.22)
    ax.margins(x=0.05, y=0.16)
    fig.tight_layout()
    out = os.path.join(CHART_DIR, f"BTC_{timeframe_label}_NDS_{pattern['direction']}_F1_F2_{int(time.time())}.png")
    fig.savefig(out, dpi=180, bbox_inches="tight")
    plt.close(fig)
    return out

def send_photo(path, caption):
    if not TOKEN or not CHAT_ID:
        print("TELEGRAM_NOT_CONFIGURED")
        return False
    with open(path, "rb") as f:
        r = SESSION.post(f"https://api.telegram.org/bot{TOKEN}/sendPhoto",
                         data={"chat_id": CHAT_ID, "caption": caption[:1000]},
                         files={"photo": (Path(path).name, f, "image/png")}, timeout=30)
    r.raise_for_status()
    payload = r.json()
    if not payload.get("ok"):
        raise RuntimeError(f"Telegram API error: {payload}")
    return True


def send_text(message):
    if not TOKEN or not CHAT_ID:
        print(message)
        return
    r = SESSION.post(f"https://api.telegram.org/bot{TOKEN}/sendMessage",
                     json={"chat_id": CHAT_ID, "text": message}, timeout=30)
    r.raise_for_status()
    if not r.json().get("ok"):
        raise RuntimeError("Telegram sendMessage failed")


def main():
    for interval, timeframe_minutes, timeframe_label in TIMEFRAMES:
        rows = fetch_candles(interval, timeframe_minutes)
        print(f"BTC_{timeframe_label}_CLOSED_CANDLES={len(rows)} MIN_IMPULSE_LEG_PCT={MIN_LEG_PCT} MIN_NODE_SPACING={MIN_NODE_SPACING if timeframe_minutes <= 15 else 1}")
        pattern = detect(rows, timeframe_minutes)
        if not pattern:
            send_text(f"NDS BTC {timeframe_label} | ساختار اصلی F1 → 1 → F2 → 2 پیدا نشد.")
            print(f"NO_OPEN_OR_COMPLETE_F1_F2_STRUCTURE timeframe={timeframe_label}")
            continue
        path = draw_chart(pattern, rows, timeframe_label)
        nodes = pattern_nodes(pattern)
        node_text = " | ".join(f"{name} {fmt_price(node['price'])}" for name, node in nodes)
        direction_fa = "صعودی" if pattern["direction"] == "BULLISH" else "نزولی"
        stage = "نقطه 3 تأیید شده" if pattern.get("three") is not None else "ساختار هنوز باز است"
        caption = (f"NDS BTC {timeframe_label} | ساختار {direction_fa}\n{node_text}\n"
                   f"وضعیت: {stage}\n"
                   "خط سبز مسیر واقعی بازار است؛ سه مسیر رنگی فقط سناریوهای احتمالی ادامه حرکت هستند و تأییدشده نیستند.")
        sent = send_photo(path, caption)
        print(f"STRUCTURE_FOUND timeframe={timeframe_label} direction={pattern['direction']} "
              f"open_pairs=1 stage={stage} telegram_sent={sent}")

if __name__ == "__main__":
    main()
