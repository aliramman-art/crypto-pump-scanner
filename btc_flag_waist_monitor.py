#!/usr/bin/env python3
"""BTC flag-waist / descending-node monitor. Chart-only Telegram alerts."""
import os, json, time, io, logging
from datetime import datetime, timezone
import requests
import pandas as pd
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import FancyArrowPatch

# Binance public market-data mirror; avoids regional restrictions on api.binance.com.
BASE = "https://data-api.binance.vision/api/v3/klines"
SYMBOL = "BTCUSDT"
INTERVAL_FLAG = "30m"
INTERVAL_NODES = "1m"
STATE_FILE = "btc_flag_waist_state.json"
CHART_DIR = "btc_flag_charts"
LOOKBACK_FLAG = 600
LOOKBACK_1M = 2500
PIVOT_LEFT = 2
PIVOT_RIGHT = 2
LEG_RATIO_MIN = 0.86
LEG_RATIO_MAX = 1.14
MIN_LEG1_PCT = 0.0075  # First impulse must span at least 0.75% of BTC price.
MAX_FLAG_AGE_HOURS = 24  # Ignore stale patterns.
WAIST_TOUCH_TOL = 0.0015
TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("TELEGRAM_TOKEN")
TELEGRAM_CHAT = os.getenv("TELEGRAM_CHAT_ID") or os.getenv("TELEGRAM_CHAT")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

def _request_1m_rows(limit):
    """Fetch enough recent 1m candles, paging backwards when more than 1000 are needed."""
    rows = []
    end_time = None
    remaining = limit
    while remaining > 0:
        page_size = min(1000, remaining)
        params = {"symbol": SYMBOL, "interval": "1m", "limit": page_size}
        if end_time is not None:
            params["endTime"] = end_time
        response = requests.get(BASE, params=params, timeout=25)
        response.raise_for_status()
        page = response.json()
        if not page:
            break
        rows = page + rows
        remaining = limit - len(rows)
        end_time = int(page[0][0]) - 1
        if len(page) < page_size:
            break
        time.sleep(0.15)
    # De-duplicate page boundaries and retain chronological order.
    unique = {int(row[0]): row for row in rows}
    return [unique[k] for k in sorted(unique)][-limit:]


