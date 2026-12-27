#!/usr/bin/env python3
"""Exploratory BTCUSDT M15 cycle scanner based on the uploaded cycle diagram."""
import os, json, hashlib, logging
from datetime import datetime, timezone
import requests
import pandas as pd
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle

API="https://data-api.binance.vision/api/v3/klines"
SYMBOL="BTCUSDT"; INTERVAL="15m"; LIMIT=1000
LEFT=2; RIGHT=2
OUT="btc_m15_cycle_charts"; STATE="btc_m15_cycle_state.json"
TOKEN=os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("TELEGRAM_TOKEN")
CHAT=os.getenv("TELEGRAM_CHAT_ID") or os.getenv("TELEGRAM_CHAT")
logging.basicConfig(level=logging.INFO,format="%(asctime)s %(levelname)s %(message)s")

def candles(interval=INTERVAL):
    r=requests.get(API,params={"symbol":SYMBOL,"interval":interval,"limit":LIMIT},timeout=30)
    r.raise_for_status()
    cols=["ms","open","high","low","close","volume","close_ms","qv","trades","tb","tq","x"]
    d=pd.DataFrame(r.json(),columns=cols)
    for c in ["open","high","low","close","volume"]: d[c]=pd.to_numeric(d[c],errors="coerce")
    d["time"]=pd.to_datetime(d.ms,unit="ms",utc=True)
    minutes={"15m":15,"1h":60,"4h":240,"1w":10080}[interval]
    d=d[d.time+pd.Timedelta(minutes=minutes)<=pd.Timestamp.now(tz="UTC")]
    return d.dropna().reset_index(drop=True)

def pivots(d):
    raw=[]
    for i in range(LEFT,len(d)-RIGHT):
        lo=float(d.low.iloc[i]); hi=float(d.high.iloc[i])
        if lo==float(d.low.iloc[i-LEFT:i+RIGHT+1].min()) and lo<float(d.low.iloc[i-LEFT:i].min()):
            raw.append({"i":i,"k":"L","p":lo,"t":d.time.iloc[i]})
        if hi==float(d.high.iloc[i-LEFT:i+RIGHT+1].max()) and hi>float(d.high.iloc[i-LEFT:i].max()):
            raw.append({"i":i,"k":"H","p":hi,"t":d.time.iloc[i]})
    raw.sort(key=lambda x:(x["i"],x["k"]))
    out=[]
    for p in raw:
        if out and out[-1]["k"]==p["k"]:
            if (p["k"]=="L" and p["p"]<out[-1]["p"]) or (p["k"]=="H" and p["p"]>out[-1]["p"]): out[-1]=p
        else: out.append(p)
    return out

def hook_ok(q, direction):
    """A completed hook is a seven-pivot expanding arc with a deep final return."""
    if len(q) != 7:
        return False
    kinds = [p["k"] for p in q]
    if direction == "BULLISH":
        if kinds != ["L","H","L","H","L","H","L"]:
            return False
        peaks = [q[1]["p"], q[3]["p"], q[5]["p"]]
        troughs = [q[2]["p"], q[4]["p"], q[6]["p"]]
        if not (peaks[0] < peaks[1] < peaks[2] and troughs[0] > troughs[1] > troughs[2]):
            return False
        retrace = (peaks[2] - troughs[2]) / (peaks[2] - q[0]["p"])
    else:
        if kinds != ["H","L","H","L","H","L","H"]:
            return False
        troughs = [q[1]["p"], q[3]["p"], q[5]["p"]]
        peaks = [q[2]["p"], q[4]["p"], q[6]["p"]]
        if not (troughs[0] > troughs[1] > troughs[2] and peaks[0] < peaks[1] < peaks[2]):
            return False
        retrace = (q[6]["p"] - q[5]["p"]) / (q[0]["p"] - q[5]["p"])
    return 0.839 <= retrace <= 0.889

