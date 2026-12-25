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
    """Detect START -> F1 -> 1 -> F2 -> 2 -> 3.
    Bullish: 1 and 2 are both lows; 1 is before F2, 2 is after F2,
    and low(2) < low(1). Bearish is the exact mirror using two highs.
    """
    ps = pivots(rows)
    candidates = []
    min_node_spacing = MIN_NODE_SPACING if timeframe_minutes <= 15 else 1
    highs = [p for p in ps if p["type"] == "H"]
    lows = [p for p in ps if p["type"] == "L"]

    # Bullish: START low, F1 high, pullback low 1, F2 higher high,
    # pullback low 2 below low 1, then higher high 3.
    for f1 in highs:
        # START is the actual candle low, not merely the lowest confirmed pivot.
        # Bound the search to the maximum allowed structure age before F1.
        lookback = max(1, int(MAX_STRUCTURE_AGE_HOURS * 60 / timeframe_minutes))
        start_left = max(0, f1["idx"] - lookback)
        if start_left >= f1["idx"]:
            continue
        start_idx = min(range(start_left, f1["idx"]), key=lambda i: rows[i]["low"])
        start = {"idx": start_idx, "time": rows[start_idx]["time"],
                 "price": rows[start_idx]["low"], "type": "L"}
        for f2 in highs:
            if f2["idx"] <= f1["idx"] or f2["price"] <= f1["price"]:
                continue
            ones = [p for p in lows if f1["idx"] < p["idx"] < f2["idx"]]
            if not ones:
                continue
            for three in highs:
                if three["idx"] <= f2["idx"] or three["price"] <= f2["price"]:
                    continue
                twos = [p for p in lows if f2["idx"] < p["idx"] < three["idx"]]
                for one in ones:
                    for two in twos:
                        if two["price"] >= one["price"]:
                            continue
                        if start["price"] >= min(one["price"], two["price"]):
                            continue
                        # Bullish START is the absolute structural low and node 3
                        # is the absolute structural high between START and 3.
                        section = rows[start["idx"]:three["idx"] + 1]
                        if start["price"] > min(r["low"] for r in section):
                            continue
                        if three["price"] < max(r["high"] for r in section):
                            continue
                        # Reject micro-structures: every main impulse leg must move
                        # at least MIN_LEG_PCT percent, and pivots need real spacing.
                        main_nodes = [start, f1, one, f2, two, three]
                        if any(main_nodes[k+1]["idx"] - main_nodes[k]["idx"] < min_node_spacing for k in range(len(main_nodes)-1)):
                            continue
                        impulse_pcts = [
                            (f1["price"] - start["price"]) / start["price"] * 100,
                            (f2["price"] - f1["price"]) / f1["price"] * 100,
                            (three["price"] - f2["price"]) / f2["price"] * 100,
                        ]
                        if any(pct < MIN_LEG_PCT for pct in impulse_pcts):
                            continue
                        confirm_idx = three["idx"] + PIVOT_RIGHT
                        if confirm_idx >= len(rows):
                            continue
                        confirmed_at = rows[confirm_idx]["time"] + timedelta(minutes=timeframe_minutes)
                        if (utc_now() - confirmed_at).total_seconds() > MAX_STRUCTURE_AGE_HOURS * 3600:
                            continue
                        candidates.append({
                            "direction": "BULLISH", "start": start, "f1": f1,
                            "pullback_one": one, "f2": f2, "pullback_two": two,
                            "three": three, "confirmed_at": confirmed_at,
                            "levels": [one["price"], two["price"], start["price"]],
                        })

    # Bearish mirror: START high, F1 low, pullback high 1, F2 lower low,
    # pullback high 2 above high 1, then lower low 3.
    for f1 in lows:
        # Bearish START is the actual candle high, mirrored from bullish logic.
        lookback = max(1, int(MAX_STRUCTURE_AGE_HOURS * 60 / timeframe_minutes))
        start_left = max(0, f1["idx"] - lookback)
        if start_left >= f1["idx"]:
            continue
        start_idx = max(range(start_left, f1["idx"]), key=lambda i: rows[i]["high"])
        start = {"idx": start_idx, "time": rows[start_idx]["time"],
                 "price": rows[start_idx]["high"], "type": "H"}
        for f2 in lows:
            if f2["idx"] <= f1["idx"] or f2["price"] >= f1["price"]:
                continue
            ones = [p for p in highs if f1["idx"] < p["idx"] < f2["idx"]]
            if not ones:
                continue
            for three in lows:
                if three["idx"] <= f2["idx"] or three["price"] >= f2["price"]:
                    continue
                twos = [p for p in highs if f2["idx"] < p["idx"] < three["idx"]]
                for one in ones:
                    for two in twos:
                        if two["price"] <= one["price"]:
                            continue
                        if start["price"] <= max(one["price"], two["price"]):
                            continue
                        # Bearish mirror: START is the absolute structural high
                        # and node 3 is the absolute structural low through node 3.
                        section = rows[start["idx"]:three["idx"] + 1]
                        if start["price"] < max(r["high"] for r in section):
                            continue
                        if three["price"] > min(r["low"] for r in section):
                            continue
                        # Reject micro-structures: every main impulse leg must move
                        # at least MIN_LEG_PCT percent, and pivots need real spacing.
                        main_nodes = [start, f1, one, f2, two, three]
                        if any(main_nodes[k+1]["idx"] - main_nodes[k]["idx"] < min_node_spacing for k in range(len(main_nodes)-1)):
                            continue
                        impulse_pcts = [
                            (start["price"] - f1["price"]) / start["price"] * 100,
                            (f1["price"] - f2["price"]) / f1["price"] * 100,
                            (f2["price"] - three["price"]) / f2["price"] * 100,
                        ]
                        if any(pct < MIN_LEG_PCT for pct in impulse_pcts):
                            continue
                        confirm_idx = three["idx"] + PIVOT_RIGHT
                        if confirm_idx >= len(rows):
                            continue
                        confirmed_at = rows[confirm_idx]["time"] + timedelta(minutes=timeframe_minutes)
                        if (utc_now() - confirmed_at).total_seconds() > MAX_STRUCTURE_AGE_HOURS * 3600:
                            continue
                        candidates.append({
                            "direction": "BEARISH", "start": start, "f1": f1,
                            "pullback_one": one, "f2": f2, "pullback_two": two,
                            "three": three, "confirmed_at": confirmed_at,
                            "levels": [one["price"], two["price"], start["price"]],
                        })

    if not candidates:
        return None
    candidates.sort(key=lambda p: p["three"]["time"], reverse=True)
    return candidates[0]


