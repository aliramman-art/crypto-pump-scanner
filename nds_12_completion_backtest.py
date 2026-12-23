#!/usr/bin/env python3
"""NDS study: two open lower-low 1-2 structures during an established uptrend."""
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
S.headers["User-Agent"] = "NDS-12-Completion-Backtest/2.0"

def stamp(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

def get_candles(interval, start, end):
    seconds = {"1m":60,"5m":300,"15m":900,"1h":3600}[interval]
    cursor, data = start, {}
    while cursor <= end:
        stop = min(end, cursor + (MAX_CANDLES-1)*seconds)
        params = {"from":cursor, "to":stop, "count":MAX_CANDLES}
        payload = None
        for attempt in range(5):
            try:
                response = S.get(f"{BASE}/{SYMBOL}/{interval}", params=params, timeout=45)
                response.raise_for_status()
                payload = response.json()
                break
            except Exception:
                if attempt == 4:
                    raise
                time.sleep(2*(attempt+1))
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
        raise RuntimeError(f"No {interval} candles returned for {SYMBOL}.")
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

def trend_was_up_before(index, highs, lows):
    h=[p for p in highs if p[0] < index]
    l=[p for p in lows if p[0] < index]
    return len(h)>=2 and len(l)>=2 and h[-1][1]>h[-2][1] and l[-1][1]>l[-2][1]

def trend_was_down_before(index, highs, lows):
    h=[p for p in highs if p[0] < index]
    l=[p for p in lows if p[0] < index]
    return len(h)>=2 and len(l)>=2 and h[-1][1]<h[-2][1] and l[-1][1]<l[-2][1]

def analyze_side(candles, side, highs, lows):
    ps = pivots(candles, side)
    active, completed = [], []
    previous = None
    opened = 0
    for idx, price in ps:
        remain = []
        for c in active:
            hit = price > c["p2"] if side=="high" else price < c["p2"]
            if hit and idx > c["p2_idx"]:
                # Reversal confirmation: after point 3, a candle CLOSE reclaims point 2.
                reclaim = any(
                    candles[j]["close"] < c["p2"] if side=="high" else candles[j]["close"] > c["p2"]
                    for j in range(idx+1, len(candles))
                )
                completed.append({**c,"completed":True,"opens_before":c["opens_after"],
                                  "reclaimed":reclaim})
            else:
                remain.append(c)
        active = remain
        if previous is not None:
            prev_idx, prev_price = previous
            extends = price > prev_price if side=="high" else price < prev_price
            # Only count patterns whose first point formed after a confirmed trend:
            # downtrend for rising-high structures; uptrend for falling-low structures.
            trend_ok = trend_was_down_before(prev_idx, highs, lows) if side=="high" else trend_was_up_before(prev_idx, highs, lows)
            if extends and trend_ok:
                for c in active:
                    c["opens_after"] += 1
                active.append({"p1_idx":prev_idx,"p1":prev_price,"p2_idx":idx,"p2":price,
                               "opens_after":0})
                opened += 1
        previous = (idx, price)
    unresolved = [{**c,"completed":False,"opens_before":c["opens_after"],"reclaimed":False}
                  for c in active]
    groups = defaultdict(lambda:{"opened":0,"completed":0,"unresolved":0,"reclaimed":0})
    for c in completed+unresolved:
        g=groups[c["opens_before"]]
        g["opened"]+=1
        if c["completed"]:
            g["completed"]+=1
            g["reclaimed"]+=int(c["reclaimed"])
        else:
            g["unresolved"]+=1
    packed={}
    for n,g in sorted(groups.items()):
        packed[str(n)]={**g,
          "completion_pct":round(100*g["completed"]/g["opened"],2) if g["opened"] else 0,
          "reversal_after_3_pct":round(100*g["reclaimed"]/g["completed"],2) if g["completed"] else None}
    return {"pivot_count":len(ps),"opened_count":opened,"completed_count":len(completed),
            "unresolved_count":len(unresolved),"groups":packed}

def analyze_frame(label, interval, start, end):
    cs=get_candles(interval,start,end)
    highs, lows=pivots(cs,"high"),pivots(cs,"low")
    # Low 1-2 structures inside an established uptrend are the primary hypothesis.
    # High 1-2 structures inside an established downtrend are the mirrored control.
    down=analyze_side(cs,"low",highs,lows)
    up=analyze_side(cs,"high",highs,lows)
    return {"timeframe":label,"interval":interval,"candles":len(cs),
      "first_candle":stamp(cs[0]["time"]),"last_candle":stamp(cs[-1]["time"]),
      "uptrend_two_low_12":down,"downtrend_two_high_12":up}

def report(results,start,end):
    lines=["# NDS: two open 1-2 structures to 3",
      f"- Symbol: {SYMBOL} (Kraken Futures trade candles)",
      f"- Period: {stamp(start)} to {stamp(end)}",
      f"- Confirmed pivots: {LEFT} candles left and {RIGHT} candles right.",
      "- Uptrend filter: before the first point of the setup, the last two confirmed swing highs AND lows must both be rising (HH+HL).",
      "- Downtrend mirror: last two confirmed highs AND lows must both be falling (LH+LL).",
      "- A low 1-2 opens when a confirmed swing low is below the preceding confirmed swing low; it becomes 3 when a later confirmed swing low is below its point 2.",
      "- The group '1' is the key test: one additional 1-2 opens while the candidate remains open, so two structures have been open in sequence/overlap. Group '2' means two further openings before completion.",
      "- Reversal after 3 is confirmed when a later candle CLOSE reclaims the setup's point-2 price (mirrored close below point 2 for the downtrend case).",
      "- Unresolved setups at the end of the sample are reported separately and are not counted as completed.",
      ""]
    for r in results:
        lines += [f"## {r['timeframe']} ({r['candles']:,} candles; {r['first_candle']} to {r['last_candle']})","",
          "| Scenario | Extra 1-2 openings while waiting | Samples | Completed to 3 | Still open | Completion % | Reversal after 3 % |",
          "|---|---:|---:|---:|---:|---:|---:|"]
        for title,key in [("Uptrend: lower-low correction","uptrend_two_low_12"),("Downtrend mirror: higher-high correction","downtrend_two_high_12")]:
            groups=r[key]["groups"]
            if not groups:
                lines.append(f"| {title} | — | 0 | 0 | 0 | — | — |")
            for n,g in groups.items():
                rev="—" if g["reversal_after_3_pct"] is None else f"{g['reversal_after_3_pct']}%"
                lines.append(f"| {title} | {n} | {g['opened']} | {g['completed']} | {g['unresolved']} | {g['completion_pct']}% | {rev} |")
        lines.append("")
    lines += ["## Important reading note",
      "The primary answer is the Uptrend row with 'Extra 1-2 openings' = 1. The percentage is descriptive, not a trading guarantee. Pivot confirmation uses two right-side candles, so a pivot is only known after those candles close.",
      ""]
    return "\n".join(lines)

def main():
    end_dt=datetime.now(timezone.utc).replace(second=0,microsecond=0)
    start_dt=end_dt-timedelta(days=30)
    start,end=int(start_dt.timestamp()),int(end_dt.timestamp())
    results=[]
    for label,interval in FRAMES.items():
        print(f"Downloading/analyzing {SYMBOL} {label} ...",flush=True)
        r=analyze_frame(label,interval,start,end)
        results.append(r)
        g=r["uptrend_two_low_12"]["groups"].get("1",{})
        print(f"{label}: key samples={g.get('opened',0)}, completed={g.get('completed',0)}, unresolved={g.get('unresolved',0)}, completion={g.get('completion_pct','—')}%, reversal={g.get('reversal_after_3_pct','—')}%",flush=True)
    obj={"symbol":SYMBOL,"source":"Kraken Futures Charts API trade candles","start_utc":stamp(start),
         "end_utc":stamp(end),"pivot_left":LEFT,"pivot_right":RIGHT,"results":results}
    (OUT/"results.json").write_text(json.dumps(obj,indent=2),encoding="utf-8")
    text=report(results,start,end)
    (OUT/"report.md").write_text(text,encoding="utf-8")
    print("\n"+text,flush=True)
    summary=os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary,"a",encoding="utf-8") as f: f.write(text+"\n")

if __name__=="__main__":
    try: main()
    except Exception as exc:
        print(f"BACKTEST_FAILED: {type(exc).__name__}: {exc}",file=sys.stderr,flush=True)
        raise
