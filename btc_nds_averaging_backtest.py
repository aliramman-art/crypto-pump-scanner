#!/usr/bin/env python3
"""BTC NDS H4 + fixed-margin averaging backtest. Paper only; no order API is called."""
import csv, json, time
from datetime import datetime, timezone
from pathlib import Path
import requests

VERSION="1.4.0"; SYMBOL="PF_XBTUSD"
BASE="https://futures.kraken.com/api/charts/v1/trade"
DAYS=30; START_BALANCE=100.0
LOT=0.01; BTC_PER_LOT=1.0; LEVERAGE=50.0
MAINTENANCE_RATE=0.50
LEFT=RIGHT=2; MAX_AGE_H4=12; START_EXTREME=5
GAPS=[3.00,5.00,7.00,10.00,15.00]
MAX_ADDS_LIST=[1,2,3,4,5,7,10]
NET_TARGET_PCTS=[0.05,0.10,0.20,0.30]; COST_SIDE_PCT=0.04; MAX_HOLD_HOURS_LIST=[24,168]
OUT=Path("btc_nds_averaging_results"); OUT.mkdir(exist_ok=True)
S=requests.Session(); S.headers.update({"User-Agent":"BTC-NDS-Averaging-Backtest/1.0","Accept":"application/json"})

def epoch(v):
    if isinstance(v, (int, float)) or str(v).strip().replace(".", "", 1).isdigit():
        x=float(v)
        return int(x/1000) if x>10_000_000_000 else int(x)
    raw=str(v).strip()
    if raw.endswith("Z"):
        raw=raw[:-1]+"+00:00"
    dt=datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt=dt.replace(tzinfo=timezone.utc)
    return int(dt.astimezone(timezone.utc).timestamp())

def fetch(interval, minutes, start, end):
    step=minutes*60; cursor=int(start); data={}; pages=0
    url=f"{BASE}/{SYMBOL}/{interval}"
    while cursor<=end:
        r=S.get(url,params={"from":cursor,"to":int(end),"count":1000},timeout=40); r.raise_for_status()
        payload=r.json(); raw=payload.get("candles",payload.get("data",[]))
        stamps=[]
        for x in raw if isinstance(raw,list) else []:
            try:
                ts=epoch(x["time"]); c={"time":ts,"open":float(x["open"]),"high":float(x["high"]),"low":float(x["low"]),"close":float(x["close"])}
                if start<=ts<=end and c["high"]>=c["low"]: data[ts]=c; stamps.append(ts)
            except (KeyError,TypeError,ValueError): pass
        if not stamps: break
        nxt=max(stamps)+step
        if nxt<=cursor: raise RuntimeError(f"Pagination stalled: {interval} {cursor}")
        cursor=nxt; pages+=1
        if pages>100: raise RuntimeError("Too many data pages")
        time.sleep(.10)
    now=int(time.time())
    out=[data[k] for k in sorted(data) if data[k]["time"]+step<=now]
    expected=int((end-start)/step)
    if len(out)<expected*.70:
        raise RuntimeError(f"Incomplete {interval} data: {len(out)} candles; expected about {expected}. Refusing to report a backtest.")
    return out

def pivots(cs):
    hs=[]; ls=[]
    for i in range(LEFT,len(cs)-RIGHT):
        hi=cs[i]["high"]; lo=cs[i]["low"]
        if hi>max(cs[j]["high"] for j in range(i-LEFT,i)) and hi>=max(cs[j]["high"] for j in range(i+1,i+RIGHT+1)):
            hs.append({"idx":i,"price":hi,"confirm":i+RIGHT})
        if lo<min(cs[j]["low"] for j in range(i-LEFT,i)) and lo<=min(cs[j]["low"] for j in range(i+1,i+RIGHT+1)):
            ls.append({"idx":i,"price":lo,"confirm":i+RIGHT})
    return hs,ls

