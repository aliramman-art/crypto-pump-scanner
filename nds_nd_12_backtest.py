#!/usr/bin/env python3
"""NDS test: does a confirmed lower high (ND) coincide with closure of the latest open low 1-2 in an uptrend?"""
import json, time, sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from collections import defaultdict
import requests

SYMBOL="PF_XAUUSD"
BASE="https://futures.kraken.com/api/charts/v1/trade"
FRAMES={"M15":"15m","M5":"5m","M1":"1m"}
LEFT=RIGHT=2
MAX_CANDLES=5000
OUT=Path("nds_nd_12_output")
OUT.mkdir(exist_ok=True)
S=requests.Session()
S.headers["User-Agent"]="NDS-ND-12-Overlap-Backtest/1.0"

def stamp(ts):
    return datetime.fromtimestamp(ts,timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

def get_candles(interval,start,end):
    sec={"1m":60,"5m":300,"15m":900}[interval]
    cursor,data=start,{}
    while cursor<=end:
        stop=min(end,cursor+(MAX_CANDLES-1)*sec)
        params={"from":cursor,"to":stop,"count":MAX_CANDLES}
        for attempt in range(5):
            try:
                r=S.get(f"{BASE}/{SYMBOL}/{interval}",params=params,timeout=45)
                r.raise_for_status()
                payload=r.json()
                break
            except Exception:
                if attempt==4: raise
                time.sleep(2*(attempt+1))
        rows=payload.get("candles",payload.get("data",[])) if isinstance(payload,dict) else []
        if not isinstance(rows,list): raise RuntimeError(f"Unexpected Kraken response: {str(payload)[:300]}")
        for x in rows:
            try:
                raw=int(x["time"]); ts=raw//1000 if raw>10_000_000_000 else raw
                if start<=ts<=end:
                    data[ts]={"time":ts,"open":float(x["open"]),"high":float(x["high"]),"low":float(x["low"]),"close":float(x["close"])}
            except (KeyError,TypeError,ValueError): pass
        cursor=stop+1
        time.sleep(.12)
    out=[data[t] for t in sorted(data)]
    if not out: raise RuntimeError(f"No {interval} candles returned")
    return out

def pivots(cs,side):
    vals=[c["high"] if side=="high" else c["low"] for c in cs]
    out=[]
    for i in range(LEFT,len(vals)-RIGHT):
        left,right=vals[i-LEFT:i],vals[i+1:i+RIGHT+1]
        ok=(vals[i]>max(left) and vals[i]>=max(right)) if side=="high" else (vals[i]<min(left) and vals[i]<=min(right))
        if ok: out.append({"idx":i,"price":vals[i],"confirm":i+RIGHT,"time":cs[i]["time"],"confirm_time":cs[i+RIGHT]["time"]})
    return out

def analyze(label,interval,start,end):
    cs=get_candles(interval,start,end)
    hs,ls=pivots(cs,"high"),pivots(cs,"low")
    by_confirm=defaultdict(lambda: {"L":[],"H":[]})
    for p in ls: by_confirm[p["confirm"]]["L"].append(p)
    for p in hs: by_confirm[p["confirm"]]["H"].append(p)

    seen_h=[]; seen_l=[]; active=[]; nds=[]
    for confirm in sorted(by_confirm):
        # Snapshot the latest 1-2 that was open BEFORE any event confirmed on this bar.
        latest_before=max(active,key=lambda a:a["opened_confirm"]) if active else None
        lows=sorted(by_confirm[confirm]["L"],key=lambda p:p["idx"])
        highs=sorted(by_confirm[confirm]["H"],key=lambda p:p["idx"])
        closed_now=[]

        # First process low pivots: a later low below point 2 is point 3.
        # This closure test is deliberately independent of the HH+HL gate
        # used only to OPEN a new 1-2.
        for p in lows:
            completed=[a for a in active
                       if p["idx"]>a["p2"]["idx"] and p["price"]<a["p2"]["price"]]
            for a in completed:
                active.remove(a)
                a["p3"]=p
                a["closed_confirm"]=confirm
                a["closed_confirm_time"]=cs[confirm]["time"]
                closed_now.append(a)

            # A pivot used as point 3 cannot also open a fresh 1-2.
            if completed:
                seen_l.append(p)
                continue

            # Open a fresh low 1-2 only after an established HH+HL context:
            # point 1 is the preceding swing low, point 2 is this lower swing low.
            if seen_l:
                p1=seen_l[-1]
                prior_h=[x for x in seen_h if x["confirm"]<p1["confirm"]]
                prior_l=seen_l[:-1]
                up=(len(prior_h)>=2 and len(prior_l)>=1 and
                    prior_h[-1]["price"]>prior_h[-2]["price"] and
                    p1["price"]>prior_l[-1]["price"])
                if p["price"]<p1["price"] and up:
                    active.append({"p1":p1,"p2":p,"opened_confirm":confirm})
            seen_l.append(p)

        # Then process high pivots, so a same-confirmation point 3 is visible
        # when testing whether the ND coincided with closure of the prior latest 1-2.
        for p in highs:
            if len(seen_h)>=1 and p["price"]<seen_h[-1]["price"]:
                prev=seen_h[-1]
                prior_h=seen_h[:-1]
                prior_l=[x for x in seen_l if x["confirm"]<prev["confirm"]]
                up=(len(prior_h)>=1 and len(prior_l)>=2 and
                    prev["price"]>prior_h[-1]["price"] and
                    prior_l[-1]["price"]>prior_l[-2]["price"])
                if up:
                    match=bool(latest_before and any(a is latest_before for a in closed_now))
                    nds.append({"pivot_time":stamp(cs[p["idx"]]["time"]),
                                "confirmed_time":stamp(cs[confirm]["time"]),
                                "nd_high":p["price"],
                                "latest_open_12":latest_before is not None,
                                "latest_12_closed_same_confirmation":match,
                                "closed_12_count_same_confirmation":len(closed_now)})
            seen_h.append(p)

    total=len(nds)
    with_open=sum(x["latest_open_12"] for x in nds)
    same=sum(x["latest_12_closed_same_confirmation"] for x in nds)
    return {"timeframe":label,"interval":interval,"candles":len(cs),
      "first_candle":stamp(cs[0]["time"]),"last_candle":stamp(cs[-1]["time"]),
      "pivot_highs":len(hs),"pivot_lows":len(ls),"nd_count":total,
      "nd_with_latest_12_open":with_open,"nd_without_open_12":total-with_open,
      "nd_same_time_12_closed":same,
      "same_time_pct_all_nd":round(100*same/total,2) if total else None,
      "same_time_pct_nd_with_open_12":round(100*same/with_open,2) if with_open else None,
      "nd_events":nds}

def main():
    end_dt=datetime.now(timezone.utc).replace(second=0,microsecond=0)
    start_dt=end_dt-timedelta(days=30)
    start,end=int(start_dt.timestamp()),int(end_dt.timestamp())
    results=[]
    for label,interval in FRAMES.items():
        print(f"Downloading/analyzing {SYMBOL} {label} ...",flush=True)
        r=analyze(label,interval,start,end); results.append(r)
        print(f"{label}: ND={r['nd_count']} | latest 1-2 open={r['nd_with_latest_12_open']} | same-confirmation close={r['nd_same_time_12_closed']} | all ND={r['same_time_pct_all_nd']}% | with open={r['same_time_pct_nd_with_open_12']}%",flush=True)
    obj={"symbol":SYMBOL,"source":"Kraken Futures trade candles","start_utc":stamp(start),"end_utc":stamp(end),
         "pivot_left":LEFT,"pivot_right":RIGHT,"nd_definition":"confirmed swing high lower than immediately preceding confirmed swing high, gated by established HH+HL uptrend",
         "same_time_definition":"the latest active low 1-2 immediately before the confirmation bar is closed by a lower third swing low confirmed on the same candle as ND confirmation; low events are processed before ND highs on that confirmation bar",\n         "structure_assumption":"a low pivot that closes an active 1-2 as point 3 cannot also open a new 1-2",
         "results":results}
    (OUT/"results.json").write_text(json.dumps(obj,indent=2),encoding="utf-8")
    lines=["# NDS ND vs latest open low 1-2",f"- Symbol: {SYMBOL} (Kraken Futures)",f"- Period: {stamp(start)} to {stamp(end)}",
      f"- Pivot confirmation: {LEFT} candles left and {RIGHT} candles right.",
      "- ND: a confirmed swing high lower than the immediately preceding confirmed swing high, gated by an established uptrend (the previous two highs and previous two lows are rising).",
      "- A low 1-2 opens when a confirmed swing low is below the preceding confirmed swing low during HH+HL uptrend; it closes at 3 when a later confirmed swing low is below point 2, independently of the HH+HL opening gate. A pivot that closes a 1-2 as point 3 cannot also open a new 1-2.",
      "- Same-time means the third low and ND are both confirmed on the same candle. This avoids treating a setup that closed earlier as an ND coincidence.",
      "", "| TF | Candles | ND total | ND with latest 1-2 open | No open 1-2 | Same-time close | % all ND | % ND with open |",
      "|---|---:|---:|---:|---:|---:|---:|---:|"]
    for r in results:
        lines.append(f"| {r['timeframe']} | {r['candles']} | {r['nd_count']} | {r['nd_with_latest_12_open']} | {r['nd_without_open_12']} | {r['nd_same_time_12_closed']} | {r['same_time_pct_all_nd']}% | {r['same_time_pct_nd_with_open_12']}% |")
    lines += ["","## ND event details",""]
    for r in results:
        lines += [f"### {r['timeframe']}",""]
        for e in r["nd_events"]:
            lines.append(f"- ND confirmed {e['confirmed_time']} (pivot {e['pivot_time']}), high={e['nd_high']}; latest 1-2 open={e['latest_open_12']}; same-confirmation close={e['latest_12_closed_same_confirmation']}.")
        lines.append("")
    report="\n".join(lines)
    (OUT/"report.md").write_text(report,encoding="utf-8")
    print("\n"+report,flush=True)
    summary=__import__("os").environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary,"a",encoding="utf-8") as f: f.write(report+"\n")

if __name__=="__main__":
    try: main()
    except Exception as exc:
        print(f"BACKTEST_FAILED: {type(exc).__name__}: {exc}",file=sys.stderr,flush=True); raise
