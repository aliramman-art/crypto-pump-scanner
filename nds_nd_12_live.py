#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""NDS ND1/ND2 live monitor: M1, 1/1 wick pivots, Telegram chart, paper signals only."""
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
API = f"https://futures.kraken.com/api/charts/v1/trade/{SYMBOL}/1m"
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
S.headers["User-Agent"] = "NDS-ND-12-Live-M1/1.0"

def db_init():
    con = sqlite3.connect(DB)
    con.execute("""CREATE TABLE IF NOT EXISTS sent_signals(
        event_key TEXT PRIMARY KEY, direction TEXT, nd1_time TEXT, nd2_time TEXT,
        entry REAL, created_at TEXT)""")
    con.commit()
    return con

def fetch_candles():
    now = int(datetime.now(timezone.utc).timestamp())
    start = now - HISTORY * 60
    r = S.get(API, params={"from": start, "to": now, "count": HISTORY}, timeout=30)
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
        raise RuntimeError("Kraken returned no M1 candles")
    now_ts = pd.Timestamp.now(tz="UTC")
    df = df[df["time"] + pd.Timedelta(minutes=1) <= now_ts].reset_index(drop=True)
    if len(df) < 30:
        raise RuntimeError(f"Not enough closed M1 candles: {len(df)}")
    return df.tail(HISTORY).reset_index(drop=True)

def find_pivots(df, side):
    vals = df["high" if side == "H" else "low"].to_numpy(float)
    out = []
    for i in range(LEFT, len(vals)-RIGHT):
        left = vals[i-LEFT:i]
        right = vals[i+1:i+RIGHT+1]
        # Strict 1-left/1-right wick pivot: H must exceed BOTH adjacent highs; L must be below BOTH adjacent lows.
        ok = (vals[i] > max(left) and vals[i] > max(right)) if side == "H" else (vals[i] < min(left) and vals[i] < min(right))
        if ok:
            out.append({"idx": i, "confirm": i+RIGHT, "price": float(vals[i]), "time": df.loc[i, "time"]})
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
    """Point-1/point-2 target structures, kept open until a later point-3 pivot."""
    short_structures, long_structures = [], []
    for p in lows:
        # In an uptrend, a low pivot followed by a lower low is an open 1-2.
        prior_l = [x for x in lows if x["confirm"] < p["confirm"]]
        if len(prior_l) >= 1 and trend_up(highs, lows, prior_l[-1]["confirm"]):
            p1 = prior_l[-1]
            if p["price"] < p1["price"]:
                short_structures.append({"p1": p1, "p2": p, "p3": None})
        for st in short_structures:
            if st["p3"] is None and p["idx"] > st["p2"]["idx"] and p["price"] < st["p2"]["price"]:
                st["p3"] = p
    for p in highs:
        prior_h = [x for x in highs if x["confirm"] < p["confirm"]]
        if len(prior_h) >= 1 and trend_down(highs, lows, prior_h[-1]["confirm"]):
            p1 = prior_h[-1]
            if p["price"] > p1["price"]:
                long_structures.append({"p1": p1, "p2": p, "p3": None})
        for st in long_structures:
            if st["p3"] is None and p["idx"] > st["p2"]["idx"] and p["price"] > st["p2"]["price"]:
                st["p3"] = p
    return short_structures, long_structures