def nds_direction(cs, hs_all, ls_all, upto):
    # Keep the full 30-day pivot history. The 48-hour NDS age limit applies
    # to the latest confirmed pullback-2, not to every earlier node in the structure.
    hs=[p for p in hs_all if p["confirm"]<=upto]
    ls=[p for p in ls_all if p["confirm"]<=upto]
    candidates=[]
    # Bull: START low, F1 high, 1 low, F2 higher high, 2 lower low.
    for f1 in hs:
        lo_idx=max(0,f1["idx"]-MAX_AGE_H4)
        starts=range(lo_idx,f1["idx"])
        if f1["idx"]<=lo_idx: continue
        si=min(starts,key=lambda i:cs[i]["low"]); sp=cs[si]["low"]
        if any(cs[j]["low"]<sp for j in range(max(lo_idx,si-START_EXTREME),min(upto+1,si+START_EXTREME+1)) if j!=si): continue
        for one in ls:
            if one["idx"]<=f1["idx"]: continue
            for f2 in hs:
                if f2["idx"]<=one["idx"] or f2["price"]<=f1["price"]: continue
                for two in ls:
                    if two["idx"]<=f2["idx"] or two["price"]>=one["price"]: continue
                    if upto-two["confirm"]>MAX_AGE_H4: continue
                    if cs[si]["low"]>min(x["low"] for x in cs[si:two["idx"]+1]): continue
                    candidates.append((two["confirm"],f2["idx"],"LONG"))
    # Bear: START high, F1 low, 1 high, F2 lower low, 2 higher high.
    for f1 in ls:
        lo_idx=max(0,f1["idx"]-MAX_AGE_H4)
        if f1["idx"]<=lo_idx: continue
        si=max(range(lo_idx,f1["idx"]),key=lambda i:cs[i]["high"]); sp=cs[si]["high"]
        if any(cs[j]["high"]>sp for j in range(max(lo_idx,si-START_EXTREME),min(upto+1,si+START_EXTREME+1)) if j!=si): continue
        for one in hs:
            if one["idx"]<=f1["idx"]: continue
            for f2 in ls:
                if f2["idx"]<=one["idx"] or f2["price"]>=f1["price"]: continue
                for two in hs:
                    if two["idx"]<=f2["idx"] or two["price"]<=one["price"]: continue
                    if upto-two["confirm"]>MAX_AGE_H4: continue
                    if cs[si]["high"]<max(x["high"] for x in cs[si:two["idx"]+1]): continue
                    candidates.append((two["confirm"],f2["idx"],"SHORT"))
    return max(candidates,key=lambda x:(x[0],x[1]))[2] if candidates else "NEUTRAL"

def h4_states(h4):
    hs,ls=pivots(h4); states=[]
    for i,c in enumerate(h4):
        states.append((c["time"]+14400,nds_direction(h4,hs,ls,i)))
    return states

def direction_at(states,ts):
    d="NEUTRAL"
    for close,state in states:
        if close<=ts: d=state
        else: break
    return d

def stats(pos,side,mark):
    q=sum(x["qty"] for x in pos); avg=sum(x["price"]*x["qty"] for x in pos)/q
    gross=sum(((mark-x["price"]) if side=="LONG" else (x["price"]-mark))*x["qty"] for x in pos)
    entry_notional=sum(x["price"]*x["qty"] for x in pos); exit_notional=mark*q
    costs=(entry_notional+exit_notional)*COST_SIDE_PCT/100
    return {"qty":q,"avg":avg,"gross":gross,"costs":costs,"net":gross-costs,
            "entry_notional":entry_notional,"margin":entry_notional/LEVERAGE}

def finish(active,candle,reason,gap):
    z=stats(active["pos"],active["side"],candle["close"])
    return {"gap_pct":gap,"direction":active["side"],
      "start_utc":datetime.fromtimestamp(active["start"],timezone.utc).isoformat(),
      "end_utc":datetime.fromtimestamp(candle["time"],timezone.utc).isoformat(),
      "hours":(candle["time"]-active["start"])/3600,"entries":len(active["pos"]),
      "avg_entry":z["avg"],"exit":candle["close"],"qty_btc":z["qty"],
      "gross_usd":z["gross"],"cost_usd":z["costs"],"net_usd":z["net"],
      "max_dd_usd":active["max_dd"],"max_margin_usd":active["max_margin"],
      "margin_call":active["margin_call"],"reason":reason}

