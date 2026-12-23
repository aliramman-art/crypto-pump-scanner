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
                for event in nds:
                    if event.get("_target") is a and event.get("closed_confirm_idx") is None:
                        event["closed_confirm_idx"]=confirm
                        event["p3_time"]=stamp(cs[p["idx"]]["time"])
                        event["p3_confirmed_time"]=stamp(cs[confirm]["time"])
                        event["p3_low"]=p["price"]
                        event["p3_idx"]=p["idx"]
                        event["bars_from_nd_confirmation"]=confirm-event["nd_confirm_idx"]
                        event["minutes_from_nd_confirmation"]=(cs[confirm]["time"]-cs[event["nd_confirm_idx"]]["time"])//60
                        event["drop_from_confirmation_close_pct"]=round((event["confirmation_close"]-p["price"])/event["confirmation_close"]*100,4)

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
                    event={"pivot_time":stamp(cs[p["idx"]]["time"]), "confirmed_time":stamp(cs[confirm]["time"]),
                           "nd_high":p["price"], "prior_swing_high_sl":prev["price"],
                           "nd_confirm_idx":confirm, "confirmation_close":cs[confirm]["close"],
                           "entry_price":cs[confirm]["close"],
                           "take_profit_p2":latest_before["p2"]["price"] if latest_before is not None else None,
                           "latest_open_12":latest_before is not None,
                           "latest_12_closed_same_confirmation":match,
                           "closed_12_count_same_confirmation":len(closed_now),
                           "closed_confirm_idx":None, "_target":latest_before}
                    if latest_before is not None and latest_before.get("p3") is not None:
                        cp=latest_before["p3"]
                        event["closed_confirm_idx"]=confirm
                        event["p3_time"]=stamp(cs[cp["idx"]]["time"])
                        event["p3_confirmed_time"]=stamp(cs[confirm]["time"])
                        event["p3_low"]=cp["price"]
                        event["p3_idx"]=cp["idx"]
                        event["bars_from_nd_confirmation"]=0
                        event["minutes_from_nd_confirmation"]=0
                        event["drop_from_confirmation_close_pct"]=round((cs[confirm]["close"]-cp["price"])/cs[confirm]["close"]*100,4)
                    nds.append(event)
            seen_h.append(p)

    total=len(nds)
    with_open=[x for x in nds if x["latest_open_12"]]
    resolved=[x for x in with_open if x["closed_confirm_idx"] is not None]
    # Short: entry at ND confirmation close; SL=prior swing high; TP=latest open 1-2 point 2.
    # Evaluate through point-3 pivot candle. If both barriers hit in one candle, count SL first.
    for event in resolved:
        entry=event["entry_price"]; sl=event["prior_swing_high_sl"]; tp=event["take_profit_p2"]
        event["risk_pct"]=round((sl-entry)/entry*100,4) if entry and sl>entry else None
        event["reward_pct"]=round((entry-tp)/entry*100,4) if entry and tp<entry else None
        event["rr"]=round((entry-tp)/(sl-entry),3) if sl>entry>tp else None
        outcome="NO_VALID_LEVELS"; hit_time=None
        if sl>entry>tp:
            outcome="NO_HIT"
            for bar in cs[event["nd_confirm_idx"]+1:event["p3_idx"]+1]:
                hit_sl=bar["high"]>=sl; hit_tp=bar["low"]<=tp
                if hit_sl and hit_tp:
                    outcome="LOSS_SAME_CANDLE"; hit_time=stamp(bar["time"]); break
                if hit_sl:
                    outcome="LOSS_SL"; hit_time=stamp(bar["time"]); break
                if hit_tp:
                    outcome="WIN_TP"; hit_time=stamp(bar["time"]); break
        event["trade_outcome"]=outcome; event["trade_hit_time"]=hit_time
    trade_counts=defaultdict(int)
    for event in resolved: trade_counts[event.get("trade_outcome","UNKNOWN")]+=1
    wins=trade_counts["WIN_TP"]
    losses=trade_counts["LOSS_SL"]+trade_counts["LOSS_SAME_CANDLE"]
    valid_trades=wins+losses
    for x in nds:
        x.pop("_target",None); x.pop("nd_confirm_idx",None); x.pop("closed_confirm_idx",None)
    same=sum(x["latest_12_closed_same_confirmation"] for x in nds)
    lags=[x["bars_from_nd_confirmation"] for x in resolved]
    drops=[x["drop_from_confirmation_close_pct"] for x in resolved]
    return {"timeframe":label,"interval":interval,"candles":len(cs),
      "first_candle":stamp(cs[0]["time"]),"last_candle":stamp(cs[-1]["time"]),
      "pivot_highs":len(hs),"pivot_lows":len(ls),"nd_count":total,
      "nd_with_latest_12_open":len(with_open),"nd_without_open_12":total-len(with_open),
      "nd_same_time_12_closed":same,
      "nd_with_open_12_later_closed":len(resolved),
      "nd_with_open_12_not_closed_by_end":len(with_open)-len(resolved),
      "pct_open_12_closed_after_nd":round(100*len(resolved)/len(with_open),2) if with_open else None,
      "median_bars_to_close":sorted(lags)[len(lags)//2] if lags else None,
      "median_minutes_to_close":sorted([x["minutes_from_nd_confirmation"] for x in resolved])[len(resolved)//2] if resolved else None,
      "median_drop_from_confirmation_close_pct":round(sorted(drops)[len(drops)//2],4) if drops else None,
      "trade_entry_rule":"ND confirmation candle close",
      "trade_sl_rule":"previous confirmed swing high that ND made a lower high against",
      "trade_tp_rule":"point 2 of the latest open low 1-2",
      "trade_evaluation_window":"next candle through point-3 pivot candle",
      "trade_wins":wins,"trade_losses":losses,"trade_valid_count":valid_trades,
      "trade_win_rate_pct":round(100*wins/valid_trades,2) if valid_trades else None,
      "trade_no_hit_or_invalid":len(resolved)-valid_trades,
      "trade_outcome_counts":dict(trade_counts),
      "median_rr":round(sorted([x["rr"] for x in resolved if x.get("rr") is not None])[len([x["rr"] for x in resolved if x.get("rr") is not None])//2],3) if any(x.get("rr") is not None for x in resolved) else None,
      "nd_events":nds}

def main():
    end_dt=datetime.now(timezone.utc).replace(second=0,microsecond=0)
    start_dt=end_dt-timedelta(days=30)
    start,end=int(start_dt.timestamp()),int(end_dt.timestamp())
    results=[]
    for label,interval in FRAMES.items():
        print(f"Downloading/analyzing {SYMBOL} {label} ...",flush=True)
        r=analyze(label,interval,start,end); results.append(r)
        print(f"{label}: ND={r['nd_count']} | open 1-2={r['nd_with_latest_12_open']} | later closed={r['nd_with_open_12_later_closed']} ({r['pct_open_12_closed_after_nd']}%) | median lag={r['median_bars_to_close']} bars",flush=True)
    obj={"symbol":SYMBOL,"source":"Kraken Futures trade candles","start_utc":stamp(start),"end_utc":stamp(end),
         "pivot_left":LEFT,"pivot_right":RIGHT,"nd_definition":"confirmed swing high lower than immediately preceding confirmed swing high, gated by established HH+HL uptrend",
         "follow_through_definition":"for every ND confirmation with an active latest low 1-2, track that exact 1-2 forward until a later confirmed point 3 closes it or the data ends",
         "structure_assumption":"a low pivot that closes an active 1-2 as point 3 cannot also open a new 1-2",
         "results":results}
    (OUT/"results.json").write_text(json.dumps(obj,indent=2),encoding="utf-8")
    lines=["# NDS ND follow-through to close latest open low 1-2",f"- Symbol: {SYMBOL} (Kraken Futures)",f"- Period: {stamp(start)} to {stamp(end)}",
      f"- Pivot confirmation: {LEFT} candles left and {RIGHT} candles right.",
      "- ND: a confirmed swing high lower than the immediately preceding confirmed swing high, gated by an established uptrend (the previous two highs and previous two lows are rising).",
      "- A low 1-2 opens when a confirmed swing low is below the preceding confirmed swing low during HH+HL uptrend; it closes at 3 when a later confirmed swing low is below point 2, independently of the HH+HL opening gate. A pivot that closes a 1-2 as point 3 cannot also open a new 1-2.",
      "- For each ND with an active latest 1-2, follow that exact structure forward. Success means a later confirmed swing low below point 2 forms point 3 and closes it.",
      "", "| TF | ND with open 1-2 | Later closed | Not closed by end | Close rate | Median lag (bars) | Median price drop from ND-confirm close |",
      "|---|---:|---:|---:|---:|---:|---:|"]
    for r in results:
        lines.append(f"| {r['timeframe']} | {r['nd_with_latest_12_open']} | {r['nd_with_open_12_later_closed']} | {r['nd_with_open_12_not_closed_by_end']} | {r['pct_open_12_closed_after_nd']}% | {r['median_bars_to_close']} | {r['median_drop_from_confirmation_close_pct']}% |")
    lines += ["","## Short trade test on cases where the latest 1-2 later closed","",
      "- Entry: close of the ND confirmation candle.",
      "- Stop loss: the previous confirmed swing high that the ND lower high was compared against.",
      "- Take profit: point 2 of the latest open low 1-2.",
      "- Evaluation: next candle through point-3 pivot candle; if both SL and TP are touched in one candle, count it as a loss.",
      "", "| TF | Closed 1-2 cases | TP wins | SL losses | Win rate | No hit/invalid | Median R:R |",
      "|---|---:|---:|---:|---:|---:|---:|",
      *[f"| {r['timeframe']} | {r['nd_with_open_12_later_closed']} | {r['trade_wins']} | {r['trade_losses']} | {r['trade_win_rate_pct']}% | {r['trade_no_hit_or_invalid']} | {r['median_rr']} |" for r in results],
      "","## ND event details",""]
    for r in results:
        lines += [f"### {r['timeframe']}",""]
        for e in r["nd_events"]:
            if e["latest_open_12"]:
                outcome="closed" if e.get("p3_confirmed_time") else "NOT CLOSED by data end"
                extra=(f"; point 3={e.get('p3_low')} confirmed {e.get('p3_confirmed_time')}; lag={e.get('bars_from_nd_confirmation')} bars; drop={e.get('drop_from_confirmation_close_pct')}%"
                       if e.get("p3_confirmed_time") else "")
                lines.append(f"- ND {e['confirmed_time']} high={e['nd_high']}; latest 1-2 {outcome}{extra}.")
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
