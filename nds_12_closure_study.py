#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""One-month NDS open 1-2 closure study for Kraken Futures XAU and BTC.
Paper research only. Downloads M1 candles in <=600-minute windows, resamples M5/M15/H1,
and reports how the latest open 1-2 structures are eventually closed.
"""
import os, time, json, logging
from datetime import datetime, timezone, timedelta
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
S.headers["User-Agent"] = "NDS-12-Closure-Study/1.0"

def fetch_m1(symbol):
    end = int(datetime.now(timezone.utc).timestamp())
    start = end - DAYS * 86400
    step = 600 * 60
    rows = []
    cursor = start
    while cursor < end:
        stop = min(cursor + step, end)
        url = f"{BASE}/{symbol}/1m"
        r = S.get(url, params={"from": cursor, "to": stop, "count": 700}, timeout=35)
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
    # Keep only completed minute bars.
    df = df[df.index + pd.Timedelta(minutes=1) <= pd.Timestamp.now(tz="UTC")]
    return df

def resample(df, rule):
    if rule == "1min":
        return df.copy()
    return df.resample(rule, label="left", closed="left").agg(
        {"open":"first","high":"max","low":"min","close":"last"}).dropna()

def pivots(df):
    out = []
    h, l = df.high.to_numpy(), df.low.to_numpy()
    idx = df.index
    for i in range(1, len(df)-1):
        if h[i] > h[i-1] and h[i] > h[i+1]:
            out.append({"kind":"H","i":i,"time":idx[i],"price":float(h[i])})
        if l[i] < l[i-1] and l[i] < l[i+1]:
            out.append({"kind":"L","i":i,"time":idx[i],"price":float(l[i])})
    return sorted(out, key=lambda x:x["i"])

def pct(a,b):
    return (b-a)/a*100 if a else 0.0

def analyze_tf(df, market, tf):
    ps = pivots(df)
    highs = [p for p in ps if p["kind"]=="H"]
    lows = [p for p in ps if p["kind"]=="L"]
    records = []
    # Candidate open low-pairs: two consecutive confirmed swing lows with a lower second low.
    # Candidate open high-pairs: two consecutive confirmed swing highs with a higher second high.
    for side, seq, relation, close_test in [
        ("LOW_PAIR", lows, lambda a,b:b["price"] < a["price"], lambda p,b:p["price"] < b["price"]),
        ("HIGH_PAIR", highs, lambda a,b:b["price"] > a["price"], lambda p,b:p["price"] > b["price"])
    ]:
        for j in range(1, len(seq)):
            one, two = seq[j-1], seq[j]
            if not relation(one,two):
                continue
            # A pair is open immediately after node 2 is confirmed; next same-side extreme beyond node 2 closes it.
            later_same = [p for p in seq[j+1:] if close_test(p,two)]
            later_opp = [p for p in (highs if side=="LOW_PAIR" else lows) if p["i"] > two["i"]]
            close_p = min(later_same, key=lambda p:p["i"]) if later_same else None
            first_opp = min(later_opp, key=lambda p:p["i"]) if later_opp else None
            # Find first confirmed opposite-side pair (ND-like) after node 2 and before closure.
            nd_kind = "ND1/ND2-like" if side=="LOW_PAIR" else "ND1/ND2-like"
            opp_seq = highs if side=="LOW_PAIR" else lows
            nd1 = nd2 = None
            for k in range(1, len(opp_seq)):
                a,b = opp_seq[k-1], opp_seq[k]
                if a["i"] > two["i"] and (close_p is None or b["i"] < close_p["i"]):
                    if (side=="LOW_PAIR" and b["price"] < a["price"]) or (side=="HIGH_PAIR" and b["price"] > a["price"]):
                        nd1,nd2=a,b
                        break
            end_p = close_p
            if end_p:
                event = "EXTENSION_THROUGH_NODE_2"
                duration = (end_p["time"] - two["time"]).total_seconds()/60
                distance = pct(two["price"], end_p["price"])
            else:
                event = "STILL_OPEN_AT_SAMPLE_END"
                duration = (df.index[-1] - two["time"]).total_seconds()/60
                distance = pct(two["price"], float(df.iloc[-1]["close"]))
            records.append({
                "market":market,"timeframe":tf,"structure":side,
                "node1_time":one["time"].isoformat(),"node1":one["price"],
                "node2_time":two["time"].isoformat(),"node2":two["price"],
                "closed":bool(close_p),"closure_time":end_p["time"].isoformat() if end_p else "",
                "closure_price":end_p["price"] if end_p else None,
                "closure_event":event,"minutes_open":round(duration,2),
                "move_from_node2_pct":round(distance,4),
                "opposite_nd_pair_before_close":bool(nd1 and nd2),
                "opposite_node1_time":nd1["time"].isoformat() if nd1 else "",
                "opposite_node2_time":nd2["time"].isoformat() if nd2 else "",
                "sample_end":df.index[-1].isoformat()
            })
    return records

def main():
    all_rows=[]
    for market,symbol in MARKETS.items():
        logging.info("Downloading %s (%s), last %s days", market,symbol,DAYS)
        m1=fetch_m1(symbol)
        logging.info("%s: %s M1 candles from %s to %s", market,len(m1),m1.index[0],m1.index[-1])
        for tf,rule in TIMEFRAMES.items():
            frame=resample(m1,rule)
            rows=analyze_tf(frame,market,tf)
            all_rows.extend(rows)
            logging.info("%s %s: %s candidate structures",market,tf,len(rows))
    detail=pd.DataFrame(all_rows)
    detail_path=OUT/"all_structures.csv"
    detail.to_csv(detail_path,index=False)
    if detail.empty:
        summary=pd.DataFrame(columns=["market","timeframe","structure","total","closed","still_open","closed_pct","nd_pair_before_close_pct","median_minutes_open","mean_move_pct"])
    else:
        summary=detail.groupby(["market","timeframe","structure"]).agg(
            total=("node2","count"),closed=("closed","sum"),
            still_open=("closed",lambda s:int((~s).sum())),
            nd_pair_before_close_pct=("opposite_nd_pair_before_close","mean"),
            median_minutes_open=("minutes_open","median"),
            mean_move_pct=("move_from_node2_pct","mean")).reset_index()
        summary["closed_pct"]=summary["closed"]/summary["total"]*100
        summary["nd_pair_before_close_pct"]*=100
        for c in ["closed_pct","nd_pair_before_close_pct","median_minutes_open","mean_move_pct"]:
            summary[c]=summary[c].round(2)
    summary.to_csv(OUT/"summary.csv",index=False)
    result={"generated_utc":datetime.now(timezone.utc).isoformat(),"lookback_days":DAYS,
            "markets":MARKETS,"timeframes":list(TIMEFRAMES),"definition":
            "1-2 pairs are consecutive same-side wick pivots; LOW_PAIR requires node2 lower than node1, HIGH_PAIR requires node2 higher than node1. Closure is the next same-side pivot beyond node2. Opposite ND-like pair is counted separately.",
            "total_structures":len(detail),"summary":summary.to_dict(orient="records")}
    (OUT/"report.json").write_text(json.dumps(result,ensure_ascii=False,indent=2,default=str),encoding="utf-8")
    print("\n=== NDS 1-2 OPEN CLOSURE STUDY ===")
    print(f"Period: last {DAYS} days | Structures: {len(detail)}")
    if summary.empty: print("No qualifying structures found.")
    else: print(summary.to_string(index=False))
    print("\nDetailed CSV and JSON saved to",OUT)
if __name__=="__main__":
    main()