def run_one(candles,gap,side,max_adds,net_target_pct,max_hours):
    balance=START_BALANCE; active=None; trades=[]; peak_equity=START_BALANCE
    account_stopped=False; stopout_reason=None; stopout_time=None
    max_account_dd=0.0; max_entries=0; q=LOT*BTC_PER_LOT; step=gap/100
    for c in candles:
        ts=c["time"]; px=c["close"]
        if active is None:
            if account_stopped:
                break
            first_notional=px*q
            first_margin=first_notional/LEVERAGE
            if first_margin>balance:
                account_stopped=True; stopout_reason="INSUFFICIENT_INITIAL_MARGIN"
                stopout_time=datetime.fromtimestamp(ts,timezone.utc).isoformat()
                break
            active={"side":side,"start":ts,"pos":[{"price":px,"qty":q}],"last_add":px,
                    "max_dd":0.0,"max_margin":first_margin,"margin_call":False,
                    "fixed_entry_notional":first_notional}
            max_entries=max(max_entries,1)
        # Process adverse additions before target checks. Each leg keeps the same
        # USD notional, but an add is allowed only if equity covers its extra initial margin.
        while len(active["pos"])-1<max_adds:
            level=active["last_add"]*(1-step if side=="LONG" else 1+step)
            touched=c["low"]<=level if side=="LONG" else c["high"]>=level
            if not touched: break
            before=stats(active["pos"],side,level)
            add_qty=active["fixed_entry_notional"]/level
            used_margin=before["entry_notional"]/LEVERAGE
            add_margin=(level*add_qty)/LEVERAGE
            equity_at_add=balance+before["net"]
            free_margin=equity_at_add-used_margin
            if free_margin<add_margin:
                # Insufficient free margin blocks this add; it is not itself a liquidation.
                break
            active["pos"].append({"price":level,"qty":add_qty})
            active["last_add"]=level
            active["max_margin"]=max(active["max_margin"],used_margin+add_margin)
            max_entries=max(max_entries,len(active["pos"]))
            if len(active["pos"])>=100:
                break
        # Account-wide equity and maintenance-margin stop-out check at the adverse
        # intrabar extreme. If stop-out occurs, liquidate there and never trade again.
        adverse=c["low"] if side=="LONG" else c["high"]
        z_adverse=stats(active["pos"],side,adverse)
        adverse_equity=balance+z_adverse["net"]
        maintenance_required=z_adverse["entry_notional"]/LEVERAGE*MAINTENANCE_RATE
        if adverse_equity<=maintenance_required or adverse_equity<=0:
            # Solve the exact mark price where equity reaches maintenance margin.
            # If the candle opens beyond that threshold, use the worse opening price
            # to represent a gap through the stop-out level.
            q_total=z_adverse["qty"]
            entry_value=sum(x["price"]*x["qty"] for x in active["pos"])
            entry_notional=z_adverse["entry_notional"]
            cost_rate=COST_SIDE_PCT/100
            if side=="LONG":
                stop_price=(maintenance_required-balance+entry_value+entry_notional*cost_rate)/(q_total*(1-cost_rate))
                liquidation_price=min(c["open"],stop_price) if c["open"]<stop_price else stop_price
            else:
                stop_price=(balance+entry_value-entry_notional*cost_rate-maintenance_required)/(q_total*(1+cost_rate))
                liquidation_price=max(c["open"],stop_price) if c["open"]>stop_price else stop_price
            if liquidation_price<=0:
                liquidation_price=adverse
            tc=dict(c); tc["close"]=liquidation_price
            z_liq=stats(active["pos"],side,liquidation_price)
            liquidation_equity=balance+z_liq["net"]
            peak_equity=max(peak_equity,START_BALANCE)
            dd=max(0.0,peak_equity-liquidation_equity)
            max_account_dd=max(max_account_dd,dd)
            active["max_dd"]=max(active["max_dd"],dd)
            t=finish(active,tc,"ACCOUNT_STOP_OUT",gap); t["margin_call"]=True
            trades.append(t); balance+=t["net_usd"]
            account_stopped=True; stopout_reason="MAINTENANCE_MARGIN_STOP_OUT"
            stopout_time=datetime.fromtimestamp(ts,timezone.utc).isoformat()
            active=None
            break
        floating=adverse_equity
        peak_equity=max(peak_equity,floating)
        dd=max(0.0,peak_equity-floating)
        max_account_dd=max(max_account_dd,dd)
        active["max_dd"]=max(active["max_dd"],dd)
        z=stats(active["pos"],side,px)
        wanted=z["entry_notional"]*net_target_pct/100
        delta=(wanted+z["costs"])/z["qty"]
        target=z["avg"]+delta if side=="LONG" else z["avg"]-delta
        hit=c["high"]>=target if side=="LONG" else c["low"]<=target
        if hit:
            tc=dict(c); tc["close"]=target
            t=finish(active,tc,"NET_PROFIT_TARGET",gap)
            trades.append(t); balance+=t["net_usd"]; active=None
            if balance<=0:
                account_stopped=True; stopout_reason="ACCOUNT_BALANCE_DEPLETED"
                stopout_time=datetime.fromtimestamp(ts,timezone.utc).isoformat()
                break
            continue
        if ts-active["start"]>=max_hours*3600:
            t=finish(active,c,f"{max_hours}H_TIME_LIMIT",gap)
            trades.append(t); balance+=t["net_usd"]; active=None
            if balance<=0:
                account_stopped=True; stopout_reason="ACCOUNT_BALANCE_DEPLETED"
                stopout_time=datetime.fromtimestamp(ts,timezone.utc).isoformat()
                break
    opened=None; ending_equity=balance
    if active:
        z=stats(active["pos"],side,candles[-1]["close"])
        ending_equity=balance+z["net"]
        opened={"direction":side,"entries":len(active["pos"]),"avg_entry":z["avg"],
                "last_price":candles[-1]["close"],"floating_net_usd":z["net"],
                "age_hours":(candles[-1]["time"]-active["start"])/3600,
                "margin_call":False}
    wins=sum(t["net_usd"]>0 for t in trades); n=len(trades)
    durations=[t["hours"] for t in trades]
    summary={"direction":side,"max_hold_hours":max_hours,"gap_pct":gap,"net_target_pct":net_target_pct,"max_adds":max_adds,"closed_baskets":n,"wins":wins,"losses":n-wins,
      "win_rate_pct":round(wins/n*100,2) if n else 0,
      "closed_within_24h_pct":round(sum(t["hours"]<=24 for t in trades)/n*100,2) if n else 0,
      "avg_hours":round(sum(durations)/len(durations),2) if durations else None,
      "net_pnl_usd":round(sum(t["net_usd"] for t in trades),4),
      "ending_balance_usd":round(balance,4),"ending_equity_usd":round(ending_equity,4),
      "max_drawdown_usd":round(max_account_dd,4),
      "max_entries":max((t["entries"] for t in trades),default=max_entries),
      "margin_call_baskets":sum(t["margin_call"] for t in trades),
      "account_stopped":account_stopped,"stopout_reason":stopout_reason,
      "stopout_time_utc":stopout_time,"open_basket":opened}
    return summary,trades