def detect_nd(df, highs, lows):
    candidates = []

    # Only detect SHORT ND while the latest confirmed structure is HH + HL.
    # Only detect LONG ND while the latest confirmed structure is LL + LH.
    current_up = (len(highs) >= 2 and len(lows) >= 2
                  and highs[-1]["price"] > highs[-2]["price"]
                  and lows[-1]["price"] > lows[-2]["price"])
    current_down = (len(highs) >= 2 and len(lows) >= 2
                    and highs[-1]["price"] < highs[-2]["price"]
                    and lows[-1]["price"] < lows[-2]["price"])

    # Uptrend SHORT: each possible anchor must be a confirmed trend high.
    # ND1 is below its anchor; ND2 is strictly below ND1.
    if current_up:
        for anchor in highs:
            if not trend_up(highs, lows, anchor["confirm"]):
                continue
            nd1 = None
            later = [p for p in highs
                     if p["idx"] > anchor["idx"] and p["confirm"] < len(df)]
            for p in later:
                if p["price"] >= anchor["price"]:
                    nd1 = None
                elif nd1 is None:
                    nd1 = p
                elif p["price"] < nd1["price"]:
                    candidates.append({"direction": "SHORT", "anchor": anchor,
                                       "nd1": nd1, "nd2": p})
                    nd1 = None
                # A higher pivot below the anchor is not ND2.
                # Keep the original ND1 until a strictly lower ND2 appears.

    # Downtrend LONG: exact inverse. ND1 above its anchor; ND2 above ND1.
    if current_down:
        for anchor in lows:
            if not trend_down(highs, lows, anchor["confirm"]):
                continue
            nd1 = None
            later = [p for p in lows
                     if p["idx"] > anchor["idx"] and p["confirm"] < len(df)]
            for p in later:
                if p["price"] <= anchor["price"]:
                    nd1 = None
                elif nd1 is None:
                    nd1 = p
                elif p["price"] > nd1["price"]:
                    candidates.append({"direction": "LONG", "anchor": anchor,
                                       "nd1": nd1, "nd2": p})
                    nd1 = None
                # A lower pivot above the anchor is not ND2.
                # Keep the original ND1 until a strictly higher ND2 appears.

    if not candidates:
        return None
    candidates.sort(key=lambda x: (x["nd2"]["confirm"], x["nd2"]["idx"]))
    setup = candidates[-1]

    # Hard validation: reject any inverted ND pair before charting or signaling.
    if setup["direction"] == "SHORT" and setup["nd2"]["price"] >= setup["nd1"]["price"]:
        return None
    if setup["direction"] == "LONG" and setup["nd2"]["price"] <= setup["nd1"]["price"]:
        return None
    return setup

def latest_open_target(structures, nd1_confirm, nd2_confirm):
    # The target 1-2 must already exist before ND1 and remain open through ND2.
    # A later point-3 confirmation invalidates it, even if it happens after ND1.
    eligible = [s for s in structures
                if s["p2"]["confirm"] < nd1_confirm
                and (s["p3"] is None or s["p3"]["confirm"] > nd2_confirm)]
    return max(eligible, key=lambda s: s["p2"]["confirm"]) if eligible else None