def pattern_nodes(pattern):
    return [
        ("START", pattern["start"]),
        ("F1", pattern["f1"]),
        ("1", pattern["pullback_one"]),
        ("F2", pattern["f2"]),
        ("2", pattern["pullback_two"]),
        ("3", pattern["three"]),
    ]

def fmt_price(x):
    return f"{x:,.2f}" if abs(x) >= 1000 else f"{x:.4f}"


def draw_chart(pattern, rows, timeframe_label):
    Path(CHART_DIR).mkdir(parents=True, exist_ok=True)
    nodes = pattern_nodes(pattern)
    left = max(0, pattern["start"]["idx"] - 30)
    right = min(len(rows), max(pattern["three"]["idx"] + 45, pattern["start"]["idx"] + 140))
    view = rows[left:right]
    fig, ax = plt.subplots(figsize=(16, 9))
    for x, c in enumerate(view):
        color = "#16865b" if c["close"] >= c["open"] else "#d34b4b"
        ax.vlines(x, c["low"], c["high"], color=color, linewidth=1.0, zorder=2)
        body_y = min(c["open"], c["close"])
        body_h = max(abs(c["close"] - c["open"]), abs(c["close"]) * 0.000015)
        ax.add_patch(Rectangle((x-0.32, body_y), 0.64, body_h, facecolor=color, edgecolor=color, alpha=0.8, zorder=3))
    coords = [(n["idx"]-left, n["price"]) for _, n in nodes]
    path_color = "#16865b" if pattern["direction"] == "BULLISH" else "#bd4653"
    # Draw a gently curved Bezier segment between every pair of structural nodes.
    price_span = max(y for _, y in coords) - min(y for _, y in coords)
    bend = max(price_span * 0.035, 1e-9)
    for i in range(len(coords) - 1):
        (x0, y0), (x1, y1) = coords[i], coords[i + 1]
        direction = 1 if i % 2 == 0 else -1
        control = ((x0 + x1) / 2, (y0 + y1) / 2 + direction * bend)
        curve = MplPath([(x0, y0), control, (x1, y1)],
                        [MplPath.MOVETO, MplPath.CURVE3, MplPath.CURVE3])
        ax.add_patch(PathPatch(curve, facecolor="none", edgecolor=path_color,
                               linewidth=2.4, zorder=4))
    for (name, node), (x, y) in zip(nodes, coords):
        ax.scatter([x], [y], s=85, zorder=6, edgecolors="white", linewidths=0.8)
        offset = 20 if name in ("START", "1", "2") else -30
        ax.annotate(f"{name}\\n{fmt_price(y)}", (x, y), xytext=(0, offset), textcoords="offset points",
                    ha="center", va="center", fontsize=9, fontweight="bold",
                    bbox={"boxstyle":"round,pad=0.25","fc":"white","ec":"#777777","alpha":0.92})
    level_colors = ["#b44b58", "#3567a8", "#57427f"]
    x0, x1 = pattern["three"]["idx"] - left, len(view) - 1
    for j, (level, color) in enumerate(zip(pattern["levels"], level_colors), start=1):
        ax.hlines(level, x0, x1, colors=color, linestyles=(0, (5, 4)), linewidth=1.4, alpha=0.9)
        ax.text(min(x0+4, x1-2), level, f"3? level {j}  {fmt_price(level)}", color=color, fontsize=8, va="bottom")
    direction_fa = "صعودی" if pattern["direction"] == "BULLISH" else "نزولی"
    ax.set_title(f"NDS BTC {timeframe_label} | {direction_fa} F1-F2-3 structure with 1 before F2 and 2 after F2", fontsize=14, weight="bold")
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
            send_text(f"NDS BTC {timeframe_label} | ساختار کامل صعودی یا نزولی F1 → نودهای باز 1/2 → F2 → 3 پیدا نشد.")
            print(f"NO_BULLISH_OR_BEARISH_F1_F2_3_STRUCTURE timeframe={timeframe_label}")
            continue
        path = draw_chart(pattern, rows, timeframe_label)
        nodes = pattern_nodes(pattern)
        node_text = " | ".join(f"{name} {fmt_price(node['price'])}" for name, node in nodes)
        levels = " / ".join(fmt_price(x) for x in pattern["levels"])
        direction_fa = "صعودی" if pattern["direction"] == "BULLISH" else "نزولی"
        caption = (f"NDS BTC {timeframe_label} | ساختار {direction_fa}\n{node_text}\n"
                   f"سه سطح احتمالی اصلاح: {levels}\n"
                   f"تأیید نود 3: {pattern['confirmed_at'].isoformat()}\n"
                   "در ساختار صعودی قیمت نود 2 هر جفت پایین‌تر از 1 و در ساختار نزولی بالاتر از 1 است.")
        sent = send_photo(path, caption)
        print(f"STRUCTURE_FOUND timeframe={timeframe_label} direction={pattern['direction']} open_pairs=1 F1={pattern['f1']['price']} F2={pattern['f2']['price']} THREE={pattern['three']['price']} telegram_sent={sent}")


if __name__ == "__main__":
    main()