def detect(d):
    ps = pivots(d)
    found = []
    # Two consecutive completed hooks share their joining pivot.
    for direction, first_kind in (("BULLISH","L"),("BEARISH","H")):
        for i in range(len(ps) - 12):
            h1 = ps[i:i+7]
            h2 = ps[i+6:i+13]
            if not (hook_ok(h1,direction) and hook_ok(h2,direction)):
                continue
            c = {"dir":direction, "H1":h1, "H2":h2, "start":h1[0]["i"], "end":h2[-1]["i"]}
            # After the two hooks, label only pivots that have actually confirmed:
            # bullish: Rally 1 (high), correction (low), Rally 2 (high), F1 (low)
            # bearish: Rally 1 (low), correction (high), Rally 2 (low), F1 (high)
            tail = ps[i+13:]
            expected = (["H","L","H","L"] if direction=="BULLISH" else ["L","H","L","H"])
            names = ["R1","C1","R2","F1"]
            last_price = h2[-1]["p"]
            for p, k, name in zip(tail, expected, names):
                if p["k"] != k:
                    break
                c[name] = p
                c["end"] = p["i"]
            found.append(c)
    # If two complete hooks are not yet present, keep the latest confirmed
    # partial hook prefix visible rather than inventing the future stages.
    if not found:
        for direction in ("BULLISH","BEARISH"):
            kinds = ["L","H","L","H","L","H","L"] if direction=="BULLISH" else ["H","L","H","L","H","L","H"]
            for i in range(len(ps)):
                q = ps[i:i+7]
                n = 0
                for p, k in zip(q, kinds):
                    if p["k"] != k: break
                    n += 1
                if n >= 3:
                    c={"dir":direction,"start":q[0]["i"],"end":q[n-1]["i"],"HOOK1":q[:n]}
                    found.append(c)
    found.sort(key=lambda c:(c["end"],c["start"]))
    return (found[-1:] if found else []), ps

