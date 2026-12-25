import os
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path

import requests
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle

VERSION = "1.0.0"
SYMBOL = "PF_XBTUSD"
INTERVAL = "5m"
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

NAMES = ["START", "N1", "S1", "F1", "S2", "N2", "S3", "F2", "S4", "F3"]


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


def fetch_candles():
    end = utc_now()
    start = end - timedelta(minutes=5 * (CANDLE_COUNT + 20))
    url = f"{BASE}/{SYMBOL}/{INTERVAL}"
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
        nxt = max(stamps) + 300
        if nxt <= cursor or nxt >= end_s:
            break
        cursor = nxt
        if len(raw) < 1000 and not payload.get("more_candles"):
            break
    result = [rows[k] for k in sorted(rows)]
    # Only closed five-minute candles are used for pivot confirmation.
    now = utc_now()
    result = [r for r in result if r["time"] + timedelta(minutes=5) <= now]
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


def detect(rows):
    ps = pivots(rows)
    found = []
    patterns = {
        "SHORT": ["L", "H", "L", "H", "L", "H", "L", "H", "L", "H"],
        "LONG":  ["H", "L", "H", "L", "H", "L", "H", "L", "H", "L"],
    }
    for i in range(len(ps) - 9):
        seq = ps[i:i+10]
        direction = next((d for d, types in patterns.items() if [p["type"] for p in seq] == types), None)
        if not direction:
            continue
        if any(b["idx"] - a["idx"] < MIN_NODE_SPACING for a, b in zip(seq, seq[1:])):
            continue
        start, n1, s1, f1, s2, n2, s3, f2, s4, f3 = seq
        short = direction == "SHORT"
        if not start_is_extreme(rows, start["idx"], "L" if short else "H"):
            continue
        if short:
            geometry = (start["price"] < n1["price"] and f1["price"] > n1["price"]
                        and s2["price"] < s1["price"] and f2["price"] > f1["price"]
                        and s4["price"] < s3["price"] and f3["price"] > start["price"])
            legs = [f1["price"] - start["price"], f2["price"] - s2["price"], f3["price"] - s4["price"]]
            origins = [start["price"], s2["price"], s4["price"]]
        else:
            geometry = (start["price"] > n1["price"] and f1["price"] < n1["price"]
                        and s2["price"] > s1["price"] and f2["price"] < f1["price"]
                        and s4["price"] > s3["price"] and f3["price"] < start["price"])
            legs = [start["price"] - f1["price"], s2["price"] - f2["price"], s4["price"] - f3["price"]]
            origins = [start["price"], s2["price"], s4["price"]]
        if not geometry or min(legs) <= 0:
            continue
        smallest, largest = min(legs), max(legs)
        diff = (largest - smallest) / smallest * 100
        if diff >= LEG_TOLERANCE_PCT:
            continue
        if any((leg / origin * 100) < MIN_LEG_PCT for leg, origin in zip(legs, origins) if origin > 0):
            continue
        confirm_idx = f3["idx"] + PIVOT_RIGHT
        if confirm_idx >= len(rows):
            continue
        confirmed_at = rows[confirm_idx]["time"] + timedelta(minutes=5)
        if (utc_now() - confirmed_at).total_seconds() > MAX_STRUCTURE_AGE_HOURS * 3600:
            continue
        pattern = {name.lower(): node for name, node in zip(NAMES, seq)}
        pattern.update({"direction": direction, "final": f3, "legs": legs, "leg_diff_pct": diff, "confirmed_at": confirmed_at})
        found.append(pattern)
    # Return the newest complete structure only, regardless of direction.
    found.sort(key=lambda p: p["f3"]["time"], reverse=True)
    return found[0] if found else None


def fmt_price(x):
    return f"{x:,.2f}" if abs(x) >= 1000 else f"{x:.4f}"


def draw_chart(pattern, rows):
    Path(CHART_DIR).mkdir(parents=True, exist_ok=True)
    start_idx, end_idx = pattern["start"]["idx"], pattern["f3"]["idx"]
    left = max(0, start_idx - 25)
    right = min(len(rows), max(end_idx + 30, start_idx + 120))
    view = rows[left:right]
    if len(view) < 10:
        raise RuntimeError("Not enough candles around the detected structure")
    fig, ax = plt.subplots(figsize=(16, 9))
    for x, c in enumerate(view):
        color = "#16865b" if c["close"] >= c["open"] else "#d34b4b"
        ax.vlines(x, c["low"], c["high"], color=color, linewidth=1.0, zorder=2)
        body_y = min(c["open"], c["close"])
        body_h = max(abs(c["close"] - c["open"]), abs(c["close"]) * 0.000015)
        ax.add_patch(Rectangle((x-0.32, body_y), 0.64, body_h, facecolor=color, edgecolor=color, alpha=0.8, zorder=3))
    coords = []
    for name in NAMES:
        node = pattern[name.lower()]
        x = node["idx"] - left
        coords.append((x, node["price"]))
    ax.plot([x for x, _ in coords], [y for _, y in coords], color="#5b63c8", linewidth=1.8, alpha=0.85, zorder=4)
    for name, (x, y) in zip(NAMES, coords):
        ax.scatter([x], [y], s=85, zorder=6, edgecolors="white", linewidths=0.8)
        offset = 18 if name in ("START", "S1", "S2", "S3", "S4") else -34
        if pattern["direction"] == "LONG":
            offset = -offset
        ax.annotate(f"{name}\n{fmt_price(y)}", (x, y), xytext=(0, offset), textcoords="offset points",
                    ha="center", va="center", fontsize=9, fontweight="bold",
                    bbox={"boxstyle": "round,pad=0.25", "fc": "white", "ec": "#777777", "alpha": 0.9})
    ax.set_title(f"NDS BTC M5 | Latest confirmed F1/F2 structure | {pattern['direction']}", fontsize=15, weight="bold")
    ax.set_xlabel("Closed 5-minute candles")
    ax.set_ylabel("BTC price")
    ax.grid(True, alpha=0.22)
    ax.margins(x=0.06, y=0.18)
    fig.tight_layout()
    out = os.path.join(CHART_DIR, f"BTC_M5_NDS_F1_F2_{int(time.time())}.png")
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
    rows = fetch_candles()
    print(f"BTC_M5_CLOSED_CANDLES={len(rows)}")
    pattern = detect(rows)
    if not pattern:
        send_text("NDS BTC M5 | ساختار کامل و تأییدشده دارای F1 و F2 در بازه بررسی پیدا نشد.")
        print("NO_COMPLETE_F1_F2_STRUCTURE")
        return
    path = draw_chart(pattern, rows)
    nodes = " | ".join(f"{n} {fmt_price(pattern[n.lower()]['price'])}" for n in NAMES)
    caption = (f"NDS BTC M5 | آخرین ساختار کامل {pattern['direction']}\n"
               f"{nodes}\n"
               f"Legs START→F1 / S2→F2 / S4→F3: {' / '.join(fmt_price(x) for x in pattern['legs'])}\n"
               f"اختلاف اندازه سه لگ: {pattern['leg_diff_pct']:.2f}% | تأیید: {pattern['confirmed_at'].isoformat()}")
    sent = send_photo(path, caption)
    print(f"STRUCTURE_FOUND direction={pattern['direction']} f1={pattern['f1']['price']} f2={pattern['f2']['price']} f3={pattern['f3']['price']} telegram_sent={sent}")


if __name__ == "__main__":
    main()
