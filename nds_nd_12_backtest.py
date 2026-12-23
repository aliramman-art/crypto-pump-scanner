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

def pivots(cs,side,left,right):
    vals=[c["high"] if side=="high" else c["low"] for c in cs]
    out=[]
    for i in range(left,len(vals)-right):
        left_vals,right_vals=vals[i-left:i],vals[i+1:i+right+1]
        ok=(vals[i]>max(left_vals) and vals[i]>=max(right_vals)) if side=="high" else (vals[i]<min(left_vals) and vals[i]<=min(right_vals))
        if ok: out.append({"idx":i,"price":vals[i],"confirm":i+right,"time":cs[i]["time"],"confirm_time":cs[i+right]["time"]})
    return out

def analyze(label,interval,start,end,left,right):
    cs=get_candles(interval,start,end)
    hs,ls=pivots(cs,"high",left,right),pivots(cs,"low",left,right)
    by_confirm=defaultdict(lambda: {"L":[],"H":[]})
    for p in ls: by_confirm[p["confirm"]]["L"].append(p)
    for p in hs: by_confirm[p["confirm"]]["H"].append(p)

    seen_h=[]; seen_l=[]
    active_short=[]; active_long=[]
    events=[]; pending_short=None; pending_long=None
    nd1_short=nd1_long=0

    def attach_p3(target,pivot,confirm,side):
        for event in events:
            if event.get("_target") is target and event.get("p3_idx") is None:
                event["p3_idx"]=pivot["idx"]
                event["p3_time"]=stamp(cs[pivot["idx"]]["time"])
                event["p3_confirmed_time"]=stamp(cs[confirm]["time"])
                event["p3_confirm_idx"]=confirm
                event["p3_price"]=pivot["price"]
                event["p3_side"]=side

    for confirm in sorted(by_confirm):
        lows=sorted(by_confirm[confirm]["L"],key=lambda p:p["idx"])
        highs=sorted(by_confirm[confirm]["H"],key=lambda p:p["idx"])

        # LOW pivots: close/build SHORT-side 1-2 structures and detect LONG ND pairs.
        for p in lows:
            completed=[x for x in active_short if p["idx"]>x["p2"]["idx"] and p["price"]<x["p2"]["price"]]
            for x in completed:
                active_short.remove(x)
                attach_p3(x,p,confirm,"low")
            if not completed and seen_l:
                p1=seen_l[-1]
                prior_h=[x for x in seen_h if x["confirm"]<p1["confirm"]]
                prior_l=seen_l[:-1]
                up=(len(prior_h)>=2 and len(prior_l)>=1 and
                    prior_h[-1]["price"]>prior_h[-2]["price"] and
                    p1["price"]>prior_l[-1]["price"])
                if p["price"]<p1["price"] and up:
                    active_short.append({"p1":p1,"p2":p,"opened_confirm":confirm})

            # LONG ND: two higher lows above the same anchor, in LL+LH.
            if pending_long is not None:
                anchor=pending_long["anchor"]
                if p["price"]>anchor["price"]:
                    nd1=pending_long["nd1"]
                    if p["price"]>nd1["price"]:
                        target=max(active_long,key=lambda x:x["opened_confirm"]) if active_long else None
                    events.append({"direction":"LONG",
                        "nd1_pivot_time":stamp(cs[nd1["idx"]]["time"]),
                        "nd1_confirmed_time":stamp(cs[nd1["confirm"]]["time"]),
                        "nd1_price":nd1["price"],
                        "nd2_pivot_time":stamp(cs[p["idx"]]["time"]),
                        "nd2_confirmed_time":stamp(cs[p["confirm"]]["time"]),
                        "nd2_price":p["price"],"anchor_price":anchor["price"],
                        "entry_price":cs[confirm]["close"],"entry_time":stamp(cs[confirm]["time"]),
                        "entry_idx":confirm,"sl":min(nd1["price"],p["price"]),
                        "tp":target["p2"]["price"] if target else None,
                        "has_open_12":target is not None,
                        "target_p1_idx":target["p1"]["idx"] if target else None,
                        "target_p2_idx":target["p2"]["idx"] if target else None,
                        "target_p2_confirm_idx":target["p2"]["confirm"] if target else None,
                        "target_p2_price":target["p2"]["price"] if target else None,
                        "target_opened_confirm_idx":target["opened_confirm"] if target else None,
                        "p3_idx":None,"p3_confirm_idx":None,"_target":target})
                        pending_long=None
                    else:
                        # ND2 did not make a higher low than ND1; restart the pair
                        # from this pivot while retaining the original downtrend anchor.
                        pending_long={"nd1":p,"anchor":anchor}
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
            seen_l.append(p)

        # HIGH pivots: close/build LONG-side 1-2 structures and detect SHORT ND pairs.
        for p in highs:
            completed=[x for x in active_long if p["idx"]>x["p2"]["idx"] and p["price"]>x["p2"]["price"]]
            for x in completed:
                active_long.remove(x)
                attach_p3(x,p,confirm,"high")
            if not completed and seen_h:
                p1=seen_h[-1]
                prior_h=seen_h[:-1]
                prior_l=[x for x in seen_l if x["confirm"]<p1["confirm"]]
                down=(len(prior_l)>=2 and len(prior_h)>=1 and
                      prior_l[-1]["price"]<prior_l[-2]["price"] and
                      p1["price"]<prior_h[-1]["price"])
                if p["price"]>p1["price"] and down:
                    active_long.append({"p1":p1,"p2":p,"opened_confirm":confirm})

            # SHORT ND: two lower highs below the same anchor, in HH+HL.
            if pending_short is not None:
                anchor=pending_short["anchor"]
                if p["price"]<anchor["price"]:
                    nd1=pending_short["nd1"]
                    if p["price"]<nd1["price"]:
                        target=max(active_short,key=lambda x:x["opened_confirm"]) if active_short else None
                    events.append({"direction":"SHORT",
                        "nd1_pivot_time":stamp(cs[nd1["idx"]]["time"]),
                        "nd1_confirmed_time":stamp(cs[nd1["confirm"]]["time"]),
                        "nd1_price":nd1["price"],
                        "nd2_pivot_time":stamp(cs[p["idx"]]["time"]),
                        "nd2_confirmed_time":stamp(cs[p["confirm"]]["time"]),
                        "nd2_price":p["price"],"anchor_price":anchor["price"],
                        "entry_price":cs[confirm]["close"],"entry_time":stamp(cs[confirm]["time"]),
                        "entry_idx":confirm,"sl":max(nd1["price"],p["price"]),
                        "tp":target["p2"]["price"] if target else None,
                        "has_open_12":target is not None,
                        "target_p1_idx":target["p1"]["idx"] if target else None,
                        "target_p2_idx":target["p2"]["idx"] if target else None,
                        "target_p2_confirm_idx":target["p2"]["confirm"] if target else None,
                        "target_p2_price":target["p2"]["price"] if target else None,
                        "target_opened_confirm_idx":target["opened_confirm"] if target else None,
                        "p3_idx":None,"p3_confirm_idx":None,"_target":target})
                        pending_short=None
                    else:
                        # ND2 did not make a lower high than ND1; restart the pair
                        # from this pivot while retaining the original uptrend anchor.
                        pending_short={"nd1":p,"anchor":anchor}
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
            seen_h.append(p)

    outcomes=defaultdict(int); returns=[]; rr_values=[]; invalid_reasons=defaultdict(int)
    p3_diagnostics=defaultdict(int)
    target_diagnostics=defaultdict(int)
    for e in events:
        if e["p3_idx"] is None:
            e["p3_status"]="NO_P3_BY_DATA_END"
        elif e["p3_idx"] > e["entry_idx"]:
            e["p3_status"]="P3_AFTER_ENTRY"
        elif e["p3_idx"] == e["entry_idx"]:
            e["p3_status"]="P3_ON_ENTRY_CANDLE"
        elif e.get("p3_confirm_idx") is not None and e["p3_confirm_idx"] > e["entry_idx"]:
            e["p3_status"]="P3_PIVOT_PRE_ENTRY_CONFIRMED_AFTER_ENTRY"
        else:
            e["p3_status"]="P3_ALREADY_CONFIRMED_BY_ENTRY"
        p3_diagnostics[e["p3_status"]]+=1

        if e["has_open_12"]:
            e["target_p2_age_bars_at_entry"]=e["entry_idx"]-e["target_p2_confirm_idx"]
            e["target_p2_confirmed_by_entry"]=e["target_p2_confirm_idx"]<=e["entry_idx"]
            e["target_p3_pivot_before_entry"]=e["p3_idx"] is not None and e["p3_idx"]<=e["entry_idx"]
            e["target_p3_confirmed_by_entry"]=e["p3_confirm_idx"] is not None and e["p3_confirm_idx"]<=e["entry_idx"]
            target_diagnostics["TARGET_P2_CONFIRMED_BY_ENTRY" if e["target_p2_confirmed_by_entry"] else "TARGET_P2_NOT_CONFIRMED_BY_ENTRY"]+=1
            target_diagnostics["TARGET_P3_PIVOT_ALREADY_OCCURRED" if e["target_p3_pivot_before_entry"] else "TARGET_P3_PIVOT_NOT_YET_OCCURRED"]+=1
            target_diagnostics["TARGET_P3_CONFIRMED_BY_ENTRY" if e["target_p3_confirmed_by_entry"] else "TARGET_P3_NOT_CONFIRMED_BY_ENTRY"]+=1

        if not e["has_open_12"]:
            e["outcome"]="NO_OPEN_12"; outcomes[e["outcome"]]+=1; continue
        if e["p3_idx"] is None or e["p3_idx"]<=e["entry_idx"]:
            e["outcome"]="P3_UNRESOLVED"; outcomes[e["outcome"]]+=1; continue
        entry,sl,tp=e["entry_price"],e["sl"],e["tp"]
        if e["direction"]=="SHORT":
            reasons=[]
            if sl<=entry: reasons.append("SL_AT_OR_BELOW_ENTRY")
            if tp>=entry: reasons.append("TP_AT_OR_ABOVE_ENTRY")
            good=sl>entry and tp<entry
        else:
            reasons=[]
            if sl>=entry: reasons.append("SL_AT_OR_ABOVE_ENTRY")
            if tp<=entry: reasons.append("TP_AT_OR_BELOW_ENTRY")
            good=sl<entry and tp>entry
        if not good:
            if not reasons: reasons=["OTHER_INVALID_LEVELS"]
            e["outcome"]="INVALID_LEVELS"
            e["invalid_reasons"]=reasons
            e["invalid_reason"]=";".join(reasons)
            outcomes["INVALID_LEVELS"]+=1
            for reason in reasons: invalid_reasons[reason]+=1
            continue
        if e["direction"]=="SHORT":
            risk=(sl-entry)/entry*100; reward=(entry-tp)/entry*100; rr=(entry-tp)/(sl-entry)
        else:
            risk=(entry-sl)/entry*100; reward=(tp-entry)/entry*100; rr=(tp-entry)/(entry-sl)
        e["risk_pct"]=risk; e["reward_pct"]=reward; e["rr"]=rr; rr_values.append(rr)
        outcome="NO_HIT"; hit_time=None
        for bar in cs[e["entry_idx"]+1:e["p3_idx"]+1]:
            if e["direction"]=="SHORT":
                hit_sl=bar["high"]>=sl; hit_tp=bar["low"]<=tp
            else:
                hit_sl=bar["low"]<=sl; hit_tp=bar["high"]>=tp
            if hit_sl and hit_tp: outcome="LOSS_SAME_CANDLE"; hit_time=stamp(bar["time"]); break
            if hit_sl: outcome="LOSS_SL"; hit_time=stamp(bar["time"]); break
            if hit_tp: outcome="WIN_TP"; hit_time=stamp(bar["time"]); break
        e["outcome"]=outcome; e["hit_time"]=hit_time; outcomes[outcome]+=1
        if outcome=="WIN_TP": e["net_return_pct"]=reward; returns.append(reward)
        elif outcome in ("LOSS_SL","LOSS_SAME_CANDLE"): e["net_return_pct"]=-risk; returns.append(-risk)
        else: e["net_return_pct"]=None

    def side_stats(side):
        subset=[x for x in events if x["direction"]==side]
        c=defaultdict(int)
        for x in subset: c[x["outcome"]]+=1
        n=c["WIN_TP"]+c["LOSS_SL"]+c["LOSS_SAME_CANDLE"]
        return {"pairs":len(subset),"with_open_12":sum(x["has_open_12"] for x in subset),
                "wins":c["WIN_TP"],"losses":c["LOSS_SL"]+c["LOSS_SAME_CANDLE"],
                "win_rate_pct":round(c["WIN_TP"]/n*100,2) if n else None,
                "invalid_levels":c["INVALID_LEVELS"],"no_open_12":c["NO_OPEN_12"],
                "p3_unresolved":c["P3_UNRESOLVED"],"no_hit":c["NO_HIT"]}
    wins=outcomes["WIN_TP"]; losses=outcomes["LOSS_SL"]+outcomes["LOSS_SAME_CANDLE"]
    n=wins+losses; compounded=1.0
    for value in returns: compounded*=1+value/100
    # Compare three target-structure validity rules without changing ND detection,
    # entry, SL/TP, or the baseline outcome evaluation above.
    scenario_defs = {
        "CURRENT_PIVOT_MAY_PRECEDE_ENTRY": lambda e: True,
        "P3_MUST_NOT_BE_CONFIRMED_BY_ENTRY": lambda e: not e.get("target_p3_confirmed_by_entry", False),
        "P3_PIVOT_MUST_NOT_PRECEDE_ENTRY": lambda e: not e.get("target_p3_pivot_before_entry", False),
    }
    scenario_stats = {}
    for scenario_name, keep_event in scenario_defs.items():
        eligible = [e for e in events if e["has_open_12"] and keep_event(e)]
        excluded = [e for e in events if e["has_open_12"] and not keep_event(e)]
        counts = defaultdict(int)
        side_counts = {"SHORT": defaultdict(int), "LONG": defaultdict(int)}
        scenario_returns = []
        for e in eligible:
            counts[e["outcome"]] += 1
            side_counts[e["direction"]][e["outcome"]] += 1
            if e.get("net_return_pct") is not None:
                scenario_returns.append(e["net_return_pct"])
        sw = counts["WIN_TP"]
        sloss = counts["LOSS_SL"] + counts["LOSS_SAME_CANDLE"]
        sn = sw + sloss
        s_compounded = 1.0
        for value in scenario_returns:
            s_compounded *= 1 + value / 100
        by_side = {}
        for side, sc in side_counts.items():
            side_n = sc["WIN_TP"] + sc["LOSS_SL"] + sc["LOSS_SAME_CANDLE"]
            by_side[side] = {
                "wins": sc["WIN_TP"],
                "losses": sc["LOSS_SL"] + sc["LOSS_SAME_CANDLE"],
                "win_rate_pct": round(sc["WIN_TP"] / side_n * 100, 2) if side_n else None,
                "sum_net_pct": round(sum(e["net_return_pct"] for e in eligible
                    if e["direction"] == side and e.get("net_return_pct") is not None), 4),
            }
        scenario_stats[scenario_name] = {
            "events_with_open_12": sum(e["has_open_12"] for e in events),
            "included": len(eligible),
            "excluded_target_closed": len(excluded),
            "wins": sw, "losses": sloss,
            "win_rate_pct": round(sw / sn * 100, 2) if sn else None,
            "no_hit": counts["NO_HIT"],
            "p3_unresolved": counts["P3_UNRESOLVED"],
            "invalid_levels": counts["INVALID_LEVELS"],
            "sum_net_pct": round(sum(scenario_returns), 4),
            "compounded_net_pct": round((s_compounded - 1) * 100, 4),
            "short": by_side["SHORT"], "long": by_side["LONG"],
        }

    for e in events: e.pop("_target",None)
    return {"timeframe":label,"interval":interval,"pivot_left":left,"pivot_right":right,"high_pivots":len(hs),"low_pivots":len(ls),"candles":len(cs),
        "first_candle":stamp(cs[0]["time"]),"last_candle":stamp(cs[-1]["time"]),
        "nd1_short_count":nd1_short,"nd1_long_count":nd1_long,
        "short":side_stats("SHORT"),"long":side_stats("LONG"),
        "nd2_pairs":len(events),"wins":wins,"losses":losses,"valid_trades":n,
        "win_rate_pct":round(wins/n*100,2) if n else None,
        "no_hit":outcomes["NO_HIT"],"invalid_levels":outcomes["INVALID_LEVELS"],
        "invalid_reasons":dict(invalid_reasons),"no_open_12":outcomes["NO_OPEN_12"],
        "p3_unresolved":outcomes["P3_UNRESOLVED"],
        "p3_diagnostics":dict(p3_diagnostics),
        "target_structure_diagnostics":dict(target_diagnostics),
        "target_validity_scenarios":scenario_stats,
        "sum_net_pct":round(sum(returns),4),
        "compounded_net_pct":round((compounded-1)*100,4),
        "avg_rr":round(sum(rr_values)/len(rr_values),3) if rr_values else None,
        "median_rr":round(sorted(rr_values)[len(rr_values)//2],3) if rr_values else None,
        "outcomes":dict(outcomes),"events":events}

def main():
    end_dt=datetime.now(timezone.utc).replace(second=0,microsecond=0)
    start_dt=end_dt-timedelta(days=30)
    start,end=int(start_dt.timestamp()),int(end_dt.timestamp())
    configurations=[(1,1),(2,2)]
    all_configs=[]
    for left,right in configurations:
        results=[]
        print(f"\n===== PIVOT {left}/{right} =====",flush=True)
        for label,interval in FRAMES.items():
            print(f"Downloading/analyzing {SYMBOL} {label} pivot {left}/{right} ...",flush=True)
            r=analyze(label,interval,start,end,left,right); results.append(r)
            print(f"{label} {left}/{right}: SHORT={r['short']} | LONG={r['long']} | net={r['sum_net_pct']}% | compounded={r['compounded_net_pct']}%",flush=True)
        all_configs.append({"pivot_left":left,"pivot_right":right,"results":results})
    obj={"symbol":SYMBOL,"source":"Kraken Futures trade candles",
         "start_utc":stamp(start),"end_utc":stamp(end),
         "comparison":"1-left/1-right versus 2-left/2-right; pivots use candle shadows (high/low). ND2 must be strictly lower than ND1 for SHORT and strictly higher than ND1 for LONG.",
         "nd_pair_definition":{"SHORT":"Two consecutive confirmed lower swing highs below the same preceding swing-high anchor in an established HH+HL uptrend, with ND2 strictly below ND1.",
                               "LONG":"Two consecutive confirmed higher swing lows above the same preceding swing-low anchor in an established LL+LH downtrend, with ND2 strictly above ND1."},
         "entry":"Close of ND2 confirmation candle",
         "sl":{"SHORT":"Higher of ND1 and ND2 swing-high prices","LONG":"Lower of ND1 and ND2 swing-low prices"},
         "tp":{"SHORT":"Point 2 of latest still-open low 1-2 structure","LONG":"Point 2 of latest still-open high 1-2 structure"},
         "evaluation":"From candle after ND2 confirmation through point-3 pivot candle; if SL and TP are both touched in one candle, count SL first.",
         "invalid_definitions":{"SHORT":"SL must be above entry and TP below entry.","LONG":"SL must be below entry and TP above entry."},
         "net_return":"Equal notional per trade for sum; sequential full-equity reinvestment for compounded. Fees, spread and slippage excluded.",
         "configurations":all_configs}
    (OUT/"results.json").write_text(json.dumps(obj,indent=2),encoding="utf-8")
    lines=["# NDS Two-ND Pivot Sensitivity Backtest",f"- Symbol: {SYMBOL} (Kraken Futures)",
      f"- Period: {stamp(start)} to {stamp(end)}","- Both configurations use High/Low wicks for pivots.",
      "- 1/1 confirms a pivot after one right candle; 2/2 confirms after two right candles.",
      "- All ND, open 1-2 target, entry, SL, TP and outcome rules are otherwise unchanged.",
      "- Entry is ND2 confirmation candle close; SL/TP both touched in one candle counts as SL.",
      "- Fees/spread/slippage excluded.",""]
    for cfg in all_configs:
        left,right=cfg["pivot_left"],cfg["pivot_right"]
        lines += [f"## Pivot {left}/{right}","",
          "| TF | High pivots | Low pivots | SHORT pairs | S wins/losses | S invalid | S no 1-2 / unresolved | LONG pairs | L wins/losses | L invalid | L no 1-2 / unresolved | Net | Compounded |",
          "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
        for r in cfg["results"]:
            s,l=r["short"],r["long"]
            lines.append(f"| {r['timeframe']} | {r['high_pivots']} | {r['low_pivots']} | {s['pairs']} | {s['wins']}/{s['losses']} | {s['invalid_levels']} | {s['no_open_12']}/{s['p3_unresolved']} | {l['pairs']} | {l['wins']}/{l['losses']} | {l['invalid_levels']} | {l['no_open_12']}/{l['p3_unresolved']} | {r['sum_net_pct']}% | {r['compounded_net_pct']}% |")
        lines += ["","### Target 1-2 validity scenarios","",
          "| TF | Scenario | Included | Excluded closed | Wins/Losses | Win rate | No hit | P3 unresolved | Invalid | Net % | Compounded % |",
          "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
        for r in cfg["results"]:
            for name,st in r["target_validity_scenarios"].items():
                lines.append(f"| {r['timeframe']} | {name} | {st['included']} | {st['excluded_target_closed']} | {st['wins']}/{st['losses']} | {st['win_rate_pct']}% | {st['no_hit']} | {st['p3_unresolved']} | {st['invalid_levels']} | {st['sum_net_pct']}% | {st['compounded_net_pct']}% |")
        lines += ["","### Diagnostics",""]
        for r in cfg["results"]:
            lines.append(f"- {r['timeframe']} invalid reasons: {json.dumps(r['invalid_reasons'],ensure_ascii=False)}")
            lines.append(f"- {r['timeframe']} P3 timing: {json.dumps(r['p3_diagnostics'],ensure_ascii=False)}")
            lines.append(f"- {r['timeframe']} target structure: {json.dumps(r['target_structure_diagnostics'],ensure_ascii=False)}")
        lines += ["","### Trade details",""]
        for r in cfg["results"]:
            lines += [f"#### {r['timeframe']}",""]
            for e in r["events"]:
                lines.append(f"- {e['direction']} ND1={e['nd1_price']} ND2={e['nd2_price']} anchor={e['anchor_price']} entry={e['entry_price']} SL={e['sl']} TP={e['tp']} outcome={e['outcome']} reason={e.get('invalid_reason')} p3_status={e.get('p3_status')} target_p2_age={e.get('target_p2_age_bars_at_entry')} return={e.get('net_return_pct')}")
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