def chart(d, cycles, ps):
    os.makedirs(OUT,exist_ok=True)
    if cycles:
        c=cycles[-1]; a=max(0,c["start"]-24); b=len(d)
    else:
        a=max(0,len(d)-180); b=len(d)
    v=d.iloc[a:b].reset_index(drop=True)
    fig,ax=plt.subplots(figsize=(18,9),dpi=170)
    ax.set_facecolor("#0b1220"); fig.patch.set_facecolor("#0b1220")
    for i,row in v.iterrows():
        col="#22c55e" if row.close>=row.open else "#ef4444"
        ax.vlines(i,row.low,row.high,color=col,lw=.9,zorder=2)
        bot=min(row.open,row.close); ht=max(abs(row.close-row.open),row.close*.000025)
        ax.add_patch(Rectangle((i-.31,bot),.62,ht,facecolor=col,edgecolor=col,lw=.3,zorder=2))
    if cycles:
        c=cycles[-1]; xx=lambda p:p["i"]-a
        color="#38bdf8" if c["dir"]=="BULLISH" else "#fb7185"
        pts=[]
        labels=[]
        if "H1" in c and "H2" in c:
            for hook_num,key in ((1,"H1"),(2,"H2")):
                hook=c[key]
                pts.extend(hook)
                # Put the structure name at its middle pivot, not on every node.
                labels.append((f"HOOK{hook_num}",hook[len(hook)//2]))
        elif "HOOK1" in c:
            hook=c["HOOK1"]
            pts.extend(hook)
            labels.append(("HOOK1",hook[len(hook)//2]))
        for key in ("R1","C1","R2","F1"):
            if key in c:
                p=c[key]
                pts.append(p)
                if key in ("R1","R2"):
                    labels.append(("RALLY",p))
        pts.sort(key=lambda p:p["i"])
        if pts:
            ax.plot([xx(p) for p in pts],[p["p"] for p in pts],color=color,lw=1.8,zorder=5)
        for label,p in labels:
            offset=12 if p["k"]=="L" else -18
            ax.annotate(label,(xx(p),p["p"]),xytext=(0,offset),textcoords="offset points",
                        ha="center",va="center",fontsize=13,color=color,fontweight="bold",
                        bbox=dict(boxstyle="round,pad=0.25",fc="#0b1220",ec=color,alpha=.9),zorder=8)
        stage = ("HOOK1 + HOOK2 + RALLY" if "H2" in c and "R1" in c
                 else "TWO HOOKS CONFIRMED" if "H2" in c
                 else "HOOK1 DEVELOPING")
        ax.set_title(f"BTCUSDT | M15 | {c['dir']} | {stage}",color="white",fontsize=16,fontweight="bold")
    else:
        ax.set_title("BTCUSDT | M15 | NO CONFIRMED HOOK",color="white",fontsize=17,fontweight="bold")
    ticks=list(range(0,len(v),max(1,len(v)//12)))
    ax.set_xticks(ticks); ax.set_xticklabels([v.time.iloc[t].strftime("%m-%d %H:%M") for t in ticks],
        rotation=25,ha="right",color="#cbd5e1")
    ax.tick_params(axis="y",colors="#cbd5e1"); ax.grid(alpha=.12,color="#94a3b8")
    ax.set_ylabel("BTCUSDT",color="#cbd5e1")
    for sp in ax.spines.values(): sp.set_color("#475569")
    fig.tight_layout(); path=os.path.join(OUT,"latest_btc_m15_cycle.png")
    fig.savefig(path,bbox_inches="tight",facecolor=fig.get_facecolor()); plt.close(fig)
    return path

def send(path,caption):
    if not TOKEN or not CHAT:
        logging.warning("Telegram secrets missing; chart stored in repository only."); return False
    with open(path,"rb") as f:
        r=requests.post(f"https://api.telegram.org/bot{TOKEN}/sendPhoto",data={"chat_id":CHAT,"caption":caption[:1024]},files={"photo":f},timeout=45)
    r.raise_for_status(); return True

def main():
    # Three-level top-down hierarchy: W1 parent -> H4 child -> M15 stage.
    w1=candles("1w")
    if len(w1)<30: raise RuntimeError(f"Not enough closed W1 candles: {len(w1)}")
    weekly_parents,w1p=detect(w1)
    if not weekly_parents:
        logging.info("No W1 parent structure; H4 and M15 scans intentionally skipped.")
        return
    weekly=weekly_parents[-1]
    weekly_start=w1.time.iloc[weekly["start"]]
    weekly_end=w1.time.iloc[weekly["end"]]

    h4_all=candles("4h")
    if len(h4_all)<100: raise RuntimeError(f"Not enough closed H4 candles: {len(h4_all)}")
    # H4 is evaluated only inside the active weekly parent.
    h4_mask=(h4_all.time>=weekly_start) & (h4_all.time<=pd.Timestamp.now(tz="UTC"))
    h4=h4_all.loc[h4_mask].copy().reset_index(drop=True)
    if len(h4)<20:
        logging.info("W1 parent exists, but too few H4 candles are available inside it.")
        return
    h4_cycles,h4p=detect(h4)
    if not h4_cycles:
        logging.info("W1 parent=%s %s..%s; no H4 child yet; M15 scan skipped.",
                     weekly["dir"],weekly_start,weekly_end)
        return
    h4_parent=h4_cycles[-1]
    h4_parent_start=h4.time.iloc[h4_parent["start"]]
    h4_parent_end=h4.time.iloc[h4_parent["end"]]

    m15_all=candles("15m")
    if len(m15_all)<100: raise RuntimeError(f"Not enough closed M15 candles: {len(m15_all)}")
    # M15 is evaluated only inside the active H4 child, itself inside W1.
    m15_mask=(m15_all.time>=h4_parent_start) & (m15_all.time<=pd.Timestamp.now(tz="UTC"))
    m15=m15_all.loc[m15_mask].copy().reset_index(drop=True)
    if len(m15)<20:
        logging.info("H4 child exists, but too few M15 candles are available inside it.")
        return
    cycles,child_pivots=detect(m15)

    logging.info("W1 parent=%s %s..%s | H4 child=%s %s..%s | M15 stages=%d",
                 weekly["dir"],weekly_start,weekly_end,
                 h4_parent["dir"],h4_parent_start,h4_parent_end,len(cycles))

    # Render the M15 child stage only; no lower-timeframe pattern is invented.
    path=chart(m15,cycles,child_pivots)
    child_sig="NONE" if not cycles else "|".join(
        f'{x["dir"]}:{x["start"]}:{x["end"]}' for x in cycles)
    sig=hashlib.sha256(
        f'W1:{weekly["dir"]}:{weekly["start"]}:{weekly["end"]}|'
        f'H4:{h4_parent["dir"]}:{h4_parent["start"]}:{h4_parent["end"]}|'
        f'M15:{child_sig}'.encode()).hexdigest()
    try:
        with open(STATE,"r") as f: state=json.load(f)
    except Exception: state={}
    if state.get("sig")==sig:
        logging.info("No new three-level structure; duplicate notification skipped.")
        return

    stage="No confirmed M15 stage yet" if not cycles else "M15 stage shown inside H4 child"
    caption=(f"BTCUSDT | W1 PARENT: {weekly['dir']} | "
             f"H4 CHILD: {h4_parent['dir']} | M15: {stage}\n"
             f"W1 starts {weekly_start:%Y-%m-%d} UTC; "
             f"H4 starts {h4_parent_start:%Y-%m-%d %H:%M} UTC. "
             "Each lower timeframe is checked only inside its higher-timeframe parent.")
    sent=send(path,caption)
    if sent:
        with open(STATE,"w") as f:
            json.dump({"sig":sig,"sent_at":datetime.now(timezone.utc).isoformat()},f,indent=2)
    logging.info("Three-level chart created: %s | telegram_sent=%s",path,sent)

if __name__=="__main__": main()
