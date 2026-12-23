#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""NDS 1-2 closure study with explicit ND1/ND2 sequencing.

Pivot rule: strict 1-left/1-right wick pivots.
For a LOW_PAIR target (two consecutive swing lows, node2 < node1):
  anchor = last swing high after node2 and before ND1;
  ND1 = first later swing high below anchor;
  ND2 = next swing high below ND1.
For a HIGH_PAIR target, the logic is mirrored with swing lows.
A target is eligible only if it was formed before ND1 and remains unclosed
through ND2. After ND2, compare target-node2 touch against anchor invalidation.
This is a research study, not a trading signal.
"""
import os, time, json, logging
from datetime import datetime, timezone
from pathlib import Path
import requests
import pandas as pd

BASE = "https://futures.kraken.com/api/charts/v1/trade"
MARKETS = {"GOLD": "PF_XAUUSD", "BTC": "PF_XBTUSD"}
TIMEFRAMES = {"M1": "1min", "M5": "5min", "M15": "15min", "H1": "1h"}
DAYS = int(os.getenv("LOOKBACK_DAYS", "30"))
OUT = Path("nds_12_closure_study")
OUT.mkdir(exist_ok=True)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
S = requests.Session()
S.headers["User-Agent"] = "NDS-12-Closure-Study/2.0"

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
    for side, seq, opp, valid in [
        ("LOW_PAIR",lows,highs,lambda a,b:b["price"]<a["price"]),
        ("HIGH_PAIR",highs,lows,lambda a,b:b["price"]>a["price"])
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
    ps=pivots(df); highs=[p for p in ps if p["kind"]=="H"]; lows=[p for p in ps if p["kind"]=="L"]
    rows=[]
    # Each historical pair is tested independently. The target must predate ND1 and survive until ND2.
    for side, targets, anchors in [("SHORT",lows,highs),("LONG",highs,lows)]:
        pair_type="LOW_PAIR" if side=="SHORT" else "HIGH_PAIR"
        pair_ok=(lambda a,b:b["price"]<a["price"]) if side=="SHORT" else (lambda a,b:b["price"]>a["price"])
        nd_ok=(lambda a,b:b["price"]<a["price"]) if side=="SHORT" else (lambda a,b:b["price"]>a["price"])
        for j in range(1,len(targets)):
            n1,n2=targets[j-1],targets[j]
            if not pair_ok(n1,n2): continue
            # Find all possible anchors after node2; latest one defines the local trend reference.
            later_anchors=[p for p in anchors if p["i"]>n2["i"]]
            for anchor in later_anchors:
                after_anchor=[p for p in anchors if p["i"]>anchor["i"]]
                nd1=next((p for p in after_anchor if (p["price"]<anchor["price"] if side=="SHORT" else p["price"]>anchor["price"])),None)
                if nd1 is None: continue
                nd2=next((p for p in after_anchor if p["i"]>nd1["i"] and nd_ok(nd1,p)),None)
                if nd2 is None: continue
                # Anchor must be the last opposing pivot before ND1.
                prior=[p for p in anchors if n2["i"]<p["i"]<nd1["i"]]
                if not prior or prior[-1]["i"]!=anchor["i"]: continue
                # Pair must still be open at ND1 and ND2.
                invalid_before=[p for p in targets if n2["i"]<p["i"]<=nd2["i"] and
                    (p["price"]<n2["price"] if side=="SHORT" else p["price"]>n2["price"])]
                if invalid_before: continue
                # Find the first target touch and the first break of the trend anchor after ND2.
                post=df.iloc[nd2["i"]+1:]
                if post.empty: continue
                if side=="SHORT":
                    target_hits=post[post["low"]<=n2["price"]]
                    anchor_hits=post[post["high"]>anchor["price"]]
                else:
                    target_hits=post[post["high"]>=n2["price"]]
                    anchor_hits=post[post["low"]<anchor["price"]]
                th=target_hits.index[0] if len(target_hits) else None
                ah=anchor_hits.index[0] if len(anchor_hits) else None
                if th is not None and ah is not None and th==ah:
                    outcome="AMBIGUOUS_SAME_CANDLE"
                    outcome_time=th
                elif th is not None and (ah is None or th<ah):
                    outcome="TARGET_NODE2_REACHED_FIRST"; outcome_time=th
                elif ah is not None:
                    outcome="ANCHOR_BROKEN_ND_FAILED_FIRST"; outcome_time=ah
                else:
                    outcome="UNRESOLVED_AT_SAMPLE_END"; outcome_time=None
                # Count bars elapsed from ND2 confirmation to the event or sample end.
                end_idx=df.index.get_loc(outcome_time) if outcome_time is not None else len(df)-1
                bars_elapsed=end_idx-nd2["i"]
                rows.append({
                    "market":market,"timeframe":tf,"direction":side,"target_structure":pair_type,
                    "target_node1_time":n1["time"].isoformat(),"target_node1":n1["price"],
                    "target_node2_time":n2["time"].isoformat(),"target_node2":n2["price"],
                    "anchor_time":anchor["time"].isoformat(),"anchor_price":anchor["price"],
                    "nd1_time":nd1["time"].isoformat(),"nd1_price":nd1["price"],
                    "nd2_time":nd2["time"].isoformat(),"nd2_price":nd2["price"],
                    "target_open_at_nd1_nd2":True,"outcome":outcome,
                    "outcome_time":outcome_time.isoformat() if outcome_time is not None else "",
                    "bars_from_nd2_to_outcome":int(bars_elapsed),
                    "minutes_from_nd2_to_outcome":round(bars_elapsed*({"M1":1,"M5":5,"M15":15,"H1":60}[tf]),2),
                    "target_distance_pct_from_nd2":round(pct(nd2["price"],n2["price"]),4),
                    "anchor_distance_pct_from_nd2":round(pct(nd2["price"],anchor["price"]),4),
                    "sample_end":df.index[-1].isoformat()
                })
                # One target structure is paired with its first valid ND sequence only.
                break
    return rows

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
            logging.info("%s %s: %s basic pairs | %s exact ND sequences",market,tf,len(b),len(e))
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
    if exact.empty:
        exact_summary=pd.DataFrame(columns=["market","timeframe","direction","events","target_first","anchor_break_first","ambiguous","unresolved","target_first_pct","median_bars_to_outcome"])
    else:
        exact_summary=exact.groupby(["market","timeframe","direction"]).agg(
            events=("outcome","count"),
            target_first=("outcome",lambda s:int((s=="TARGET_NODE2_REACHED_FIRST").sum())),
            anchor_break_first=("outcome",lambda s:int((s=="ANCHOR_BROKEN_ND_FAILED_FIRST").sum())),
            ambiguous=("outcome",lambda s:int((s=="AMBIGUOUS_SAME_CANDLE").sum())),
            unresolved=("outcome",lambda s:int((s=="UNRESOLVED_AT_SAMPLE_END").sum())),
            median_bars_to_outcome=("bars_from_nd2_to_outcome","median")).reset_index()
        exact_summary["target_first_pct"]=(exact_summary["target_first"]/exact_summary["events"]*100).round(2)
        exact_summary["anchor_break_first_pct"]=(exact_summary["anchor_break_first"]/exact_summary["events"]*100).round(2)
        exact_summary["median_bars_to_outcome"]=exact_summary["median_bars_to_outcome"].round(1)
    exact_summary.to_csv(OUT/"exact_nd_summary.csv",index=False)
    report={"generated_utc":datetime.now(timezone.utc).isoformat(),"lookback_days":DAYS,
      "markets":MARKETS,"timeframes":list(TIMEFRAMES),
      "pivot_rule":"strict 1-left/1-right wick pivot",
      "exact_nd_definition":"SHORT: latest swing-high anchor after target LOW_PAIR; ND1 is first later lower swing high; ND2 is next lower swing high. LONG is mirrored using swing lows and target HIGH_PAIR. Target pair must predate ND1 and remain unclosed through ND2.",
      "post_nd2_outcomes":"First bar touching target node2 versus first bar breaking anchor; same-bar cases are ambiguous.",
      "basic_structure_count":len(basic),"exact_nd_sequence_count":len(exact),
      "exact_nd_summary":exact_summary.to_dict(orient="records")}
    (OUT/"report.json").write_text(json.dumps(report,ensure_ascii=False,indent=2,default=str),encoding="utf-8")
    print("\n=== NDS EXACT 1-2 / ND1-ND2 STUDY ===")
    print(f"Period: last {DAYS} days | Basic structures: {len(basic)} | Exact ND sequences: {len(exact)}")
    print("\n-- Exact ND outcomes --")
    print(exact_summary.to_string(index=False) if not exact_summary.empty else "No exact ND1/ND2 sequences found.")
    print("\nFiles saved to",OUT)

if __name__=="__main__":
    main()
