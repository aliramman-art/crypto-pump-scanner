#!/usr/bin/env python3
"""NDS bidirectional backtest: SHORT on two lower highs in an uptrend; LONG on two higher lows in a downtrend."""
import json, time, sys, math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from collections import defaultdict
import requests

SYMBOL="PF_XAUUSD"
BASE="https://futures.kraken.com/api/charts/v1/trade"
FRAMES={"M1":"1m","M5":"5m","M15":"15m","H1":"1h"}
LEFT=RIGHT=2
MAX_CANDLES=5000
OUT=Path("nds_nd_12_output")
OUT.mkdir(exist_ok=True)
S=requests.Session()
S.headers["User-Agent"]="NDS-Two-ND-12-Bidirectional-Backtest/2.0"

def stamp(ts):
    return datetime.fromtimestamp(ts,timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

def get_candles(interval,start,end):
    sec={"1m":60,"5m":300,"15m":900,"1h":3600}[interval]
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

    seen_h=[]; seen_l=[]
    active_short=[]; active_long=[]
    events=[]
    pending_short=None; pending_long=None
    nd1_short=nd1_long=0

    def attach_p3(target, pivot, confirm, side):
        for event in events:
            if event.get("_target") is target and event.get("p3_idx") is None:
                event["p3_idx"]=pivot["idx"]
                event["p3_time"]=stamp(cs[pivot["idx"]]["time"])
                event["p3_confirmed_time"]=stamp(cs[confirm]["time"])
                event["p3_price"]=pivot["price"]
                event["p3_side"]=side

    for confirm in sorted(by_confirm):
        lows=sorted(by_confirm[confirm]["L"],key=lambda p:p["idx"])
        highs=sorted(by_confirm[confirm]["H"],key=lambda p:p["idx"])

        # A lower low closes an open bullish low-1/2 structure at point 3.
        for p in lows:
            completed=[a for a in active_short if p["idx"]>a["p2"]["idx"] and p["price"]<a["p2"]["price"]]
            for a in completed:
                active_short.remove(a)
                attach_p3(a,p,confirm,"low")
            if completed:
                seen_l.append(p)
                continue
            if seen_l:
                p1=seen_l[-1]
                prior_h=[x for x in seen_h if x["confirm"]<p1["confirm"]]
                prior_l=seen_l[:-1]
                up=(len(prior_h)>=2 and len(prior_l)>=1 and
                    prior_h[-1]["price"]>prior_h[-2]["price"] and
                    p1["price"]>prior_l[-1]["price"])
                if p["price"]<p1["price"] and up:
                    active_short.append({"p1":p1,"p2":p,"opened_confirm":confirm})
            seen_l.append(p)

        # A higher high closes an open bearish high-1/2 structure at point 3.
        for p in highs:
            completed=[a for a in active_long if p["idx"]>a["p2"]["idx"] and p["price"]>a["p2"]["price"]]
            for a in completed:
                active_long.remove(a)
                attach_p3(a,p,confirm,"high")
            if completed:
                seen_h.append(p)
                continue
            if seen_h:
                p1=seen_h[-1]
                prior_h=seen_h[:-1]
                prior_l=[x for x in seen_l if x["confirm"]<p1["confirm"]]
                down=(len(prior_l)>=2 and len(prior_h)>=1 and
                      prior_l[-1]["price"]<prior_l[-2]["price"] and
                      p1["price"]<prior_h[-1]["price"])
                if p["price"]>p1["price"] and down:
                    active_long.append({"p1":p1,"p2":p,"opened_confirm":confirm})
            seen_h.append(p)

        # SHORT: two lower highs below the same preceding swing-high anchor in HH+HL.
        for p in highs:
            if pending_short is not None:
                anchor=pending_short["anchor"]
                if p["price"]<anchor["price"]:
                    nd1=pending_short["nd1"]
                    target=max(active_short,key=lambda a:a["opened_confirm"]) if active_short else None
                    events.append({
                        "direction":"SHORT",
                        "nd1_pivot_time":stamp(cs[nd1["idx"]]["time"]),
                        "nd1_confirmed_time":stamp(cs[nd1["confirm"]]["time"]),
                        "nd1_price":nd1["price"],
                        "nd2_pivot_time":stamp(cs[p["idx"]]["time"]),
                        "nd2_confirmed_time":stamp(cs[p["confirm"]]["time"]),
                        "nd2_price":p["price"],
                        "anchor_price":anchor["price"],
                        "entry_price":cs[confirm]["close"],
                        "entry_time":stamp(cs[confirm]["time"]),
                        "entry_idx":confirm,
                        "sl":max(nd1["price"],p["price"]),
                        "tp":target["p2"]["price"] if target else None,
                        "has_open_12":target is not None,
                        "p3_idx":None,
                        "_target":target
                    })
                    pending_short=None
                else:
                    pending_short=None
            if pending_short is None and seen_h:
                prev=seen_h[-1]
                prior_h=seen_h[:-1]
                prior_l=[x for x in seen_l if x["confirm"]<prev["confirm"]]
                up=(len(prior_h)>=1 and len(prior_l)>=2 and
                    prev["price"]>prior_h[-1]["price"] and
                    prior_l[-1]["price"]>prior_l[-2]["price"])
                if p["price"]<prev["price"] and up:
                    pending_short={"nd1":p,"anchor":prev}
                    nd1_short+=1

        # LONG: two higher lows above the same preceding swing-low anchor in LL+LH.
        for p in lows:
            if pending_long is not None:
                anchor=pending_long["anchor"]
                if p["price"]>anchor["price"]:
                    nd1=pending_long["nd1"]
                    target=max(active_long,key=lambda a:a["opened_confirm"]) if active_long else None
                    events.append({
                        "direction":"LONG",
                        "nd1_pivot_time":stamp(cs[nd1["idx"]]["time"]),
                        "nd1_confirmed_time":stamp(cs[nd1["confirm"]]["time"]),
                        "nd1_price":nd1["price"],
                        "nd2_pivot_time":stamp(cs[p["idx"]]["time"]),
                        "nd2_confirmed_time":stamp(cs[p["confirm"]]["time"]),
                        "nd2_price":p["price"],
                        "anchor_price":anchor["price"],
                        "entry_price":cs[confirm]["close"],
                        "entry_time":stamp(cs[confirm]["time"]),
                        "entry_idx":confirm,
                        "sl":min(nd1["price"],p["price"]),
                        "tp":target["p2"]["price"] if target else None,
                        "has_open_12":target is not None,
                        "p3_idx":None,
                        "_target":target
                    })
                    pending_long=None
                else:
                    pending_long=None
            if pending_long is None and seen_l:
                prev=seen_l[-1]
                prior_l=seen_l[:-1]
                prior_h=[x for x in seen_h if x["confirm"]<prev["confirm"]]
                down=(len(prior_l)>=1 and len(prior_h)>=2 and
                      prev["price"]<prior_l[-1]["price"] and
                      prior_h[-1]["price"]<prior_h[-2]["price"])
                if p["price"]>prev["price"] and down:
                    pending_long={"nd1":p,"anchor":prev}
                    nd1_long+=1

    outcomes=defaultdict(int); returns=[]; rr_values=[]
    invalid_reasons=defaultdict(int)
    for e in events:
        if not e["has_open_12"]:
            e["outcome"]="NO_OPEN_12"
            outcomes[e["outcome"]]+=1
            continue
        if e["p3_idx"] is None or e["p3_idx"]<=e["entry_idx"]:
            e["outcome"]="P3_UNRESOLVED"
            outcomes[e["outcome"]]+=1
            continue
        entry,sl,tp=e["entry_price"],e["sl"],e["tp"]
        if e["direction"]=="SHORT":
            valid=(sl>entry>tp)
        else:
            valid=(sl<entry<tp)
        if not valid:
            if e["direction"]=="SHORT":
                reason="SL_AT_OR_BELOW_ENTRY" if sl<=entry else "TP_AT_OR_ABOVE_ENTRY" if tp>=entry else "OTHER_INVALID_LEVELS"
            else:
                reason="SL_AT_OR_ABOVE_ENTRY" if sl>=entry else "TP_AT_OR_BELOW_ENTRY" if tp<=entry else "OTHER_INVALID_LEVELS"
            e["outcome"]="INVALID_LEVELS"
            e["invalid_reason"]=reason
            outcomes["INVALID_LEVELS"]+=1
            invalid_reasons[reason]+=1
            continue
        if e["direction"]=="SHORT":
            risk=(sl-entry)/entry*100
            reward=(entry-tp)/entry*100
            rr=(entry-tp)/(sl-entry)
        else:
            risk=(entry-sl)/entry*100
            reward=(tp-entry)/entry*100
            rr=(tp-entry)/(entry-sl)
        e["risk_pct"]=risk; e["reward_pct"]=reward; e["rr"]=rr
        rr_values.append(rr)
        outcome="NO_HIT"; hit_time=None
        for bar in cs[e["entry_idx"]+1:e["p3_idx"]+1]:
            if e["direction"]=="SHORT":
                hit_sl=bar["high"]>=sl; hit_tp=bar["low"]<=tp
            else:
                hit_sl=bar["low"]<=sl; hit_tp=bar["high"]>=tp
            if hit_sl and hit_tp:
                outcome="LOSS_SAME_CANDLE"; hit_time=stamp(bar["time"]); break
            if hit_sl:
                outcome="LOSS_SL"; hit_time=stamp(bar["time"]); break
            if hit_tp:
                outcome="WIN_TP"; hit_time=stamp(bar["time"]); break
        e["outcome"]=outcome; e["hit_time"]=hit_time
        outcomes[outcome]+=1
        if outcome=="WIN_TP":
            e["net_return_pct"]=reward; returns.append(reward)
        elif outcome in ("LOSS_SL","LOSS_SAME_CANDLE"):
            e["net_return_pct"]=-risk; returns.append(-risk)
        else:
            e["net_return_pct"]=None

    wins=outcomes["WIN_TP"]
    losses=outcomes["LOSS_SL"]+outcomes["LOSS_SAME_CANDLE"]
    valid_trades=wins+losses
    compounded=1.0
    for value in returns: compounded*=1+value/100
    for e in events: e.pop("_target",None)
    def side_stats(side):
        subset=[e for e in events if e["direction"]==side]
        c=defaultdict(int)
        for e in subset: c[e["outcome"]]+=1
        return {"nd2_pairs":len(subset),"with_open_12":sum(e["has_open_12"] for e in subset),
                "wins":c["WIN_TP"],"losses":c["LOSS_SL"]+c["LOSS_SAME_CANDLE"],
                "invalid_levels":c["INVALID_LEVELS"],"no_open_12":c["NO_OPEN_12"],
                "p3_unresolved":c["P3_UNRESOLVED"],"no_hit":c["NO_HIT"],
                "win_rate_pct":round(c["WIN_TP"]/(c["WIN_TP"]+c["LOSS_SL"]+c["LOSS_SAME_CANDLE"])*100,2)
                    if c["WIN_TP"]+c["LOSS_SL"]+c["LOSS_SAME_CANDLE"] else None}
    return {"timeframe":label,"interval":interval,"candles":len(cs),
      "first_candle":stamp(cs[0]["time"]),"last_candle":stamp(cs[-1]["time"]),
      "nd1_short_count":nd1_short,"nd1_long_count":nd1_long,
      "short":side_stats("SHORT"),"long":side_stats("LONG"),
      "nd2_pairs":len(events),"wins":wins,"losses":losses,"valid_trades":valid_trades,
      "win_rate_pct":round(100*wins/valid_trades,2) if valid_trades else None,
      "no_hit":outcomes["NO_HIT"],"invalid_levels":outcomes["INVALID_LEVELS"],
      "invalid_reasons":dict(invalid_reasons),"no_open_12":outcomes["NO_OPEN_12"],
      "p3_unresolved":outcomes["P3_UNRESOLVED"],
      "sum_net_pct":round(sum(returns),4),
      "compounded_net_pct":round((compounded-1)*100,4),
      "avg_rr":round(sum(rr_values)/len(rr_values),3) if rr_values else None,
      "median_rr":round(sorted(rr_values)[len(rr_values)//2],3) if rr_values else None,
      "outcomes":dict(outcomes),"events":events}

def main():
    end_dt=datetime.now(timezone.utc).replace(second=0,microsecond=0)
    start_dt=end_dt-timedelta(days=30)
    start,end=int(start_dt.timestamp()),int(end_dt.timestamp())
    results=[]
    for label,interval in FRAMES.items():
        print(f"Downloading/analyzing {SYMBOL} {label} ...",flush=True)
        r=analyze(label,interval,start,end); results.append(r)
        print(f"{label}: ND1={r['nd1_count']} | ND1-ND2 pairs={r['nd2_pairs']} | open 1-2={r['pairs_with_open_12']} | wins={r['wins']} losses={r['losses']} | win rate={r['win_rate_pct']}% | net={r['sum_net_pct']}%",flush=True)
    obj={"symbol":SYMBOL,"source":"Kraken Futures trade candles","start_utc":stamp(start),"end_utc":stamp(end),
         "pivot_left":LEFT,"pivot_right":RIGHT,
         "nd_pair_definition":{"SHORT":"Two consecutive confirmed lower swing highs, both below the same preceding swing-high anchor in an established HH+HL uptrend.","LONG":"Two consecutive confirmed higher swing lows, both above the same preceding swing-low anchor in an established LL+LH downtrend."},
         "entry":"Close of ND2 confirmation candle",
         "sl":{"SHORT":"Higher of ND1 and ND2 swing-high prices","LONG":"Lower of ND1 and ND2 swing-low prices"},
         "tp":{"SHORT":"Point 2 of the latest still-open low 1-2 structure at ND2 confirmation","LONG":"Point 2 of the latest still-open high 1-2 structure at ND2 confirmation"},
         "evaluation":"From candle after ND2 confirmation through point-3 pivot candle; if SL and TP are both touched in one candle, count SL first.",
         "net_return":"For each resolved trade, +reward/entry for TP and -risk/entry for SL; sum assumes equal notional per trade. Compounded figure assumes sequential reinvestment of full equity and excludes fees/slippage.",
         "results":results}
    (OUT/"results.json").write_text(json.dumps(obj,indent=2),encoding="utf-8")
    lines=["# NDS Two Consecutive ND Short Backtest",f"- Symbol: {SYMBOL} (Kraken Futures)",f"- Period: {stamp(start)} to {stamp(end)}",
      f"- Timeframes: {', '.join(FRAMES)}","- Pivots require 2 candles on the left and 2 on the right for confirmation.",
      "- ND1 and ND2 are consecutive confirmed lower swing highs, both below the same preceding swing-high anchor, in an established HH+HL uptrend.",
      "- Entry is the close of the ND2 confirmation candle; SL is the higher of ND1/ND2 highs; TP is point 2 of the latest still-open low 1-2 at ND2 confirmation.",
      "- Evaluation ends at the point-3 pivot candle. If both barriers are touched in one candle, count as loss.",
      "- Net sum is the sum of each trade's price-return percentage on equal notional; compounded return assumes full-equity reinvestment. Fees, spread and slippage are excluded.","",
      "| TF | ND1 | ND1-ND2 pairs | Pairs with open 1-2 | Wins | Losses | Win rate | No hit | Invalid | Net sum | Compounded net | Median R:R |",
      "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for r in results:
        lines.append(f"| {r['timeframe']} | {r['nd1_count']} | {r['nd2_pairs']} | {r['pairs_with_open_12']} | {r['wins']} | {r['losses']} | {r['win_rate_pct']}% | {r['no_hit']} | {r['invalid_levels']} | {r['sum_net_pct']}% | {r['compounded_net_pct']}% | {r['median_rr']} |")
    lines += ["","## Pair details",""]
    for r in results:
        lines += [f"### {r['timeframe']}",""]
        for e in r["events"]:
            lines.append(f"- ND1 {e['nd1_confirmed_time']} high={e['nd1_high']}; ND2 {e['nd2_confirmed_time']} high={e['nd2_high']}; anchor={e['anchor_swing_high']}; entry={e['entry_price']}; SL={e['sl']}; TP={e['tp']}; outcome={e['outcome']}; return={e.get('net_return_pct')}.")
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