def main():
    end=int(time.time()); start=end-DAYS*86400
    print(f"BTC NDS averaging backtest v{VERSION}; period={DAYS} days; PAPER ONLY")
    h4=fetch("4h",240,start-20*86400,end); m5=fetch("5m",5,start,end)
    if len(h4)<100 or len(m5)<5000: raise RuntimeError(f"Insufficient candles: H4={len(h4)}, M5={len(m5)}")
    summaries=[]; trades_all=[]
    # No overall direction filter: compare independent LONG-only and SHORT-only runs.
    for side in ("LONG","SHORT"):
        for max_hours in MAX_HOLD_HOURS_LIST:
            for gap in GAPS:
                for target_pct in NET_TARGET_PCTS:
                    for max_adds in MAX_ADDS_LIST:
                        summary,trades=run_one(m5,gap,side,max_adds,target_pct,max_hours); summaries.append(summary); trades_all.extend(trades)
                print(json.dumps(summary,ensure_ascii=False))
    summaries.sort(key=lambda x:(x["win_rate_pct"],x["net_pnl_usd"]),reverse=True)
    with (OUT/"gap_comparison.csv").open("w",newline="",encoding="utf-8") as f:
        w=csv.DictWriter(f,fieldnames=list(summaries[0])); w.writeheader(); w.writerows(summaries)
    with (OUT/"basket_trades.csv").open("w",newline="",encoding="utf-8") as f:
        fields=sorted({k for x in trades_all for k in x}); w=csv.DictWriter(f,fieldnames=fields); w.writeheader(); w.writerows(trades_all)
    report={"version":VERSION,"symbol":SYMBOL,"days":DAYS,
      "data":{"h4_candles":len(h4),"m5_candles":len(m5),
        "first_m5_utc":datetime.fromtimestamp(m5[0]["time"],timezone.utc).isoformat(),
        "last_m5_utc":datetime.fromtimestamp(m5[-1]["time"],timezone.utc).isoformat()},
      "account":{"balance_usd":START_BALANCE,"balance_cents":10000,"first_entry_lot_reference":LOT,
        "assumed_btc_per_lot":BTC_PER_LOT,"assumed_leverage":LEVERAGE,
        "fixed_margin_per_entry_usd":round(m5[0]["close"]*LOT*BTC_PER_LOT/LEVERAGE,6),
        "entry_notional_per_leg_usd":round(m5[0]["close"]*LOT*BTC_PER_LOT,6),
        "quantity_rule":"BTC quantity recalculated per add so each leg keeps the same USD notional and initial margin."},
      "assumptions":{"add_gaps_pct":GAPS,"gap_reference":"Each add is the configured adverse percentage from the immediately previous add price (compounded).","net_target_pcts":NET_TARGET_PCTS,"max_hold_hours_tested":MAX_HOLD_HOURS_LIST,"margin_rule":"Fixed USD margin per leg; BTC quantity recalculated at each add price.","account_stopout_rule":"Liquidate at the adverse intrabar extreme when equity is at or below 50% maintenance margin; permanently stop that simulation. Insufficient free margin blocks an add but is not itself a liquidation.","max_additional_entries_tested":MAX_ADDS_LIST,
        "estimated_cost_per_side_pct":COST_SIDE_PCT,"max_hold_hours_tested":MAX_HOLD_HOURS_LIST,
        "direction":"No overall trend filter; independent always-LONG and always-SHORT variants.",
        "paper_only":True,"contract_size_and_costs_must_be_verified_with_broker":True},
      "ranked_results":summaries}
    (OUT/"report.json").write_text(json.dumps(report,indent=2,ensure_ascii=False),encoding="utf-8")
    lines=["# BTC NDS averaging backtest",
      f"- Period: {report['data']['first_m5_utc']} to {report['data']['last_m5_utc']}",
      f"- Candles: H4={len(h4)}, M5={len(m5)}",
      "- Account: $100 (10,000 cents); first-leg reference 0.01 lot",
      f"- Fixed margin per leg: approximately ${report['account']['fixed_margin_per_entry_usd']:.4f}",
      f"- Add spacing grid: {GAPS}% adverse from the immediately previous entry price (compounded), not from the first entry",
      "- Direction: no H4 trend filter; LONG-only and SHORT-only tested independently",
      f"- Basket net-target grid: {NET_TARGET_PCTS}%; maximum holding periods tested: {MAX_HOLD_HOURS_LIST} hours",
      f"- Modeled transaction cost: {COST_SIDE_PCT:.3f}% per side","",
      "| Hold (h) | Gap | Net target | Max adds | Baskets | Wins | Win rate | Within 24h | Avg hours | Net PnL | End balance | End equity | Max DD | Max entries | Margin calls |",
      "|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for x in summaries:
        lines.append(f"| {x['max_hold_hours']} | {x['gap_pct']:.2f}% | {x['net_target_pct']:.2f}% | {x['max_adds']} | {x['closed_baskets']} | {x['wins']} | {x['win_rate_pct']:.2f}% | {x['closed_within_24h_pct']:.2f}% | {x['avg_hours']} | ${x['net_pnl_usd']:.2f} | ${x['ending_balance_usd']:.2f} | ${x['ending_equity_usd']:.2f} | ${x['max_drawdown_usd']:.2f} | {x['max_entries']} | {x['margin_call_baskets']} |")
    lines += ["","## Assumptions and limitations",
      "- Kraken Futures PF_XBTUSD is a BTC price proxy, not LiteFinance historical execution data.",
      "- First entry uses 0.01 lot as reference; subsequent BTC quantities are recalculated to keep USD notional and margin fixed.",
      "- Assumed contract size: 1 BTC per lot; verify BTCUSD specification in MT5.",
      "- Assumed leverage 1:50 and modeled transaction costs 0.04% per side; actual spread, commission, swaps and margin rules can change results.",
      "- A basket closes at net-profit target, account-level maintenance-margin stop-out, or selected 24h/168h time limit; after stop-out no further baskets are opened.",
      "- Open basket at data end is reported separately; ending equity includes its floating PnL, while ending balance is realized cash.",
      "- OHLC intrabar ambiguity is resolved conservatively: adverse additions and maintenance stop-out are checked before profit target."]
    (OUT/"report.md").write_text("\n".join(lines)+"\n",encoding="utf-8")
    print("\n"+"\n".join(lines)); print(f"Artifacts: {OUT}/")

if __name__=="__main__": main()
