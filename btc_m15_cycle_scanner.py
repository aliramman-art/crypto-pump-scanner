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

def candles():
    r=requests.get(API,params={"symbol":SYMBOL,"interval":INTERVAL,"limit":LIMIT},timeout=30)
    r.raise_for_status()
    cols=["ms","open","high","low","close","volume","close_ms","qv","trades","tb","tq","x"]
    d=pd.DataFrame(r.json(),columns=cols)
    for c in ["open","high","low","close","volume"]: d[c]=pd.to_numeric(d[c],errors="coerce")
    d["time"]=pd.to_datetime(d.ms,unit="ms",utc=True)
    d=d[d.time+pd.Timedelta(minutes=15)<=pd.Timestamp.now(tz="UTC")]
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

def detect(d):
    ps=pivots(d); candidates=[]
    # Keep the latest valid prefix, even when the cycle has not reached its final
    # breakout yet. This lets the chart stop exactly at the last confirmed pivot.
    for j in range(len(ps)):
        q=ps[j:j+7]
        if len(q)>=3 and [x["k"] for x in q[:3]]==["L","H","L"]:
            r,h1,l1=q[:3]
            if not (r["p"]<l1["p"]<h1["p"]): continue
            c={"dir":"BULLISH","R":r,"H1":h1,"L1":l1}
            if len(q)>=5 and [x["k"] for x in q[:5]]==["L","H","L","H","L"]:
                h2,l2=q[3:5]
                if h2["p"]>h1["p"] and l2["p"]>l1["p"]:
                    c.update({"H2":h2,"L2":l2})
                    if len(q)>=6 and q[5]["k"]=="H" and q[5]["p"]>h2["p"]:
                        c["F"]=q[5]
                        if len(q)>=7 and q[6]["k"]=="L" and q[6]["p"]<l2["p"]:
                            c["X"]=q[6]
            c["start"]=r["i"]; c["end"]=max(v["i"] for v in c.values() if isinstance(v,dict) and "i" in v)
            candidates.append(c)
        if len(q)>=3 and [x["k"] for x in q[:3]]==["H","L","H"]:
            r,l1,h1=q[:3]
            if not (r["p"]>h1["p"]>l1["p"]): continue
            c={"dir":"BEARISH","R":r,"H1":h1,"L1":l1}
            if len(q)>=5 and [x["k"] for x in q[:5]]==["H","L","H","L","H"]:
                l2,h2=q[3:5]
                if l2["p"]<l1["p"] and h2["p"]<h1["p"]:
                    c.update({"L2":l2,"H2":h2})
                    if len(q)>=6 and q[5]["k"]=="L" and q[5]["p"]<l2["p"]:
                        c["F"]=q[5]
                        if len(q)>=7 and q[6]["k"]=="H" and q[6]["p"]>h2["p"]:
                            c["X"]=q[6]
            c["start"]=r["i"]; c["end"]=max(v["i"] for v in c.values() if isinstance(v,dict) and "i" in v)
            candidates.append(c)
    # Display only the most recent coherent developing/complete structure.
    candidates.sort(key=lambda c:(c["end"],c["start"]))
    return (candidates[-1:] if candidates else []),ps

def chart(d,cycles,ps):
    os.makedirs(OUT,exist_ok=True)
    if cycles:
        c=cycles[-1]
        a=max(0,c["start"]-18); b=min(len(d),max(c["end"]+18,len(d)))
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
        c=cycles[-1]
        xx=lambda p:p["i"]-a
        # Connect only pivots that have actually formed; no projected/future points.
        ordered=[("R","R"),("H1","1"),("L1","2"),("H2","1"),("L2","2"),("F","F"),("X","3")]
        pts=[(label,c[key]) for key,label in ordered if key in c]
        color="#38bdf8" if c["dir"]=="BULLISH" else "#fb7185"
        ax.plot([xx(p) for _,p in pts],[p["p"] for _,p in pts],color=color,lw=2.0,zorder=5)
        for label,p in pts:
            # Label only: no prices, boxes, cycle captions or target lines.
            offset=10 if p["k"]=="L" else -15
            ax.annotate(label,(xx(p),p["p"]),xytext=(0,offset),textcoords="offset points",
                        ha="center",va="center",fontsize=13,color=color,fontweight="bold",zorder=8)
        ax.set_title(f"BTCUSDT | M15 | {c['dir']} | DEVELOPING STRUCTURE",
                     color="white",fontsize=17,fontweight="bold")
    else:
        ax.set_title("BTCUSDT | M15 | NO STRUCTURE CONFIRMED YET",
                     color="white",fontsize=17,fontweight="bold")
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
    d=candles()
    if len(d)<100: raise RuntimeError(f"Not enough closed M15 candles: {len(d)}")
    cycles,ps=detect(d)
    logging.info("Closed M15 candles=%d pivots=%d latest developing structures=%d",len(d),len(ps),len(cycles))
    path=chart(d,cycles,ps)
    sig=hashlib.sha256("|".join(f'{c["dir"]}:{c["start"]}:{c["end"]}' for c in cycles).encode()).hexdigest()
    try:
        with open(STATE,"r") as f: state=json.load(f)
    except Exception: state={}
    if state.get("sig")==sig and cycles:
        logging.info("No new confirmed cycle; duplicate notification skipped."); return
    caption=(f"BTCUSDT M15 | latest developing structure: {len(cycles)}\n"
             "Only confirmed pivots are labeled; unfinished structures are shown up to their latest formed point.")
    sent=send(path,caption)
    if sent:
        with open(STATE,"w") as f: json.dump({"sig":sig,"sent_at":datetime.now(timezone.utc).isoformat()},f,indent=2)
    logging.info("Chart created: %s | telegram_sent=%s",path,sent)

if __name__=="__main__": main()
