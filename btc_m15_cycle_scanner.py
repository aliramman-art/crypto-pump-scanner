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
    ps=pivots(d); found=[]
    # Bull cycle: R-L, two rising rallies separated by rising pullbacks,
    # final F spike, then confirmed breakdown through the second hook base.
    for j in range(len(ps)-6):
        q=ps[j:j+7]
        if [x["k"] for x in q] != ["L","H","L","H","L","H","L"]: continue
        r,h1,l1,h2,l2,f,breakdown=q
        if not (h2["p"]>h1["p"] and l2["p"]>l1["p"] and f["p"]>h2["p"]): continue
        if not (r["p"]<l1["p"]<h1["p"] and l2["p"]<h2["p"]): continue
        if breakdown["p"]>=l2["p"]: continue
        # The final fall must break the second hook support after F.
        rise=f["p"]-r["p"]
        if rise<=0: continue
        target=f["p"]-0.864*rise
        found.append({"dir":"BULL->BEAR","R":r,"H1":h1,"L1":l1,"H2":h2,"L2":l2,"F":f,
                      "X":breakdown,"T":target,"start":r["i"],"end":breakdown["i"]})
    # Bear mirror.
    for j in range(len(ps)-6):
        q=ps[j:j+7]
        if [x["k"] for x in q] != ["H","L","H","L","H","L","H"]: continue
        r,l1,h1,l2,h2,f,breakdown=q
        if not (l2["p"]<l1["p"] and h2["p"]<h1["p"] and f["p"]<h2["p"]): continue
        if not (r["p"]>h1["p"]>l1["p"] and h2["p"]>l2["p"]): continue
        if breakdown["p"]<=h2["p"]: continue
        fall=r["p"]-f["p"]
        if fall<=0: continue
        target=f["p"]+0.864*fall
        found.append({"dir":"BEAR->BULL","R":r,"H1":h1,"L1":l1,"H2":h2,"L2":l2,"F":f,
                      "X":breakdown,"T":target,"start":r["i"],"end":breakdown["i"]})
    # Prefer the most recent non-identical structures.
    found.sort(key=lambda z:z["end"])
    unique=[]
    for z in found:
        if not unique or z["start"]>unique[-1]["end"]: unique.append(z)
    return unique,ps

def chart(d,cycles,ps):
    os.makedirs(OUT,exist_ok=True)
    if cycles:
        a=max(0,min(c["start"] for c in cycles)-25); b=min(len(d),max(c["end"] for c in cycles)+25)
    else:
        a=max(0,len(d)-240); b=len(d)
    v=d.iloc[a:b].reset_index(drop=True)
    fig,ax=plt.subplots(figsize=(19,10),dpi=170)
    ax.set_facecolor("#0b1220"); fig.patch.set_facecolor("#0b1220")
    for i,row in v.iterrows():
        col="#22c55e" if row.close>=row.open else "#ef4444"
        ax.vlines(i,row.low,row.high,color=col,lw=1,zorder=2)
        bot=min(row.open,row.close); ht=max(abs(row.close-row.open),row.close*.000025)
        ax.add_patch(Rectangle((i-.31,bot),.62,ht,facecolor=col,edgecolor=col,lw=.4,zorder=2))
    palette=["#00d4ff","#ff4d9d","#ffd166","#a78bfa","#7ee081","#ff8c42"]
    def xx(p): return p["i"]-a
    for n,c in enumerate(cycles):
        col=palette[n%len(palette)]
        keys=["R","H1","L1","H2","L2","F","X"]
        coords=[c[k] for k in keys]
        ax.plot([xx(p) for p in coords],[p["p"] for p in coords],color=col,lw=2.6,marker="o",ms=6,zorder=6)
        for k,p in zip(keys,coords):
            ax.annotate(f'{k}\n{p["p"]:,.1f}',(xx(p),p["p"]),xytext=(0,12 if k in ("R","L1","L2","X") else -25),
                        textcoords="offset points",ha="center",fontsize=9,color=col,fontweight="bold",
                        bbox=dict(boxstyle="round,pad=.2",fc="#111827",ec=col,alpha=.9),zorder=8)
        ax.axhline(c["T"],color="#fbbf24",ls="--",lw=1.5,alpha=.9)
        ax.text(xx(c["X"]),c["T"],f' T 86.4%: {c["T"]:,.1f}',color="#fbbf24",fontsize=9,va="bottom")
        ax.text(xx(c["H2"]),max(p["p"] for p in coords),f' CYCLE {n+1} {c["dir"]}',color=col,fontsize=11,fontweight="bold")
    ticks=list(range(0,len(v),max(1,len(v)//14)))
    ax.set_xticks(ticks); ax.set_xticklabels([v.time.iloc[t].strftime("%m-%d %H:%M") for t in ticks],rotation=25,ha="right",color="#cbd5e1")
    ax.tick_params(axis="y",colors="#cbd5e1"); ax.grid(alpha=.16,color="#94a3b8")
    ax.set_ylabel("BTCUSDT",color="#cbd5e1")
    ax.set_title("BTCUSDT | M15 | CYCLE STRUCTURE SCAN",color="white",fontsize=19,fontweight="bold")
    for s in ax.spines.values(): s.set_color("#475569")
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
    logging.info("Closed M15 candles=%d pivots=%d complete cycles=%d",len(d),len(ps),len(cycles))
    path=chart(d,cycles,ps)
    sig=hashlib.sha256("|".join(f'{c["dir"]}:{c["start"]}:{c["end"]}' for c in cycles).encode()).hexdigest()
    try:
        with open(STATE,"r") as f: state=json.load(f)
    except Exception: state={}
    if state.get("sig")==sig and cycles:
        logging.info("No new confirmed cycle; duplicate notification skipped."); return
    caption=(f"BTCUSDT M15 | confirmed cycle structures: {len(cycles)}\n"
             "Cycle scan: rising/falling rally sequence, two higher/lower pullbacks, final F and support/resistance break.\n"
             "Yellow line: 86.4% measured target. Exploratory structural scan, not a trading signal.")
    sent=send(path,caption)
    if sent:
        with open(STATE,"w") as f: json.dump({"sig":sig,"sent_at":datetime.now(timezone.utc).isoformat()},f,indent=2)
    logging.info("Chart created: %s | telegram_sent=%s",path,sent)

if __name__=="__main__": main()
