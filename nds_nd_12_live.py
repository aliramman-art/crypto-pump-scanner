#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""NDS ND1/ND2 live monitor: M5-only structure, entry and paper trade management."""
# Workflow validation update: Telegram credentials are read from Actions secrets.
import os, sqlite3, logging
from datetime import datetime, timezone
from pathlib import Path

import requests
import pandas as pd
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle

SYMBOL = "PF_XAUUSD"
API_BASE = f"https://futures.kraken.com/api/charts/v1/trade/{SYMBOL}"
HISTORY = 700
CHART_BARS = 150
LEFT = RIGHT = 1
DB = Path("nds_nd_12_live.sqlite3")
CHART_DIR = Path("nds_nd_12_live_charts")
CHART_DIR.mkdir(exist_ok=True)
TOKEN = os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("TELEGRAM_TOKEN", "")
CHAT = os.getenv("TELEGRAM_CHAT_ID") or os.getenv("TELEGRAM_CHAT", "")
logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger("NDS-ND-LIVE")
S = requests.Session()
S.headers["User-Agent"] = "NDS-ND-12-Live-M5/2.0"

def db_init():
    con = sqlite3.connect(DB)
    con.execute("""CREATE TABLE IF NOT EXISTS sent_signals(
        event_key TEXT PRIMARY KEY, direction TEXT, nd1_time TEXT, nd2_time TEXT,
        entry REAL, created_at TEXT)""")
    con.execute("""CREATE TABLE IF NOT EXISTS paper_trades(
        event_key TEXT PRIMARY KEY, direction TEXT NOT NULL, entry REAL NOT NULL,
        sl REAL NOT NULL, tp REAL NOT NULL, entry_time TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'OPEN', exit_price REAL, pnl_pct REAL,
        closed_at TEXT)""")
    con.execute("""CREATE TABLE IF NOT EXISTS market_price_state(
        symbol TEXT PRIMARY KEY, candle_time TEXT NOT NULL, price REAL NOT NULL)""")
    con.commit()
    return con

def fetch_candles(timeframe="5m"):
    if timeframe != "5m":
        raise ValueError("This monitor uses M5 candles only")
    bar_seconds = 300
    now = int(datetime.now(timezone.utc).timestamp())
    start = now - HISTORY * bar_seconds
    r = S.get(f"{API_BASE}/{timeframe}", params={"from": start, "to": now, "count": HISTORY}, timeout=30)
    r.raise_for_status()
    payload = r.json()
    rows = payload.get("candles", payload.get("data", []))
    data = []
    for x in rows:
        try:
            raw = int(x["time"])
            ts = raw // 1000 if raw > 10_000_000_000 else raw
            data.append({"time": pd.to_datetime(ts, unit="s", utc=True),
                         "open": float(x["open"]), "high": float(x["high"]),
                         "low": float(x["low"]), "close": float(x["close"])})
        except (KeyError, TypeError, ValueError):
            continue
    df = pd.DataFrame(data).drop_duplicates("time").sort_values("time").reset_index(drop=True)
    if df.empty:
        raise RuntimeError(f"Kraken returned no {timeframe} candles")
    now_ts = pd.Timestamp.now(tz="UTC")
    df = df[df["time"] + pd.Timedelta(seconds=bar_seconds) <= now_ts].reset_index(drop=True)
    if len(df) < 30:
        raise RuntimeError(f"Not enough closed {timeframe} candles: {len(df)}")
    return df.tail(HISTORY).reset_index(drop=True)

