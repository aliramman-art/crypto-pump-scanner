#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""NDS 1-2 closure study with exhaustive ND1/ND2 events.

Pivot rule: strict 1-left/1-right wick pivots.
SHORT: a LOW_PAIR (node2 below node1) must exist before ND1 and remain
unclosed through ND2. Anchor is the latest swing high after target node2
and before ND1. ND1 is the first later swing high below that anchor.
ND2 is the next later swing high below ND1. Stop = ND1; target = target node2.
LONG is the exact mirror using HIGH_PAIR and swing lows.
All eligible ND sequences in the sample are recorded. Same-candle target/stop
touches are classified as ambiguous. Research only; not a trading signal.
"""
import os, time, json, logging
from datetime import datetime, timezone
from pathlib import Path
import requests
import pandas as pd

BASE = "https://futures.kraken.com/api/charts/v1/trade"
MARKETS = {"GOLD": "PF_XAUUSD", "BTC": "PF_XBTUSD"}
TIMEFRAMES = {"M1": "1min", "M5": "5min", "M15": "15min", "H1": "1h"}
MINUTES = {"M1": 1, "M5": 5, "M15": 15, "H1": 60}
DAYS = int(os.getenv("LOOKBACK_DAYS", "30"))
OUT = Path("nds_12_closure_study")
OUT.mkdir(exist_ok=True)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
S = requests.Session()
S.headers["User-Agent"] = "NDS-12-Closure-Study/3.0"

def fetch_m1(symbol):
    end = int(datetime.now(timezone.utc).timestamp())
    start = end - DAYS * 86400
    cursor, rows = start, []
    while cursor < end:
        stop = min(cursor + 600 * 60, end)
        r = S.get(f"{BASE}/{symbol}/1m", params={"from": cursor, "to": stop, "count": 700}, timeout=35)
        r.raise_for_status()
        payload = r.json()
        batch = payload.get("candles", payload.get("data", []))
        if not isinstance(batch, list):
            raise RuntimeError(f"Unexpected candle response for {symbol}: {str(payload)[:300]}")
        rows.extend(batch)
        cursor = stop
        time.sleep(0.12)
    parsed = []
    for c in rows:
        try:
            raw = int(c["time"])
            ts = raw // 1000 if raw > 10_000_000_000 else raw
            parsed.append((pd.to_datetime(ts, unit="s", utc=True), float(c["open"]),
                           float(c["high"]), float(c["low"]), float(c["close"])))
        except (KeyError, TypeError, ValueError):
            continue
    df = pd.DataFrame(parsed, columns=["time","open","high","low","close"])
    if df.empty:
        raise RuntimeError(f"No candles returned for {symbol}")
    df = df.drop_duplicates("time").sort_values("time").set_index("time")
    return df[df.index + pd.Timedelta(minutes=1) <= pd.Timestamp.now(tz="UTC")]

def resample(df, rule):
    if rule == "1min":
        return df.copy()
    return df.resample(rule, label="left", closed="left").agg(
        {"open":"first","high":"max","low":"min","close":"last"}).dropna()

def pivots(df):
    out, h, l, idx = [], df.high.to_numpy(), df.low.to_numpy(), df.index
    for i in range(1, len(df)-1):
        if h[i] > h[i-1] and h[i] > h[i+1]:
            out.append({"kind":"H","i":i,"time":idx[i],"price":float(h[i])})
        if l[i] < l[i-1] and l[i] < l[i+1]:
            out.append({"kind":"L","i":i,"time":idx[i],"price":float(l[i])})
    return sorted(out, key=lambda x:(x["i"], x["kind"]))

def pct(a,b):
    return (b-a)/a*100 if a else 0.0

def basic_pairs(df, market, tf):
    ps=pivots(df); result=[]
    highs=[p for p in ps if p["kind"]=="H"]; lows=[p for p in ps if p["kind"]=="L"]
    for side, seq, valid in [
        ("LOW_PAIR",lows,lambda a,b:b["price"]<a["price"]),
        ("HIGH_PAIR",highs,lambda a,b:b["price"]>a["price"])
    ]:
        for j in range(1,len(seq)):
            a,b=seq[j-1],seq[j]
            if not valid(a,b): continue
            closes=[p for p in seq[j+1:] if (p["price"]<b["price"] if side=="LOW_PAIR" else p["price"]>b["price"])]
            cp=min(closes,key=lambda p:p["i"]) if closes else None
            result.append({"market":market,"timeframe":tf,"structure":side,
                "node1_time":a["time"].isoformat(),"node1":a["price"],
                "node2_time":b["time"].isoformat(),"node2":b["price"],
                "closed":bool(cp),"closure_time":cp["time"].isoformat() if cp else "",
                "closure_price":cp["price"] if cp else None,
                "minutes_open":round(((cp["time"] if cp else df.index[-1])-b["time"]).total_seconds()/60,2),
                "closure_event":"EXTENSION_THROUGH_NODE_2" if cp else "STILL_OPEN_AT_SAMPLE_END"})
    return result

def exact_nd_events(df, market, tf):
    ps=pivots(df)
    highs=[p for p in ps if p["kind"]=="H"]
    lows=[p for p in ps if p["kind"]=="L"]
    rows=[]
    # Enumerate each possible ND1/ND2 pair from each anchor. Then attach the
    # most recent eligible pre-ND1 target pair that was still open at ND2.
    for side, targets, anchors in [("SHORT",lows,highs),("LONG",highs,lows)]:
        pair_type="LOW_PAIR" if side=="SHORT" else "HIGH_PAIR"
        pair_ok=(lambda a,b:b["price"]<a["price"]) if side=="SHORT" else (lambda a,b:b["price"]>a["price"])
        nd_ok=(lambda a,b:b["price"]<a["price"]) if side=="SHORT" else (lambda a,b:b["price"]>a["price"])
        seen=set()
        for ai, anchor in enumerate(anchors):
            later=[p for p in anchors[ai+1:]]
            nd1=next((p for p in later if nd_ok(anchor,p)),None)
            if nd1 is None: continue
            nd2=next((p for p in anchors if p["i"]>nd1["i"] and nd_ok(nd1,p)),None)
            if nd2 is None: continue
            key=(anchor["i"],nd1["i"],nd2["i"])
            if key in seen: continue
            # Only the latest anchor preceding ND1 can define this sequence.
            eligible_pairs=[]
            for j in range(1,len(targets)):
                n1,n2=targets[j-1],targets[j]
                if not pair_ok(n1,n2) or not (n2["i"]<nd1["i"]): continue
                intervening=[p for p in targets if n2["i"]<p["i"]<=nd2["i"] and
                    (p["price"]<n2["price"] if side=="SHORT" else p["price"]>n2["price"])]
                if intervening: continue
                eligible_anchors=[p for p in anchors if n2["i"]<p["i"]<nd1["i"]]
                if not eligible_anchors: continue
                latest_anchor=max(eligible_anchors,key=lambda p:p["i"])
                if latest_anchor["i"]!=anchor["i"]: continue
                eligible_pairs.append((n2["i"],n1,n2))
            if not eligible_pairs: continue
            _,n1,n2=max(eligible_pairs,key=lambda x:x[0])
            # ND1 is the stop. If price has already crossed it after the ND1
            # pivot and before ND2 is confirmed, the setup never becomes valid.
            between=df.iloc[nd1["i"]+1:nd2["i"]+1]
            pre_entry_stop=(between["high"]>=nd1["price"]).any() if side=="SHORT" else (between["low"]<=nd1["price"]).any()
            if pre_entry_stop: continue
            # Enter after ND2 pivot confirmation (one right-hand candle).
            entry_i=nd2["i"]+1
            if entry_i>=len(df): continue
            post=df.iloc[entry_i:]
            if side=="SHORT":
                target_hits=post[post["low"]<=n2["price"]]
                stop_hits=post[post["high"]>=nd1["price"]]
            else:
                target_hits=post[post["high"]>=n2["price"]]
                stop_hits=post[post["low"]<=nd1["price"]]
            th=target_hits.index[0] if len(target_hits) else None
            sh=stop_hits.index[0] if len(stop_hits) else None
            if th is not None and sh is not None and th==sh:
                outcome="AMBIGUOUS_SAME_CANDLE"; outcome_time=th
            elif th is not None and (sh is None or th<sh):
                outcome="TARGET_NODE2_FIRST"; outcome_time=th
            elif sh is not None:
                outcome="STOP_ND1_FIRST"; outcome_time=sh
            else:
                outcome="UNRESOLVED_AT_SAMPLE_END"; outcome_time=None
            end_i=df.index.get_loc(outcome_time) if outcome_time is not None else len(df)-1
            bars_elapsed=end_i-entry_i
            stop_distance=abs(pct(nd2["price"],nd1["price"]))
            target_distance=abs(pct(nd2["price"],n2["price"]))
            rows.append({
                "market":market,"timeframe":tf,"direction":side,"target_structure":pair_type,
                "target_node1_time":n1["time"].isoformat(),"target_node1":n1["price"],
                "target_node2_time":n2["time"].isoformat(),"target_node2":n2["price"],
                "anchor_time":anchor["time"].isoformat(),"anchor_price":anchor["price"],
                "nd1_time":nd1["time"].isoformat(),"nd1_price":nd1["price"],
                "nd2_time":nd2["time"].isoformat(),"nd2_price":nd2["price"],
                "entry_confirmation_time":df.index[entry_i].isoformat(),
                "stop_price_nd1":nd1["price"],"target_price_node2":n2["price"],
                "target_open_at_nd1_nd2":True,"outcome":outcome,
                "outcome_time":outcome_time.isoformat() if outcome_time is not None else "",
                "bars_from_entry_to_outcome":int(bars_elapsed),
                "minutes_from_entry_to_outcome":round(bars_elapsed*MINUTES[tf],2),
                "target_distance_pct_from_entry":round(target_distance,4),
                "stop_distance_pct_from_entry":round(stop_distance,4),
                "sample_end":df.index[-1].isoformat()})
            seen.add(key)
    return rows

def summarize(exact):
    cols=["market","timeframe","direction","events","target_first","stop_first","ambiguous","unresolved","target_first_pct","median_bars_to_outcome"]
    if exact.empty: return pd.DataFrame(columns=cols)
    summary=exact.groupby(["market","timeframe","direction"]).agg(
        events=("outcome","count"),
        target_first=("outcome",lambda s:int((s=="TARGET_NODE2_FIRST").sum())),
        stop_first=("outcome",lambda s:int((s=="STOP_ND1_FIRST").sum())),
        ambiguous=("outcome",lambda s:int((s=="AMBIGUOUS_SAME_CANDLE").sum())),
        unresolved=("outcome",lambda s:int((s=="UNRESOLVED_AT_SAMPLE_END").sum())),
        median_bars_to_outcome=("bars_from_entry_to_outcome","median")).reset_index()
    summary["target_first_pct"]=(summary["target_first"]/summary["events"]*100).round(2)
    summary["median_bars_to_outcome"]=summary["median_bars_to_outcome"].round(1)
    return summary

def main():
    all_basic=[]; all_exact=[]
    for market,symbol in MARKETS.items():
        logging.info("Downloading %s (%s), last %s days",market,symbol,DAYS)
        m1=fetch_m1(symbol)
        logging.info("%s: %s M1 candles from %s to %s",market,len(m1),m1.index[0],m1.index[-1])
        for tf,rule in TIMEFRAMES.items():
            frame=resample(m1,rule)
            b=basic_pairs(frame,market,tf); e=exact_nd_events(frame,market,tf)
            all_basic.extend(b); all_exact.extend(e)
            logging.info("%s %s: %s basic pairs | %s valid ND sequences",market,tf,len(b),len(e))
    basic=pd.DataFrame(all_basic); exact=pd.DataFrame(all_exact)
    basic.to_csv(OUT/"all_structures.csv",index=False)
    if basic.empty:
        basic_summary=pd.DataFrame()
    else:
        basic_summary=basic.groupby(["market","timeframe","structure"]).agg(
            total=("node2","count"),closed=("closed","sum"),
            still_open=("closed",lambda s:int((~s).sum())),
            median_minutes_open=("minutes_open","median")).reset_index()
        basic_summary["closed_pct"]=(basic_summary["closed"]/basic_summary["total"]*100).round(2)
    basic_summary.to_csv(OUT/"summary.csv",index=False)
    exact.to_csv(OUT/"exact_nd_events.csv",index=False)
    exact_summary=summarize(exact)
    exact_summary.to_csv(OUT/"exact_nd_summary.csv",index=False)
    totals={
      "events":int(len(exact)),
      "target_first":int((exact["outcome"]=="TARGET_NODE2_FIRST").sum()) if not exact.empty else 0,
      "stop_first":int((exact["outcome"]=="STOP_ND1_FIRST").sum()) if not exact.empty else 0,
      "ambiguous":int((exact["outcome"]=="AMBIGUOUS_SAME_CANDLE").sum()) if not exact.empty else 0,
      "unresolved":int((exact["outcome"]=="UNRESOLVED_AT_SAMPLE_END").sum()) if not exact.empty else 0}
    totals["target_first_pct_excluding_unresolved"] = round(
      totals["target_first"]/(totals["target_first"]+totals["stop_first"]+totals["ambiguous"])*100,2
    ) if totals["target_first"]+totals["stop_first"]+totals["ambiguous"] else None
    report={"generated_utc":datetime.now(timezone.utc).isoformat(),"lookback_days":DAYS,
      "markets":MARKETS,"timeframes":list(TIMEFRAMES),
      "pivot_rule":"strict 1-left/1-right wick pivot",
      "sequence_rule":"All unique valid ND1/ND2 sequences are enumerated. The latest eligible 1-2 target pair before ND1 must remain unclosed through ND2.",
      "trade_rule":"Entry after ND2 pivot confirmation; stop exactly at ND1 price; target exactly at node2 of the saved pre-ND1 open pair. If ND1 is crossed before entry, discard the setup.",
      "outcome_rule":"After entry, first candle touching target node2 or stop ND1 decides outcome. If both are touched in the same candle, classify as ambiguous.",
      "basic_structure_count":len(basic),"exact_nd_sequence_count":len(exact),
      "overall_outcomes":totals,"exact_nd_summary":exact_summary.to_dict(orient="records")}
    (OUT/"report.json").write_text(json.dumps(report,ensure_ascii=False,indent=2,default=str),encoding="utf-8")
    print("\n=== NDS EXACT 1-2 / ND1-ND2 STUDY v3 ===")
    print(f"Period: last {DAYS} days | Basic structures: {len(basic)} | All valid ND sequences: {len(exact)}")
    print("\n-- Outcomes: TP=node2, SL=ND1 --")
    print(json.dumps(totals,ensure_ascii=False,indent=2))
    print(exact_summary.to_string(index=False) if not exact_summary.empty else "No valid ND1/ND2 sequences found.")
    print("\nFiles saved to",OUT)

if __name__=="__main__":
    main()