def make_chart(df, highs, lows, setup, short_structures, long_structures, target=None):
    view_start = max(0, len(df)-CHART_BARS)
    view = df.iloc[view_start:].reset_index(drop=True)
    offset = view_start
    # High-resolution export so zooming does not turn candles and labels into mush.
    fig, ax = plt.subplots(figsize=(24, 14), dpi=220)
    width = 0.62
    for i, row in view.iterrows():
        up = row["close"] >= row["open"]
        color = "#15966b" if up else "#d94b4b"
        ax.vlines(i, row["low"], row["high"], color=color, linewidth=1.0, zorder=2)
        body_low = min(row["open"], row["close"])
        body_h = max(abs(row["close"]-row["open"]), (row["high"]-row["low"])*0.012, 0.01)
        ax.add_patch(Rectangle((i-width/2, body_low), width, body_h, facecolor=color, edgecolor=color, linewidth=.7, zorder=3))
    # Plot latest confirmed swing nodes in the visible 150-bar window.
    for side, pivs in (("H", highs), ("L", lows)):
        for p in pivs:
            x = p["idx"]-offset
            if 0 <= x < len(view):
                y = p["price"]
                c = "#b42318" if side == "H" else "#087f5b"
                ax.scatter([x],[y],s=28,color=c,zorder=5)
                ax.annotate(side,(x,y),xytext=(0,8 if side=="H" else -10),
                            textcoords="offset points",ha="center",fontsize=9,color=c,fontweight="bold",
                            bbox={"boxstyle":"round,pad=.12","fc":"white","ec":"none","alpha":.72})
    # Show ONLY the exact pre-ND1 open 1-2 structure selected as this setup's target.
    # Do not draw the latest unrelated structure as if it were the trade target.
    if target:
        target_label = "TARGET: NODE 2 LOW (SHORT)" if setup and setup["direction"] == "SHORT" else "TARGET: NODE 2 HIGH (LONG)"
        for name,key,dy in (("1","p1",30),("2","p2",-34)):
            p=target[key]; x=p["idx"]-offset
            if 0 <= x < len(view):
                ax.scatter([x],[p["price"]],s=155,marker="D",color="#0f766e",edgecolors="white",zorder=9)
                ax.annotate(name,(x,p["price"]),xytext=(7,dy//2),
                            textcoords="offset points",fontsize=12,fontweight="bold",color="#0f766e",
                            bbox={"boxstyle":"round,pad=.18","fc":"white","ec":"#0f766e","alpha":.82})
        ax.axhline(target["p2"]["price"],color="#0f766e",linestyle=":",alpha=.8,linewidth=1.5)
        ax.text(0.01,0.985,target_label,transform=ax.transAxes,ha="left",va="top",
                fontsize=15,fontweight="bold",color="#0f766e",
                bbox={"boxstyle":"round,pad=.35","fc":"white","ec":"#0f766e","alpha":.95})
    elif setup:
        ax.text(0.01,0.985,"NO VALID PRE-ND1 TARGET | NO TRADE",transform=ax.transAxes,
                ha="left",va="top",fontsize=15,fontweight="bold",color="#b42318",
                bbox={"boxstyle":"round,pad=.35","fc":"white","ec":"#b42318","alpha":.95})
    if setup:
        for label,key,color,marker,dy in (("ANCHOR","anchor","#6b7280","s",22),("ND1","nd1","#d97706","o",-22),("ND2","nd2","#dc2626","o",24)):
            p=setup[key]; x=p["idx"]-offset
            if 0 <= x < len(view):
                ax.scatter([x],[p["price"]],s=145,marker=marker,color=color,edgecolors="white",zorder=10)
                # Anchor ND labels to the exact wick extreme of their pivot candle.
                y_label = float(df.iloc[p["idx"]]["high"] if setup["direction"] == "SHORT"
                                else df.iloc[p["idx"]]["low"]) if label in ("ND1", "ND2") else p["price"]
                ax.annotate(label,(x,y_label),xytext=(0,dy//2),
                            textcoords="offset points",ha="center",fontsize=12,fontweight="bold",
                            color=color,bbox={"boxstyle":"round,pad=.18","fc":"white","ec":color,"lw":1.0,"alpha":.85},
                            arrowprops={"arrowstyle":"-","color":color,"lw":1.0})
        ax.axhline(setup["nd2"]["price"],color="#dc2626",linestyle="--",alpha=.45,linewidth=1)
    ax.set_title(f"NDS ND1 / ND2 LIVE | {SYMBOL} | M1 | PIVOT 1/1 | LAST {len(view)} CLOSED CANDLES",fontsize=19,fontweight="bold")
    ax.set_ylabel("Price"); ax.set_xlabel("UTC time")
    ticks=list(range(0,len(view),max(1,len(view)//12)))
    ax.set_xticks(ticks)
    ax.set_xticklabels([view.loc[i,"time"].strftime("%m-%d %H:%M") for i in ticks],rotation=35,ha="right")
    ax.grid(True,alpha=.18); ax.margins(x=.02); fig.tight_layout()
    path=CHART_DIR/"nds_nd_12_m1_live.png"
    fig.savefig(path,dpi=320,bbox_inches="tight",facecolor="white",pil_kwargs={"compress_level":1}); plt.close(fig)
    return path

def tg_message(text):
    if not TOKEN or not CHAT:
        log.warning("Telegram secrets are not configured; report printed only.")
        print(text); return
    r=requests.post(f"https://api.telegram.org/bot{TOKEN}/sendMessage",
                    data={"chat_id":CHAT,"text":text,"parse_mode":"HTML"},timeout=30)
    r.raise_for_status()

def tg_photo(path, caption):
    if not TOKEN or not CHAT: return
    # Telegram rejects photos when width + height exceeds 10000 pixels.
    # Keep the full-resolution PNG for the GitHub artifact, and send a resized JPEG copy.
    from PIL import Image
    from io import BytesIO
    image = Image.open(path).convert("RGB")
    image.thumbnail((6000, 3500), Image.Resampling.LANCZOS)
    photo = BytesIO()
    image.save(photo, format="JPEG", quality=92, optimize=True)
    photo.seek(0)
    r = requests.post(f"https://api.telegram.org/bot{TOKEN}/sendPhoto",
                      data={"chat_id": CHAT, "caption": caption[:1000]},
                      files={"photo": ("nds_nd_12_m1_live.jpg", photo, "image/jpeg")},
                      timeout=45)
    if not r.ok:
        log.error("Telegram sendPhoto rejected the chart: %s", r.text)
    r.raise_for_status()

def price(x): return f"{float(x):,.2f}"

def main():
    con=db_init()
    try:
        df=fetch_candles()
        highs,lows=find_pivots(df,"H"),find_pivots(df,"L")
        short_structures,long_structures=build_open_structures(highs,lows)
        setup=detect_nd(df,highs,lows)
        last=float(df.iloc[-1]["close"])
        signal=None
        target=None
        if setup:
            structures=short_structures if setup["direction"]=="SHORT" else long_structures
            target=latest_open_target(structures,setup["nd1"]["confirm"],setup["nd2"]["confirm"])
            entry=float(df.iloc[setup["nd2"]["confirm"]]["close"])
            sl=float(setup["nd1"]["price"])
            tp=float(target["p2"]["price"]) if target else None
            key=f"{setup['direction']}|{setup['nd1']['time'].isoformat()}|{setup['nd2']['time'].isoformat()}"
            row=con.execute("SELECT 1 FROM sent_signals WHERE event_key=?",(key,)).fetchone()
            fresh = (len(df) - 1 - setup["nd2"]["confirm"]) <= 3
            if not row and fresh:
                valid=tp is not None and ((sl>entry and tp<entry) if setup["direction"]=="SHORT" else (sl<entry and tp>entry))
                if valid:
                    signal=(key,entry,sl,tp)
                    con.execute("INSERT OR IGNORE INTO sent_signals VALUES(?,?,?,?,?,?)",
                                (key,setup["direction"],setup["nd1"]["time"].isoformat(),setup["nd2"]["time"].isoformat(),entry,datetime.now(timezone.utc).isoformat()))
                    con.commit()
        chart=make_chart(df,highs,lows,setup,short_structures,long_structures,target)
        if setup:
            side=setup["direction"]
            if target:
                target_kind = "NODE 2 LOW (1-2 OPEN)" if side == "SHORT" else "NODE 2 HIGH (1-2 OPEN)"
                report=(f"📊 <b>NDS ND1/ND2 | {SYMBOL} | M1</b>\\n"
                        f"Direction: <b>{side}</b>\\n"
                        f"Anchor: {price(setup['anchor']['price'])}\\n"
                        f"ND1: {price(setup['nd1']['price'])} | {setup['nd1']['time']}\\n"
                        f"ND2: {price(setup['nd2']['price'])} | {setup['nd2']['time']}\\n"
                        f"Entry (ND2 confirm close): {price(df.iloc[setup['nd2']['confirm']]['close'])}\\n"
                        f"SL (exact ND1): {price(setup['nd1']['price'])}\\n"
                        f"TP ({target_kind}): {price(target['p2']['price'])}\\n"
                        f"Last: {price(last)}\\n"
                        f"Pivot: wick high/low, 1 left + 1 right")
            else:
                report=(f"📊 <b>NDS ND1/ND2 | {SYMBOL} | M1</b>\\n"
                        f"Direction candidate: <b>{side}</b>\\n"
                        f"Anchor: {price(setup['anchor']['price'])}\\n"
                        f"ND1: {price(setup['nd1']['price'])} | {setup['nd1']['time']}\\n"
                        f"ND2: {price(setup['nd2']['price'])} | {setup['nd2']['time']}\\n"
                        f"🚫 <b>NO TRADE: NO VALID PRE-ND1 OPEN 1-2 TARGET</b>\\n"
                        f"Required target: {'NODE 2 LOW for SHORT' if side == 'SHORT' else 'NODE 2 HIGH for LONG'}\\n"
                        f"Last: {price(last)}\\n"
                        f"Pivot: wick high/low, 1 left + 1 right")
        else:
            report=(f"📊 <b>NDS ND1/ND2 MONITOR | {SYMBOL} | M1</b>\n"
                    f"No confirmed ND2 setup at this scan.\nLast closed M1: {price(last)}\n"
                    f"Confirmed highs: {len(highs)} | lows: {len(lows)}\n"
                    f"Pivot: wick high/low, 1 left + 1 right")
        if signal:
            _,entry,sl,tp=signal
            report += (f"\n\n🚨 <b>NEW PAPER SIGNAL: {setup['direction']}</b>\n"
                       f"Entry: {price(entry)} | SL: {price(sl)} | TP: {price(tp)}\n"
                       f"Signal only; no live orders.")
        print("\n" + report.replace("<b>","").replace("</b>",""), flush=True)
        try:
            tg_message(report)
            tg_photo(chart,f"NDS ND1/ND2 M1 | {SYMBOL} | 1/1 wick pivots | 1-2 + ND nodes")
        except Exception as exc:
            log.exception("Telegram delivery failed; scan and chart generation remain successful: %s", exc)
        log.info("Scan complete: candles=%s highs=%s lows=%s new_signal=%s",len(df),len(highs),len(lows),bool(signal))
    finally:
        con.close()

if __name__=="__main__":
    main()