def find_pivots(df, side):
    """Find 1-left/1-right wick pivots, handling equal-price plateaus safely.

    For equal adjacent highs/lows, keep only the RIGHTMOST candle of the
    plateau. A pivot is accepted only when both neighboring candles are
    consecutive bars at the dataframe's normal interval.
    """
    if side not in ("H", "L"):
        raise ValueError(f"Unsupported pivot side: {side}")

    vals = df["high" if side == "H" else "low"].to_numpy(float)
    times = pd.to_datetime(df["time"], utc=True)
    out = []
    if len(vals) < LEFT + RIGHT + 1:
        return out

    # Infer the normal bar interval. Do not compare across missing candles.
    diffs = times.diff().dropna()
    positive_diffs = diffs[diffs > pd.Timedelta(0)]
    if positive_diffs.empty:
        log.warning("Pivot scan skipped: candle timestamps have no positive interval")
        return out
    expected_interval = positive_diffs.mode().iloc[0]

    for i in range(LEFT, len(vals)-RIGHT):
        left_times_ok = (times.iloc[i] - times.iloc[i-LEFT]) == expected_interval
        right_times_ok = (times.iloc[i+RIGHT] - times.iloc[i]) == expected_interval
        if not (left_times_ok and right_times_ok):
            continue

        left = vals[i-LEFT:i]
        right = vals[i+1:i+RIGHT+1]

        if side == "H":
            # >= on the left and > on the right selects the rightmost
            # candle of an equal-high plateau exactly once.
            ok = vals[i] >= max(left) and vals[i] > max(right)
        else:
            # <= on the left and < on the right selects the rightmost
            # candle of an equal-low plateau exactly once.
            ok = vals[i] <= min(left) and vals[i] < min(right)

        if ok:
            out.append({
                "idx": i,
                "confirm": i + RIGHT,
                "price": float(vals[i]),
                "time": df.loc[i, "time"]
            })
    return out

def trend_up(highs, lows, before_idx):
    h = [p for p in highs if p["confirm"] < before_idx]
    l = [p for p in lows if p["confirm"] < before_idx]
    return len(h) >= 2 and len(l) >= 2 and h[-1]["price"] > h[-2]["price"] and l[-1]["price"] > l[-2]["price"]

def trend_down(highs, lows, before_idx):
    h = [p for p in highs if p["confirm"] < before_idx]
    l = [p for p in lows if p["confirm"] < before_idx]
    return len(h) >= 2 and len(l) >= 2 and h[-1]["price"] < h[-2]["price"] and l[-1]["price"] < l[-2]["price"]

def build_open_structures(highs, lows):
    """Build non-overlapping 1-2-3 cycles.

    After point 3 completes a structure, the NEXT same-side pivot is
    reserved as point 1 of the next cycle. No pivot is reused.
    LOW cycle: point 2 < point 1, then point 3 < point 2.
    HIGH cycle: point 2 > point 1, then point 3 > point 2.
    """
    short_structures, long_structures = [], []

    # LOW structures: after a completed 1-2-3, the next LOW pivot is
    # the new point 1. Search forward for a lower point 2, then a lower point 3.
    p1 = None
    active = None
    for p in sorted(lows, key=lambda x: x["idx"]):
        if p1 is None:
            p1 = p
            continue
        if active is None:
            if p["price"] < p1["price"]:
                active = {"p1": p1, "p2": p, "p3": None}
                short_structures.append(active)
            continue
        if p["idx"] > active["p2"]["idx"] and p["price"] < active["p2"]["price"]:
            active["p3"] = p
            # The next LOW pivot, not point 2 or point 3 again, starts
            # the next independent structure as its point 1.
            p1 = None
            active = None

    # Preserve a new LOW cycle's first node even before node 2 appears.
    if active is None and p1 is not None:
        short_structures.append({"p1": p1, "p2": None, "p3": None})

    # HIGH structures: exact inverse, with the same non-overlapping cycle rule.
    p1 = None
    active = None
    for p in sorted(highs, key=lambda x: x["idx"]):
        if p1 is None:
            p1 = p
            continue
        if active is None:
            if p["price"] > p1["price"]:
                active = {"p1": p1, "p2": p, "p3": None}
                long_structures.append(active)
            continue
        if p["idx"] > active["p2"]["idx"] and p["price"] > active["p2"]["price"]:
            active["p3"] = p
            # The next HIGH pivot becomes point 1 of the next cycle.
            p1 = None
            active = None

    # Preserve a new HIGH cycle's first node even before node 2 appears.
    if active is None and p1 is not None:
        long_structures.append({"p1": p1, "p2": None, "p3": None})

    return short_structures, long_structures

