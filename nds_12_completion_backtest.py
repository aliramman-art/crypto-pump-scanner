#!/usr/bin/env python3
"""Kraken Futures PF_XAUUSD: NDS 1-2 to 3 completion study."""
import json, os, sys, time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
import requests

SYMBOL = "PF_XAUUSD"
BASE = "https://futures.kraken.com/api/charts/v1/trade"
FRAMES = {"H1":"1h", "M15":"15m", "M5":"5m", "M1":"1m"}
LEFT = RIGHT = 2
MAX_CANDLES = 5000
OUT = Path("nds_12_backtest_output")
OUT.mkdir(exist_ok=True)
S = requests.Session()
S.headers["User-Agent"] = "NDS-12-Completion-Backtest/1.0"

def stamp(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

def get_candles(interval, start, end):
    seconds = {"1m":60,"5m":300,"15m":900,"1h":3600}[interval]
    cursor, data = start, {}
    while cursor <= end:
        stop = min(end, cursor + (MAX_CANDLES-1)*seconds)
        params = {"from":cursor, "to":stop, "count":MAX_CANDLES}
        payload, error = None, None
        for attempt in range(5):
            try:
                response = S.get(f"{BASE}/{SYMBOL}/{interval}", params=params, timeout=45)
                response.raise_for_status()
                payload = response.json()
                break
            except Exception as exc:
                error = exc
                time.sleep(2*(attempt+1))
        if payload is None:
            raise RuntimeError(f"Kraken API failed ({interval}, from={cursor}): {error}")
        rows = payload.get("candles", payload.get("data", [])) if isinstance(payload,dict) else []
        if not isinstance(rows,list):
            raise RuntimeError(f"Unexpected Kraken response: {str(payload)[:400]}")
        for row in rows:
            try:
                raw = int(row["time"])
                ts = raw//1000 if raw > 10_000_000_000 else raw
                if start <= ts <= end:
                    data[ts] = {"time":ts,"open":float(row["open"]),"high":float(row["high"]),
                                "low":float(row["low"]),"close":float(row["close"])}
            except (KeyError,TypeError,ValueError):
                continue
        cursor = stop + 1
        time.sleep(0.15)
    result = [data[t] for t in sorted(data)]
    if not result:
        raise RuntimeError(f"No {interval} candles returned for {SYMBOL}; verify the contract symbol.")
    return result

def pivots(candles, side):
    values = [c["high"] if side=="high" else c["low"] for c in candles]
    out = []
    for i in range(LEFT, len(values)-RIGHT):
        l, r = values[i-LEFT:i], values[i+1:i+RIGHT+1]
        ok = values[i] > max(l) and values[i] >= max(r) if side=="high" else values[i] < min(l) and values[i] <= min(r)
        if ok:
            out.append((i, values[i]))
    return out

def analyze_side(candles, side):
    ps = pivots(candles, side)
    active, completed = [], []
    previous = None
    opened = 0
    for idx, price in ps:
        remain = []
        # Complete existing setups before counting any setup opened at this same pivot.
        for c in active:
            hit = price > c["p2"] if side=="high" else price < c["p2"]
            if hit and idx > c["p2_idx"]:
                minutes = (candles[idx]["time"]-candles[c["p2_idx"]]["time"])/60
                completed.append({**c,"completed":True,"opens_before":c["opens_after"],
                                  "elapsed_candles":idx-c["p2_idx"],"elapsed_minutes":minutes})
            else:
                remain.append(c)
        active = remain
        if previous is not None:
            prev_idx, prev_price = previous
            extends = price > prev_price if side=="high" else price < prev_price
            if extends:
                for c in active:
                    c["opens_after"] += 1
                active.append({"p1_idx":prev_idx,"p1":prev_price,"p2_idx":idx,"p2":price,
                               "opens_after":0})
                opened += 1
        previous = (idx, price)
    unresolved = [{**c,"completed":False,"opens_before":c["opens_after"],
                   "elapsed_candles":None,"elapsed_minutes":None} for c in active]
    groups = defaultdict(lambda:{"opened":0,"completed":0,"unresolved":0,"candles":[],"minutes":[]})
    for c in completed+unresolved:
        g=groups[c["opens_before"]]
        g["opened"]+=1
        if c["completed"]:
            g["completed"]+=1
            g["candles"].append(c["elapsed_candles"])
            g["minutes"].append(c["elapsed_minutes"])
        else:
            g["unresolved"]+=1
    packed={}
    for n,g in sorted(groups.items()):
        packed[str(n)]={"opened":g["opened"],"completed":g["completed"],"unresolved":g["unresolved"],
          "completion_pct":round(100*g["completed"]/g["opened"],2) if g["opened"] else 0,
          "avg_candles_to_3":round(sum(g["candles"])/len(g["candles"]),2) if g["candles"] else None,
          "avg_minutes_to_3":round(sum(g["minutes"])/len(g["minutes"]),2) if g["minutes"] else None}
    return {"pivot_count":len(ps),"opened_count":opened,"completed_count":len(completed),
            "unresolved_count":len(unresolved),"groups":packed}

def analyze_frame(label, interval, start, end):
    cs=get_candles(interval,start,end)
    up=analyze_side(cs,"high")
    down=analyze_side(cs,"low")
    total_open=up["opened_count"]+down["opened_count"]
    total_done=up["completed_count"]+down["completed_count"]
    return {"timeframe":label,"interval":interval,"candles":len(cs),
      "first_candle":stamp(cs[0]["time"]),"last_candle":stamp(cs[-1]["time"]),
      "bullish_higher_high":up,"bearish_lower_low":down,
      "total_opened":total_open,"total_completed":total_done,
      "total_unresolved":up["unresolved_count"]+down["unresolved_count"],
      "overall_completion_pct":round(100*total_done/total_open,2) if total_open else 0}

def report(results,start,end):
    lines=["# NDS 1-2 to 3 completion backtest","",
      f"- Symbol: {SYMBOL} (Kraken Futures trade candles)",
      f"- Period: {stamp(start)} to {stamp(end)}",
      f"- Confirmed pivot: {LEFT} candles left and {RIGHT} candles right",
      "- Bullish setup: consecutive confirmed swing highs make a higher high; it completes when a later confirmed swing high exceeds point 2.",
      "- Bearish setup: mirrored lower-low logic.",
      "- Overlap: each new higher-high/lower-low pair opens another candidate; older candidates stay active until price passes their point 2.",
      "- Completion rate: completed inside this sample / all candidates opened inside this sample. Candidates still open at the end are shown separately as unresolved.",""]
    for r in results:
        lines += [f"## {r['timeframe']}",
          f"- Candles: {r['candles']:,} ({r['first_candle']} to {r['last_candle']})",
          f"- Total: {r['total_completed']:,}/{r['total_opened']:,} completed ({r['overall_completion_pct']}%); unresolved: {r['total_unresolved']:,}","",
          "| Direction | New 1-2 openings before completion | Opened | Completed | Unresolved | Completion % | Avg candles to 3 | Avg elapsed minutes |",
          "|---|---:|---:|---:|---:|---:|---:|---:|"]
        for title,key in [("Bullish HH","bullish_higher_high"),("Bearish LL","bearish_lower_low")]:
            groups=r[key]["groups"]
            if not groups:
                lines.append(f"| {title} | — | 0 | 0 | 0 | — | — | — |")
            for n,g in groups.items():
                ac="—" if g["avg_candles_to_3"] is None else str(g["avg_candles_to_3"])
                am="—" if g["avg_minutes_to_3"] is None else str(g["avg_minutes_to_3"])
                lines.append(f"| {title} | {n} | {g['opened']} | {g['completed']} | {g['unresolved']} | {g['completion_pct']}% | {ac} | {am} |")
        lines.append("")
    lines += ["## Notes",
      "This is a structural pivot-frequency study, not a PnL/trading strategy backtest. A pivot is only known after the two right-side candles close. Kraken may omit minutes with no trades; elapsed time uses timestamps and candle counts use returned candles.",""]
    return "\\n".join(lines)

def main():
    end_dt=datetime.now(timezone.utc).replace(second=0,microsecond=0)
    start_dt=end_dt-timedelta(days=30)
    start,end=int(start_dt.timestamp()),int(end_dt.timestamp())
    results=[]
    for label,interval in FRAMES.items():
        print(f"Downloading and analyzing {SYMBOL} {label} ({interval}) ...",flush=True)
        r=analyze_frame(label,interval,start,end)
        results.append(r)
        print(f"{label}: candles={r['candles']} opened={r['total_opened']} completed={r['total_completed']} unresolved={r['total_unresolved']} rate={r['overall_completion_pct']}%",flush=True)
    obj={"symbol":SYMBOL,"source":"Kraken Futures Charts API trade candles","start_utc":stamp(start),
         "end_utc":stamp(end),"pivot_left":LEFT,"pivot_right":RIGHT,"results":results}
    (OUT/"results.json").write_text(json.dumps(obj,indent=2),encoding="utf-8")
    text=report(results,start,end)
    (OUT/"report.md").write_text(text,encoding="utf-8")
    print("\\n"+text,flush=True)
    summary=os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary,"a",encoding="utf-8") as f: f.write(text+"\\n")

if __name__=="__main__":
    try: main()
    except Exception as exc:
        print(f"BACKTEST_FAILED: {type(exc).__name__}: {exc}",file=sys.stderr,flush=True)
        raise