def _rows_to_frame(rows):
    cols = ["open_time","open","high","low","close","volume","close_time","qav","trades","tbbav","tbqav","ignore"]
    df = pd.DataFrame(rows, columns=cols)
    for col in ("open","high","low","close","volume"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df["open_time"] = pd.to_datetime(df["open_time"], unit="ms", utc=True)
    return df


def fetch_klines(interval, limit):
    if interval == "30m":
        # Build exact UTC 30m candles from Binance 1m data.
        minute_rows = _request_1m_rows(limit * 30 + 30)
        minute_df = _rows_to_frame(minute_rows)
        indexed = minute_df.set_index("open_time")
        candles = indexed.resample("30min", label="left", closed="left").agg({
            "open":"first", "high":"max", "low":"min", "close":"last", "volume":"sum"
        }).dropna(subset=["open","high","low","close"]).reset_index()
        # Keep only fully closed 30m buckets.
        now = pd.Timestamp.now(tz="UTC")
        candles = candles[candles.open_time + pd.Timedelta(minutes=30) <= now]
        return candles.tail(limit).reset_index(drop=True)

    rows = _request_1m_rows(limit + 1)
    df = _rows_to_frame(rows)
    # Exclude the currently-forming 1m candle to avoid repainting.
    return df.iloc[:-1].reset_index(drop=True)

def pivots(df, left=PIVOT_LEFT, right=PIVOT_RIGHT):
    out=[]
    for i in range(left, len(df)-right):
        lo=float(df.low.iloc[i]); hi=float(df.high.iloc[i])
        if lo <= float(df.low.iloc[i-left:i+right+1].min()):
            if lo < float(df.low.iloc[i-left:i].min()) and lo <= float(df.low.iloc[i+1:i+right+1].min()):
                out.append({"i":i,"kind":"L","price":lo,"time":df.open_time.iloc[i]})
        if hi >= float(df.high.iloc[i-left:i+right+1].max()):
            if hi > float(df.high.iloc[i-left:i].max()) and hi >= float(df.high.iloc[i+1:i+right+1].max()):
                out.append({"i":i,"kind":"H","price":hi,"time":df.open_time.iloc[i]})
    return sorted(out, key=lambda x:x["i"])

def find_latest_flag(df, active_id=None):
    """Find the newest valid flag and log near-miss candidates for diagnosis."""
    ps=pivots(df, 2, 2)
    found=[]
    candidates=[]
    cutoff = pd.Timestamp.now(tz="UTC") - pd.Timedelta(hours=MAX_FLAG_AGE_HOURS)

    # Examine every four-pivot alternating sequence, not only valid patterns.
    for j in range(len(ps)-3):
        a,b,c,d=ps[j:j+4]
        if not (a["kind"]==c["kind"] and b["kind"]==d["kind"] and a["kind"]!=b["kind"]):
            continue
        if not (a["i"] < b["i"] < c["i"] < d["i"]):
            continue

        if a["kind"]=="L":
            direction="BULL"
            leg1=b["price"]-a["price"]
            correction=b["price"]-c["price"]
            leg3=d["price"]-c["price"]
        else:
            direction="BEAR"
            leg1=a["price"]-b["price"]
            correction=c["price"]-b["price"]
            leg3=c["price"]-d["price"]

        leg1_pct=(leg1/a["price"]*100) if a["price"] else 0.0
        ratio=(leg3/leg1) if leg1>0 else 0.0
        age_hours=(pd.Timestamp.now(tz="UTC")-pd.Timestamp(d["time"])).total_seconds()/3600
        geometry_ok=leg1>0 and correction>0 and leg3>0
        size_ok=leg1_pct >= MIN_LEG1_PCT*100
        ratio_ok=LEG_RATIO_MIN <= ratio <= LEG_RATIO_MAX
        age_ok=pd.Timestamp(d["time"]) >= cutoff

        reasons=[]
        if not geometry_ok: reasons.append("invalid_leg_geometry")
        if not size_ok: reasons.append("too_small")
        if not ratio_ok: reasons.append("leg_ratio")
        if not age_ok: reasons.append("stale")

        item={"direction":direction,"A":a,"B":b,"C":c,"D":d,
              "waist":c["price"],
              "id":f'{direction}_{int(c["time"].timestamp())}_{int(d["time"].timestamp())}',
              "leg1_pct":leg1_pct,"ratio":ratio,"age_hours":age_hours,
              "geometry_ok":geometry_ok,"size_ok":size_ok,
              "ratio_ok":ratio_ok,"age_ok":age_ok,"reasons":reasons}
        candidates.append(item)
        # An already-active flag may be older than the new-flag freshness window.
        # Recover it only by exact ID and keep all geometric/size/ratio rules unchanged.
        if geometry_ok and size_ok and ratio_ok and (age_ok or item["id"] == active_id):
            found.append(item)

    # Diagnostics make it clear whether the bottleneck is size, symmetry, or age.
    geometric=[x for x in candidates if x["geometry_ok"]]
    logging.info(
        "Flag scan diagnostics: pivots=%d alternating_candidates=%d geometric=%d "
        "size_pass=%d ratio_pass=%d fresh=%d fully_valid=%d "
        "(min_leg1=%.3f%%, ratio=%.2f-%.2f, max_age=%dh)",
        len(ps),len(candidates),len(geometric),
        sum(x["size_ok"] for x in geometric),
        sum(x["ratio_ok"] for x in geometric),
        sum(x["age_ok"] for x in geometric),len(found),
        MIN_LEG1_PCT*100,LEG_RATIO_MIN,LEG_RATIO_MAX,MAX_FLAG_AGE_HOURS
    )
    for item in sorted(geometric,key=lambda x:x["D"]["time"],reverse=True)[:5]:
        logging.info(
            "Flag candidate %s D=%s leg1=%.3f%% ratio=%.3f age=%.1fh rejected=%s",
            item["direction"],item["D"]["time"].isoformat(),
            item["leg1_pct"],item["ratio"],item["age_hours"],
            ",".join(item["reasons"]) if item["reasons"] else "none"
        )

    return found[-1] if found else None

def load_state(path=STATE_FILE):
    try:
        with open(path,"r",encoding="utf-8") as f: return json.load(f)
    except Exception: return {"active":None,"sent":[]}

def save_state(s, path=STATE_FILE):
    # Pandas pivot timestamps must be converted before JSON persistence.
    def json_safe(value):
        if isinstance(value, dict):
            return {k: json_safe(v) for k, v in value.items()}
        if isinstance(value, list):
            return [json_safe(v) for v in value]
        if hasattr(value, "isoformat"):
            return value.isoformat()
        return value
    with open(path,"w",encoding="utf-8") as f:
        json.dump(json_safe(s),f,ensure_ascii=False,indent=2)

def send_photo(path):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT:
        logging.warning("Telegram credentials missing; chart generated but not sent.")
        return False
    url=f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendPhoto"
    with open(path,"rb") as photo:
        r=requests.post(url,data={"chat_id":TELEGRAM_CHAT},files={"photo":photo},timeout=30)
    r.raise_for_status()
    return True

def draw_chart(df, flag, nodes, stage, node1_time=None, flag_interval=INTERVAL_FLAG, node_interval=INTERVAL_NODES):
    os.makedirs(CHART_DIR,exist_ok=True)
    if stage in ("FLAG_FOUND","WAIST_HIT_NODE_1") and len(df):
        # Zoom tightly around A-D so the whole flag is large and readable.
        a_idx = int((df.open_time - pd.Timestamp(flag["A"]["time"])).abs().idxmin())
        d_idx = int((df.open_time - pd.Timestamp(flag["D"]["time"])).abs().idxmin())
        start = max(0, a_idx - 6)
        end = min(len(df), d_idx + 10)
        view = df.iloc[start:end].copy().reset_index(drop=True)
    else:
        view=df.tail(500 if stage.startswith("M1_") else 180).copy().reset_index(drop=True)
    fig,ax=plt.subplots(figsize=(16,8),dpi=150)
    width=0.62
    for i,row in view.iterrows():
        up=row.close>=row.open
        color="#16a34a" if up else "#dc2626"
        ax.vlines(i,row.low,row.high,color=color,linewidth=1)
        bottom=min(row.open,row.close); height=max(abs(row.close-row.open),0.01)
        ax.add_patch(plt.Rectangle((i-width/2,bottom),width,height,facecolor=color,edgecolor=color,linewidth=.5))
    def time_x(ts):
        return int((view.open_time - ts).abs().idxmin()) if len(view) else -1
    def mark(label,node,color):
        x=time_x(node["time"])
        if 0<=x<len(view):
            y=node["price"]
            ax.scatter([x],[y],s=180,color=color,zorder=6,edgecolors="white",linewidths=1)
            ax.annotate(label,(x,y),xytext=(0,13 if label!="1" else -22),textcoords="offset points",
                        ha="center",va="center",fontsize=20,fontweight="bold",color=color,
                        bbox=dict(boxstyle="round,pad=.22",fc="#111827",ec=color,alpha=.92))
    for k in ("A","B","C","D"):
        n=flag[k]; x=time_x(n["time"])
        if 0<=x<len(view):
            ax.scatter([x],[n["price"]],s=45,color="#64748b",zorder=4)
            ax.annotate(k,(x,n["price"]),xytext=(0,8),textcoords="offset points",ha="center",fontsize=14,fontweight="bold",color="#e2e8f0")
    n1={"time":node1_time if node1_time is not None else flag["C"]["time"],"price":flag["waist"]}
    mark("1",n1,"#f59e0b")
    for num,node in enumerate(nodes, start=2): mark(str(num),node,"#38bdf8")
    ax.axhline(flag["waist"],color="#f59e0b",linestyle="--",linewidth=1.1,alpha=.85)
    ax.set_title(f"BTCUSDT | {flag_interval} FLAG + {node_interval} NODES | {flag['direction']} | {stage}",color="white",fontsize=21,fontweight="bold")
    ax.set_facecolor("#0b1220"); fig.patch.set_facecolor("#0b1220")
    ax.tick_params(colors="#cbd5e1"); ax.grid(alpha=.14,color="#94a3b8")
    ax.set_ylabel("Price (USDT)",color="#cbd5e1")
    ticks=list(range(0,len(view),max(1,len(view)//8)))
    ax.set_xticks(ticks)
    ax.set_xticklabels([view.open_time.iloc[t].strftime("%m-%d %H:%M") for t in ticks],rotation=20,ha="right")
    for spine in ax.spines.values(): spine.set_color("#475569")
    fig.tight_layout()
    path=f"{CHART_DIR}/{flag['id']}_{stage}.png"
    fig.savefig(path,bbox_inches="tight",facecolor=fig.get_facecolor()); plt.close(fig)
    return path

def waist_touched(df, flag):
    after=df[df.open_time > flag["D"]["time"]]
    if after.empty: return False
    w=flag["waist"]
    if flag["direction"]=="BULL":
        return bool((after.low <= w*(1+WAIST_TOUCH_TOL)).any())
    return bool((after.high >= w*(1-WAIST_TOUCH_TOL)).any())

def newly_confirmed_nodes(df, flag, existing, hit_time):
    ps=pivots(df,1,1)
    after=[p for p in ps if p["time"] > hit_time]
    a_price=float(flag["A"]["price"])
    waist=float(flag["waist"])
    chosen=[]

    # Keep only nodes that satisfy the current hook rules. This also discards
    # stale node values saved by the previous, opposite-side rule.
    previous_price=waist
    previous_time=pd.Timestamp(hit_time)
    expected_kind="L" if flag["direction"]=="BULL" else "H"
    for node in existing:
        node_time=pd.Timestamp(node["time"])
        price=float(node["price"])
        if node_time <= previous_time or node.get("kind") != expected_kind:
            break
        if flag["direction"]=="BULL":
            valid=(a_price < price < previous_price)
        else:
            valid=(previous_price < price < a_price)
        if not valid:
            break
        chosen.append(node)
        previous_price=price
        previous_time=node_time

    # Node 1 is the waist (C). Bullish nodes 2/3 are successively lower lows
    # above A; bearish nodes 2/3 are successively higher highs below A.
    last_time=previous_time
    for p in after:
        p_time=pd.Timestamp(p["time"])
        if p_time <= last_time:
            continue
        if p["kind"] != expected_kind:
            continue
        price=float(p["price"])
        if flag["direction"]=="BULL":
            if not (a_price < price < previous_price):
                continue
        else:
            if not (previous_price < price < a_price):
                continue
        chosen.append(p)
        previous_price=price
        last_time=p_time
        if len(chosen)==2:
            break
    return chosen

def monitor_timeframe(flag_df, node_df, interval, state_path):
    """Run an independent flag/waist/node state machine for one timeframe."""
    state=load_state(state_path)
    active=state.get("active")
    flag=find_latest_flag(flag_df, active.get("id") if active else None)
    if not flag:
        logging.info("%s: no valid new flag and no recoverable active flag.", interval)
        return
    if not active or active.get("id")!=flag["id"]:
        state["active"]={"id":flag["id"],"direction":flag["direction"],
                         "nodes":[],"flag_alerted":False,"waist_alerted":False}
        active=state["active"]
        save_state(state,state_path)

    # Send the chart as soon as a valid flag is detected, without waiting
    # for the later waist retest. Persist the alert only after Telegram accepts it.
    if not active.get("flag_alerted",False):
        path=draw_chart(flag_df,flag,[],"FLAG_FOUND",
                        flag_interval=interval,node_interval=interval)
        if send_photo(path):
            active["flag_alerted"]=True
            state["active"]=active
            save_state(state,state_path)

    if not active.get("waist_alerted"):
        if waist_touched(flag_df,flag):
            hit_rows=flag_df[(flag_df.open_time > flag["D"]["time"]) &
                (flag_df.low <= flag["waist"]*(1+WAIST_TOUCH_TOL))] if flag["direction"]=="BULL" else flag_df[
                (flag_df.open_time > flag["D"]["time"]) &
                (flag_df.high >= flag["waist"]*(1-WAIST_TOUCH_TOL))]
            hit_time=hit_rows.open_time.iloc[0].isoformat() if not hit_rows.empty else datetime.now(timezone.utc).isoformat()
            path=draw_chart(flag_df,flag,[],"WAIST_HIT_NODE_1",
                            node1_time=pd.Timestamp(hit_time),
                            flag_interval=interval,node_interval=interval)
            if send_photo(path):
                active["waist_alerted"]=True
                active["waist_hit_time"]=hit_time
                state["active"]=active
                save_state(state,state_path)
        else:
            logging.info("%s: valid flag found; waiting for its own timeframe waist retest.",interval)
        return
    existing=active.get("nodes",[])
    hit_time=pd.Timestamp(active.get("waist_hit_time",flag["C"]["time"]))

    # Migrate any nodes saved under the old, opposite-side rule before comparing
    # counts; otherwise stale nodes could block delivery of the corrected hook.
    valid_existing=[]
    previous_price=float(flag["waist"])
    previous_time=hit_time
    expected_kind="L" if flag["direction"]=="BULL" else "H"
    a_price=float(flag["A"]["price"])
    for node in existing:
        node_time=pd.Timestamp(node["time"])
        price=float(node["price"])
        if node_time <= previous_time or node.get("kind") != expected_kind:
            break
        valid=(a_price < price < previous_price) if flag["direction"]=="BULL" else (previous_price < price < a_price)
        if not valid:
            break
        valid_existing.append(node)
        previous_price=price
        previous_time=node_time
    if len(valid_existing) != len(existing):
        existing=valid_existing
        active["nodes"]=existing
        state["active"]=active
        save_state(state,state_path)

    found=newly_confirmed_nodes(node_df,flag,existing,hit_time)
    if len(found)>len(existing):
        active["nodes"]=found
        stage=f"NODE_{len(found)+1}"
        path=draw_chart(node_df,flag,found,stage,
                        flag_interval=interval,node_interval=interval)
        if send_photo(path):
            state["active"]=active
            save_state(state,state_path)
    else:
        logging.info("%s: no new confirmed node.",interval)

def main():
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT:
        logging.warning("Telegram token/chat ID not configured; scanner will still run and render charts.")
    # Each timeframe gets its own flag detection, waist retest, nodes and state.
    f30=fetch_klines("30m",LOOKBACK_FLAG)
    f1=fetch_klines("1m",LOOKBACK_1M)
    logging.info("Starting independent 30m scan.")
    monitor_timeframe(f30,f30,"30m","btc_flag_waist_state_30m.json")
    logging.info("Starting independent 1m scan.")
    monitor_timeframe(f1,f1,"1m","btc_flag_waist_state_1m.json")

if __name__=="__main__":
    main()