def detect_nd(df, highs, lows):
    # Downtrend LONG uses pivot LOWs only; uptrend SHORT uses pivot HIGHs only.
    lows = [{**p, "price": float(df.iloc[p["idx"]]["low"])} for p in lows]
    highs = [{**p, "price": float(df.iloc[p["idx"]]["high"])} for p in highs]

    current_up = (len(highs) >= 2 and len(lows) >= 2
                  and highs[-1]["price"] > highs[-2]["price"]
                  and lows[-1]["price"] > lows[-2]["price"])
    current_down = (len(highs) >= 2 and len(lows) >= 2
                    and highs[-1]["price"] < highs[-2]["price"]
                    and lows[-1]["price"] < lows[-2]["price"])
    candidates = []

    if len(lows) >= 2:
        # Select the latest lower-low pivot formed in a confirmed downtrend.
        anchors = [p for i, p in enumerate(lows[1:], start=1)
                   if p["price"] < lows[i-1]["price"]
                   and trend_down(highs, lows, p["confirm"])]
        if anchors:
            anchor = anchors[-1]
            nd1 = None
            for p in lows:
                if p["idx"] <= anchor["idx"] or p["confirm"] >= len(df):
                    continue
                if p["price"] <= anchor["price"]:
                    anchor, nd1 = p, None
                elif nd1 is None:
                    nd1 = p
                elif p["price"] > nd1["price"]:
                    candidates.append({"direction": "LONG", "anchor": anchor, "nd1": nd1, "nd2": p})
                    break
                # Keep ND1 until a strictly higher pivot LOW forms.

    if len(highs) >= 2:
        # Exact inverse: latest higher-high pivot, then two successively lower HIGH pivots.
        anchors = [p for i, p in enumerate(highs[1:], start=1)
                   if p["price"] > highs[i-1]["price"]
                   and trend_up(highs, lows, p["confirm"])]
        if anchors:
            anchor = anchors[-1]
            nd1 = None
            for p in highs:
                if p["idx"] <= anchor["idx"] or p["confirm"] >= len(df):
                    continue
                if p["price"] >= anchor["price"]:
                    anchor, nd1 = p, None
                elif nd1 is None:
                    nd1 = p
                elif p["price"] < nd1["price"]:
                    candidates.append({"direction": "SHORT", "anchor": anchor, "nd1": nd1, "nd2": p})
                    break
                # Keep ND1 until a strictly lower pivot HIGH forms.

    if not candidates:
        return None
    candidates.sort(key=lambda x: (x["nd2"]["confirm"], x["nd2"]["idx"]))
    setup = candidates[-1]
    if setup["direction"] == "SHORT" and setup["nd2"]["price"] >= setup["nd1"]["price"]:
        return None
    if setup["direction"] == "LONG" and setup["nd2"]["price"] <= setup["nd1"]["price"]:
        return None
    return setup

def latest_open_target(structures, direction, entry, nd1):
    # TP must be the point 2 of an opposite-side 1-2 structure
    # located LEFT of the new ND1/ND2 sequence (earlier in time).
    # It must have been open when ND1 formed: a point 3 confirmed
    # before ND1 disqualifies it; a later point 3 does not erase the
    # historical target that existed to the left of the ND setup.
    if direction == "SHORT":
        eligible = [s for s in structures
                    if s.get("p2") is not None
                    and s["p2"]["idx"] < nd1["idx"]
                    and (s.get("p3") is None or s["p3"]["confirm"] > nd1["confirm"])
                    and float(s["p2"]["price"]) < float(entry)]
    else:
        eligible = [s for s in structures
                    if s.get("p2") is not None
                    and s["p2"]["idx"] < nd1["idx"]
                    and (s.get("p3") is None or s["p3"]["confirm"] > nd1["confirm"])
                    and float(s["p2"]["price"]) > float(entry)]
    return max(eligible, key=lambda s: s["p2"]["confirm"]) if eligible else None

def make_chart(df, highs, lows, setup, short_structures, long_structures, target=None):
    view_start = max(0, len(df)-CHART_BARS)
    view = df.iloc[view_start:].reset_index(drop=True)
    offset = view_start
    # High-resolution export so zooming does not turn candles and labels into mush.
    fig, ax = plt.subplots(figsize=(26, 16), dpi=180)
    width = 0.76
    for i, row in view.iterrows():
        up = row["close"] >= row["open"]
        color = "#15966b" if up else "#d94b4b"
        ax.vlines(i, row["low"], row["high"], color=color, linewidth=1.45, zorder=2)
        body_low = min(row["open"], row["close"])
        body_h = max(abs(row["close"]-row["open"]), (row["high"]-row["low"])*0.012, 0.01)
        ax.add_patch(Rectangle((i-width/2, body_low), width, body_h, facecolor=color, edgecolor=color, linewidth=.9, zorder=3))
    # Number HIGH and LOW pivots independently inside the visible chart window.
    # Each new higher high / lower low advances its own 1-2-3 cycle.
    # When node 3 forms, the completed cycle is consumed and ALL its labels
    # are hidden; the next qualifying pivot starts a fresh cycle at 1.
    chart_highs = [p for p in sorted(highs, key=lambda p: p["idx"])
                   if offset <= p["idx"] < offset + len(view)]
    numbered_highs = []
    last_high_price = None
    for p in chart_highs:
        px = float(p["price"])
        if last_high_price is None or px > last_high_price:
            numbered_highs.append(p)
            last_high_price = px

    open_nodes = len(numbered_highs) % 3
    if open_nodes:
        first = len(numbered_highs) - open_nodes
        for pos, p in enumerate(numbered_highs[first:], start=first):
            label = str(pos % 3 + 1)
            x = p["idx"] - offset
            ax.scatter([x], [p["price"]], s=125, marker="D", color="#16a34a",
                       edgecolors="white", linewidths=1.1, zorder=8)
            ax.annotate(label, (x, p["price"]), xytext=(0, 22),
                        textcoords="offset points", ha="center", va="bottom",
                        fontsize=19, fontweight="bold", color="#16a34a",
                        bbox={"boxstyle":"round,pad=.28","fc":"white","ec":"#16a34a","lw":1.5,"alpha":.98},
                        zorder=12)

    chart_lows = [p for p in sorted(lows, key=lambda p: p["idx"])
                  if offset <= p["idx"] < offset + len(view)]
    numbered_lows = []
    last_low_price = None
    for p in chart_lows:
        px = float(p["price"])
        if last_low_price is None or px < last_low_price:
            numbered_lows.append(p)
            last_low_price = px

    open_low_nodes = len(numbered_lows) % 3
    visible_lows = 0
    if open_low_nodes:
        first = len(numbered_lows) - open_low_nodes
        for pos, p in enumerate(numbered_lows[first:], start=first):
            label = str(pos % 3 + 1)
            x = p["idx"] - offset
            ax.scatter([x], [p["price"]], s=125, marker="D", color="#dc2626",
                       edgecolors="white", linewidths=1.1, zorder=8)
            ax.annotate(label, (x, p["price"]), xytext=(0, -22),
                        textcoords="offset points", ha="center", va="top",
                        fontsize=19, fontweight="bold", color="#dc2626",
                        bbox={"boxstyle":"round,pad=.28","fc":"white","ec":"#dc2626","lw":1.5,"alpha":.98},
                        zorder=12)
            visible_lows += 1

    log.info("HIGH numbering: chart_pivots=%s numbered=%s visible_open_cycle_nodes=%s",
             len(chart_highs), len(numbered_highs), open_nodes)
    log.info("LOW numbering: chart_pivots=%s numbered=%s visible_open_cycle_nodes=%s (lower lows advance 1-2-3; red numeric labels only)",
             len(chart_lows), len(numbered_lows), open_low_nodes)
    # Show ONLY the exact pre-ND1 open 1-2 structure selected as this setup's target.
    # Do not draw the latest unrelated structure as if it were the trade target.
    if target:
        target_label = "TARGET: NODE 2 LOW (SHORT)" if setup and setup["direction"] == "SHORT" else "TARGET: NODE 2 HIGH (LONG)"
        # Keep the target level, but do not add a second set of 1/2 labels.
        ax.axhline(target["p2"]["price"],color="#0f766e",linestyle=":",alpha=.8,linewidth=1.5)
        ax.text(0.01,0.985,target_label,transform=ax.transAxes,ha="left",va="top",
                fontsize=15,fontweight="bold",color="#0f766e",
                bbox={"boxstyle":"round,pad=.35","fc":"white","ec":"#0f766e","alpha":.95})
    elif setup:
        ax.text(0.01,0.985,"NO VALID OPEN 1-2 TARGET BEYOND ENTRY | NO TRADE",transform=ax.transAxes,
                ha="left",va="top",fontsize=15,fontweight="bold",color="#b42318",
                bbox={"boxstyle":"round,pad=.35","fc":"white","ec":"#b42318","alpha":.95})
    if setup:
        for label,key,color,marker,dy in (("ANCHOR","anchor","#6b7280","s",72),("ND1","nd1","#d97706","o",-22),("ND2","nd2","#dc2626","o",24)):
            p=setup[key]; x=p["idx"]-offset
            if 0 <= x < len(view):
                ax.scatter([x],[p["price"]],s=145,marker=marker,color=color,edgecolors="white",zorder=10)
                # Label at the exact pivot wick used by ND detection (LOW for LONG, HIGH for SHORT).
                y_label = p["price"]
                ax.annotate(label,(x,y_label),xytext=(0,dy//2),
                            textcoords="offset points",ha="center",fontsize=12,fontweight="bold",
                            color=color,bbox={"boxstyle":"round,pad=.18","fc":"white","ec":color,"lw":1.0,"alpha":.85},
                            arrowprops={"arrowstyle":"-","color":color,"lw":1.0})
        ax.axhline(setup["nd2"]["price"],color="#dc2626",linestyle="--",alpha=.45,linewidth=1)
    ax.set_title(f"NDS ND1 / ND2 LIVE | {SYMBOL} | M5 ONLY | PIVOT 1/1 | LAST {len(view)} CLOSED CANDLES",fontsize=19,fontweight="bold")
    ax.set_ylabel("Price"); ax.set_xlabel("UTC time")
    ticks=list(range(0,len(view),max(1,len(view)//12)))
    ax.set_xticks(ticks)
    ax.set_xticklabels([view.loc[i,"time"].strftime("%m-%d %H:%M") for i in ticks],rotation=35,ha="right")
    ax.grid(True,alpha=.18); ax.margins(x=.02); fig.tight_layout()
    path=CHART_DIR/"nds_nd_12_m5_only.png"
    fig.savefig(path,dpi=240,bbox_inches="tight",facecolor="white",pil_kwargs={"compress_level":1}); plt.close(fig)
    return path

def telegram_confirm_response(response, operation):
    response.raise_for_status()
    try:
        payload = response.json()
    except ValueError as exc:
        raise RuntimeError(f"Telegram {operation}: response was not valid JSON") from exc
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        description = payload.get("description", "unknown Telegram API error") if isinstance(payload, dict) else "invalid Telegram API response"
        error_code = payload.get("error_code") if isinstance(payload, dict) else None
        raise RuntimeError(f"Telegram {operation} rejected: error_code={error_code}, description={description}")
    result = payload.get("result") or {}
    message_id = result.get("message_id", "unknown")
    chat = result.get("chat") or {}
    log.info("Telegram %s delivered: message_id=%s chat_type=%s",
             operation, message_id, chat.get("type", "unknown"))
    return result

def tg_message(text):
    if not TOKEN or not CHAT:
        log.warning("Telegram secrets are not configured; report printed only.")
        print(text); return
    r = requests.post(f"https://api.telegram.org/bot{TOKEN}/sendMessage",
                      data={"chat_id": CHAT, "text": text, "parse_mode": "HTML"}, timeout=30)
    telegram_confirm_response(r, "sendMessage")

def tg_photo(path, caption):
    if not TOKEN or not CHAT:
        log.warning("Telegram secrets are not configured; chart not sent.")
        return
    # Keep the full-resolution chart artifact and send a Telegram-compatible JPEG copy.
    from PIL import Image
    from io import BytesIO
    image = Image.open(path).convert("RGB")
    image.thumbnail((6000, 3500), Image.Resampling.LANCZOS)
    photo = BytesIO()
    image.save(photo, format="JPEG", quality=92, optimize=True)
    photo.seek(0)
    r = requests.post(f"https://api.telegram.org/bot{TOKEN}/sendPhoto",
                      data={"chat_id": CHAT, "caption": caption[:1000]},
                      files={"photo": ("nds_nd_12_m5_only.jpg", photo, "image/jpeg")},
                      timeout=45)
    telegram_confirm_response(r, "sendPhoto")

def price(x): return f"{float(x):,.2f}"

def trade_pnl_pct(direction, entry, mark):
    return ((entry - mark) / entry * 100.0) if direction == "SHORT" else ((mark - entry) / entry * 100.0)

def stable_market_price(con, candles):
    """Use only a newly completed trade candle; freeze the mark if candle time stalls."""
    latest = candles.iloc[-1]
    candle_time = latest["time"].isoformat()
    latest_price = float(latest["close"])
    row = con.execute("SELECT candle_time,price FROM market_price_state WHERE symbol=?",
                      (SYMBOL,)).fetchone()
    if row is None:
        con.execute("INSERT INTO market_price_state(symbol,candle_time,price) VALUES(?,?,?)",
                    (SYMBOL,candle_time,latest_price))
        con.commit()
        return latest_price
    saved_time, saved_price = row
    if pd.Timestamp(candle_time) > pd.Timestamp(saved_time):
        con.execute("UPDATE market_price_state SET candle_time=?,price=? WHERE symbol=?",
                    (candle_time,latest_price,SYMBOL))
        con.commit()
        return latest_price
    # Same or older candle: do not let revised/stale API values move open PnL.
    return float(saved_price)

def risk_reward_pcts(direction, entry, sl, tp):
    if direction == "SHORT":
        return (sl - entry) / entry * 100.0, (entry - tp) / entry * 100.0
    return (entry - sl) / entry * 100.0, (tp - entry) / entry * 100.0

def update_paper_trades(con, df):
    """Manage positions only from completed M5 candles.

    SHORT stops when an M5 close is above ND1 (stored as sl).
    LONG stops when an M5 close is below ND1.
    A wick through ND1 is not a stop. TP remains a touch-based target.
    If stop and target are both touched in one M5 candle, stop takes priority.
    """
    rows = con.execute("SELECT event_key,direction,entry,sl,tp,entry_time FROM paper_trades WHERE status='OPEN'").fetchall()
    for key, direction, entry, sl, tp, entry_time in rows:
        after = df[df["time"] > pd.Timestamp(entry_time)]
        for _, candle in after.iterrows():
            hit_sl = candle["close"] > sl if direction == "SHORT" else candle["close"] < sl
            hit_tp = candle["low"] <= tp if direction == "SHORT" else candle["high"] >= tp
            if hit_sl or hit_tp:
                # Close a stop at the actual M5 close beyond ND1; TP exits at its level.
                exit_price = float(candle["close"]) if hit_sl else float(tp)
                pnl = trade_pnl_pct(direction, float(entry), exit_price)
                con.execute("""UPDATE paper_trades SET status=?,exit_price=?,pnl_pct=?,closed_at=?
                               WHERE event_key=?""",
                            ("LOSS" if hit_sl else "WIN", exit_price, pnl,
                             candle["time"].isoformat(), key))
                log.info("PAPER TRADE CLOSED by M5 %s: %s close=%s exit=%s pnl=%+.2f%%",
                         "ND1 CLOSE STOP" if hit_sl else "TP", key,
                         price(candle["close"]), price(exit_price), pnl)
                break
    con.commit()

def close_open_trades_for_replacement(con, new_direction, exit_price, exit_time, new_key):
    """Close every older paper position when a distinct ND2 signal activates, even if its new TP is invalid."""
    rows = con.execute(
        "SELECT event_key,direction,entry FROM paper_trades WHERE status='OPEN' AND event_key<>?",
        (new_key,)
    ).fetchall()
    for old_key, old_direction, old_entry in rows:
        pnl = trade_pnl_pct(old_direction, float(old_entry), float(exit_price))
        con.execute("""UPDATE paper_trades
                       SET status='REPLACED',exit_price=?,pnl_pct=?,closed_at=?
                       WHERE event_key=? AND status='OPEN'""",
                    (float(exit_price), pnl, exit_time, old_key))
        log.info("PAPER TRADE REPLACED by new %s ND setup: old=%s exit=%s pnl=%+.2f%%",
                 new_direction, old_key, price(exit_price), pnl)
    con.commit()

def performance_summary(con, last_price):
    total = con.execute("SELECT COUNT(*) FROM paper_trades").fetchone()[0]
    closed = con.execute("SELECT COUNT(*) FROM paper_trades WHERE status IN ('WIN','LOSS','REPLACED')").fetchone()[0]
    wins = con.execute("SELECT COUNT(*) FROM paper_trades WHERE status='WIN'").fetchone()[0]
    win_rate = (wins / closed * 100.0) if closed else 0.0
    active = con.execute("""SELECT direction,entry,sl,tp FROM paper_trades
                            WHERE status='OPEN' ORDER BY entry_time DESC LIMIT 1""").fetchone()
    current_pnl = trade_pnl_pct(active[0], active[1], last_price) if active else None
    return total, closed, win_rate, active, current_pnl

def main():
    con=db_init()
    try:
        # The complete strategy uses completed M5 candles only.
        structure_df=fetch_candles("5m")
        highs,lows=find_pivots(structure_df,"H"),find_pivots(structure_df,"L")
        short_structures,long_structures=build_open_structures(highs,lows)
        setup=detect_nd(structure_df,highs,lows)
        last=stable_market_price(con,structure_df)
        signal=None
        target=None
        entry_waiting=False
        if setup:
            structures=short_structures if setup["direction"]=="SHORT" else long_structures
            confirm_bar=structure_df.iloc[setup["nd2"]["confirm"]]
            confirm_close=confirm_bar["time"]+pd.Timedelta(minutes=5)
            entry_candidates=structure_df[structure_df["time"]>=confirm_close]
            if not entry_candidates.empty:
                # Enter at the OPEN of the first M5 candle beginning at/after ND2 confirmation.
                # Do not wait for a later breakout or apply an extra ND2 freshness gate.
                entry_bar=entry_candidates.iloc[0]
                entry=float(entry_bar["open"])
                entry_time=entry_bar["time"].isoformat()
                target=latest_open_target(structures,setup["direction"],entry,setup["nd1"])
                sl=float(setup["nd1"]["price"])
                tp=float(target["p2"]["price"]) if target else None
                key=f"M5|{setup['direction']}|{setup['nd1']['time'].isoformat()}|{setup['nd2']['time'].isoformat()}"
                row=con.execute("SELECT 1 FROM sent_signals WHERE event_key=?",(key,)).fetchone()
                valid=tp is not None and ((sl>entry and tp<entry) if setup["direction"]=="SHORT" else (sl<entry and tp>entry))
                if not row:
                    # ND2 activation itself replaces the old position. This is deliberately
                    # independent of new-trade SL/TP validity.
                    close_open_trades_for_replacement(
                        con, setup["direction"], entry, entry_time, key
                    )
                    # Persist the activation even when its target geometry is invalid,
                    # so later 3-minute scans cannot close another trade for this same ND2.
                    con.execute("INSERT OR IGNORE INTO sent_signals VALUES(?,?,?,?,?,?)",
                                (key,setup["direction"],setup["nd1"]["time"].isoformat(),setup["nd2"]["time"].isoformat(),entry,datetime.now(timezone.utc).isoformat()))
                    if valid:
                        signal=(key,entry,sl,tp)
                        con.execute("""INSERT OR IGNORE INTO paper_trades
                                       (event_key,direction,entry,sl,tp,entry_time,status)
                                       VALUES(?,?,?,?,?,?,'OPEN')""",(key,setup["direction"],entry,sl,tp,entry_time))
                        log.info("PAPER ENTRY OPENED immediately after new ND2: %s entry=%s SL=%s TP=%s (latest open opposite-side node 2)",
                                 setup["direction"],price(entry),price(sl),price(tp))
                    else:
                        log.warning("OLD PAPER TRADE CLOSED on new ND2 activation; NEW TRADE SKIPPED: direction=%s entry=%s SL=%s TP=%s target_found=%s",
                                    setup["direction"],price(entry),price(sl),price(tp) if tp is not None else "NONE",bool(target))
                    con.commit()
                else:
                    log.info("ND2 setup already processed; replacement/entry skipped: %s",key)
            else:
                entry_waiting=True
                log.info("ND2 confirmed; waiting for first M5 candle at/after %s",confirm_close.isoformat())
        update_paper_trades(con,structure_df)
        total_trades,closed_trades,win_rate,active_trade,current_pnl=performance_summary(con,last)
        chart=make_chart(structure_df,highs,lows,setup,short_structures,long_structures,target)
        if active_trade:
            side,entry,sl,tp=active_trade
            sl_pct,tp_pct=risk_reward_pcts(side,entry,sl,tp)
            report=(f"📊 <b>NDS PERFORMANCE | {SYMBOL} | M5 ONLY</b>\n"
                    f"🔹 جهت: <b>{'LONG 🟢' if side=='LONG' else 'SHORT 🔴'}</b>\n"
                    f"🛑 حد ضرر: {price(sl)} ({sl_pct:.2f}%)\n"
                    f"🎯 حد سود: {price(tp)} ({tp_pct:.2f}%)\n"
                    f"📍 نقطه ورود M5: {price(entry)}\n"
                    f"💹 سود/زیان فعلی: <b>{current_pnl:+.2f}%</b>\n"
                    f"🔢 تعداد معاملات: {total_trades} (بسته‌شده: {closed_trades})\n"
                    f"🏆 وین‌ریت: <b>{win_rate:.1f}%</b>")
        elif setup and target:
            side=setup["direction"]
            report=(f"📊 <b>NDS SETUP | {SYMBOL} | M5 ONLY</b>\n"
                    f"🔹 جهت: <b>{'LONG 🟢' if side=='LONG' else 'SHORT 🔴'}</b>\n"
                    f"🛑 حد ضرر: {price(setup['nd1']['price'])}\n"
                    f"🎯 حد سود: {price(target['p2']['price'])}\n"
                    f"📍 ورود: اولین کندل M5 پس از تأیید ND2\n"
                    f"💹 سود/زیان فعلی: بدون معامله باز\n"
                    f"🔢 تعداد معاملات: {total_trades}\n"
                    f"🏆 وین‌ریت: <b>{win_rate:.1f}%</b>")
            if entry_waiting:
                report+="\n⏳ در انتظار اولین کندل M5 پس از تأیید ND2."
        else:
            report=(f"📊 <b>NDS PERFORMANCE | {SYMBOL} | M5 ONLY</b>\n"
                    f"وضعیت: <b>بدون معامله باز</b>\n"
                    f"💹 سود/زیان فعلی: --\n"
                    f"🔢 تعداد معاملات: {total_trades} (بسته‌شده: {closed_trades})\n"
                    f"🏆 وین‌ریت: <b>{win_rate:.1f}%</b>")
            if setup and not target:
                report+="\n🚫 ستاپ رد شد: نود ۲ باز و معتبر در سمت هدف قیمت ورود پیدا نشد."
            else:
                report+=f"\nآخرین قیمت M5: {price(last)}"
        if signal:
            report+="\n\n🚨 <b>سیگنال کاغذی جدید ثبت شد</b>"
        print("\n"+report.replace("<b>","").replace("</b>",""),flush=True)
        try:
            tg_message(report)
        except Exception as exc:
            log.exception("Telegram report delivery failed: %s", exc)
        try:
            tg_photo(chart, f"NDS ND1/ND2 | M5 only | {SYMBOL}")
        except Exception as exc:
            log.exception("Telegram chart delivery failed: %s", exc)
        log.info("Scan complete: M5 candles=%s highs=%s lows=%s new_signal=%s",
                 len(structure_df),len(highs),len(lows),bool(signal))
    finally:
        con.close()

if __name__=="__main__":
    main()
