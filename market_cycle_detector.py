
#!/usr/bin/env python3
# MARKET CYCLE DETECTOR v2.1
# Kraken Futures: GOLD + BTC
# Paper analysis only. No orders are executed.

import os
import json
import logging
from datetime import datetime, timezone
from pathlib import Path

import requests
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.dates as mdates
import pandas as pd


# ============================================================
# CONFIGURATION
# ============================================================

BASE_URL = "https://futures.kraken.com/api/charts/v1/trade"

MARKETS = {
    "PF_XAUTUSD": "GOLD",
    "PF_XBTUSD": "BTC",
}

TIMEFRAME = "5m"
CONFIRM_TF = "15m"

PIVOT_LEFT = 3
PIVOT_RIGHT = 3
CANDLE_COUNT = 300

STATE_FILE = Path("market_cycle_state.json")
CHART_DIR = Path("market_cycle_charts")
CHART_DIR.mkdir(exist_ok=True)

BOT_TOKEN = (
    os.getenv("TELEGRAM_BOT_TOKEN")
    or os.getenv("TELEGRAM_TOKEN")
)

CHAT_ID = (
    os.getenv("TELEGRAM_CHAT_ID")
    or os.getenv("TELEGRAM_CHAT")
)


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s UTC | %(levelname)s | %(message)s",
)

log = logging.getLogger("market-cycle")


# ============================================================
# KRAKEN DATA
# ============================================================

def fetch_candles(symbol: str, resolution: str) -> pd.DataFrame:

    url = f"{BASE_URL}/{symbol}/{resolution}"

    response = requests.get(
        url,
        timeout=25,
        headers={"User-Agent": "MarketCycleDetector/2.1"},
    )

    response.raise_for_status()

    payload = response.json()
    candles = payload.get("candles")

    if not isinstance(candles, list) or not candles:
        raise RuntimeError(
            f"{symbol} {resolution}: Kraken returned no candles"
        )

    rows = []

    for candle in candles:

        try:
            rows.append({
                "time": pd.to_datetime(
                    int(candle["time"]),
                    unit="ms",
                    utc=True,
                ),
                "open": float(candle["open"]),
                "high": float(candle["high"]),
                "low": float(candle["low"]),
                "close": float(candle["close"]),
                "volume": float(
                    candle.get("volume", 0) or 0
                ),
            })

        except (KeyError, TypeError, ValueError):
            continue

    df = pd.DataFrame(rows)

    if df.empty:
        raise RuntimeError(
            f"{symbol}: no valid candle data"
        )

    df = (
        df.drop_duplicates("time")
        .sort_values("time")
        .reset_index(drop=True)
    )

    if len(df) < 50:
        raise RuntimeError(
            f"{symbol}: too few candles ({len(df)})"
        )

    return df.tail(CANDLE_COUNT).reset_index(drop=True)


# ============================================================
# PIVOT DETECTION
# ============================================================

def find_pivots(df: pd.DataFrame):

    highs = []
    lows = []

    left = PIVOT_LEFT
    right = PIVOT_RIGHT

    for i in range(left, len(df) - right):

        high = df.loc[i, "high"]
        low = df.loc[i, "low"]

        high_window = df.loc[
            i-left:i+right, "high"
        ]

        low_window = df.loc[
            i-left:i+right, "low"
        ]

        # Strict pivot detection avoids repeated equal pivots.
        if (
            high == high_window.max()
            and (high_window == high).sum() == 1
        ):
            highs.append({
                "i": i,
                "price": float(high),
                "time": df.loc[i, "time"],
            })

        if (
            low == low_window.min()
            and (low_window == low).sum() == 1
        ):
            lows.append({
                "i": i,
                "price": float(low),
                "time": df.loc[i, "time"],
            })

    return highs, lows


def rising(values):
    return (
        len(values) >= 2
        and values[-1] > values[-2]
    )


def falling(values):
    return (
        len(values) >= 2
        and values[-1] < values[-2]
    )


def near_equal(a, b, tolerance):

    return abs(a - b) <= (
        max(abs(a), abs(b), 1e-12) * tolerance
    )


# ============================================================
# MARKET BIAS
# ============================================================

def market_bias(df):

    closes = df["close"].tail(12)

    if len(closes) < 12:
        return "UNKNOWN"

    fast = closes.tail(4).mean()
    slow = closes.mean()

    if fast > slow * 1.001:
        return "BULLISH"

    if fast < slow * 0.999:
        return "BEARISH"

    return "NEUTRAL"


# ============================================================
# MARKET CLASSIFICATION
# ============================================================

def classify(m5: pd.DataFrame, m15: pd.DataFrame):

    highs, lows = find_pivots(m5)

    price = float(m5.close.iloc[-1])
    bias15 = market_bias(m15)

    if len(highs) < 2 or len(lows) < 2:

        return {
            "stage": "INSUFFICIENT_STRUCTURE",
            "score": 0,
            "note": "برای تشخیص چرخه هنوز پیوت‌های تأییدشده کافی نیست.",
            "price": price,
            "pivot_high": highs[-1]["price"] if highs else None,
            "pivot_low": lows[-1]["price"] if lows else None,
            "bias15": bias15,
            "volume_spike": False,
        }

    h = [x["price"] for x in highs[-3:]]
    l = [x["price"] for x in lows[-3:]]

    last_high = h[-1]
    last_low = l[-1]

    hh = rising(h[-2:])
    lh = falling(h[-2:])

    hl = rising(l[-2:])
    ll = falling(l[-2:])

    equal_highs = near_equal(
        h[-1], h[-2], 0.0025
    )

    equal_lows = near_equal(
        l[-1], l[-2], 0.0025
    )

    vol = m5["volume"].tail(30)

    vol_base = (
        vol.iloc[:-1].median()
        if len(vol) > 2
        else 0
    )

    volume_spike = bool(
        vol_base > 0
        and vol.iloc[-1] > vol_base * 1.8
    )

    recent_high = max(h[-2:])
    recent_low = min(l[-2:])

    closes = m5["close"].tail(3)

    breakdown = (
        float(closes.iloc[-1]) < recent_low
        and float(closes.iloc[-2]) < recent_low
    )

    breakout = (
        float(closes.iloc[-1]) > recent_high
        and float(closes.iloc[-2]) > recent_high
    )

    bull_pts = 12 if bias15 == "BULLISH" else 0
    bear_pts = 12 if bias15 == "BEARISH" else 0

    if breakout:

        stage = "MARKUP_BREAKOUT"
        score = min(92, 72 + bull_pts)

        note = (
            "بسته‌شدن چند کندل بالای سقف ساختاری؛ "
            "شکست صعودی در حال تأیید است."
        )

    elif breakdown:

        stage = "MARKDOWN_BREAKDOWN"
        score = min(92, 72 + bear_pts)

        note = (
            "بسته‌شدن چند کندل زیر کف ساختاری؛ "
            "شکست نزولی در حال تأیید است."
        )

    elif hh and hl:

        stage = "MARKUP"
        score = min(88, 65 + bull_pts)

        note = (
            "سقف بالاتر و کف بالاتر؛ "
            "ساختار کوتاه‌مدت صعودی است."
        )

    elif lh and ll:

        stage = "MARKDOWN"
        score = min(88, 65 + bear_pts)

        note = (
            "سقف پایین‌تر و کف پایین‌تر؛ "
            "ساختار کوتاه‌مدت نزولی است."
        )

    elif (equal_highs or lh) and bias15 != "BEARISH":

        stage = "DISTRIBUTION_TOP"

        score = (
            62
            + (8 if equal_highs else 0)
            + (5 if volume_spike else 0)
        )

        note = (
            "پیشروی سقف‌ها متوقف یا ضعیف شده؛ "
            "توزیع احتمالی است، اما شکست نزولی هنوز تأیید نشده."
        )

    elif (equal_lows or hl) and bias15 != "BULLISH":

        stage = "ACCUMULATION_BOTTOM"

        score = (
            62
            + (8 if equal_lows else 0)
            + (5 if volume_spike else 0)
        )

        note = (
            "فشار نزولی در کف ضعیف شده؛ "
            "انباشت احتمالی است، اما شکست صعودی هنوز تأیید نشده."
        )

    else:

        stage = "TRANSITION"
        score = 52

        note = (
            "ساختار بینابینی است و جهت روشن "
            "یا شکست تأییدشده‌ای دیده نمی‌شود."
        )

    if (
        bias15 == "BEARISH"
        and stage in ("DISTRIBUTION_TOP", "MARKUP")
    ):
        note += " تایم‌فریم ۱۵ دقیقه زمینه نزولی دارد."

    elif (
        bias15 == "BULLISH"
        and stage in ("ACCUMULATION_BOTTOM", "MARKDOWN")
    ):
        note += " تایم‌فریم ۱۵ دقیقه زمینه صعودی دارد."

    return {
        "stage": stage,
        "score": min(95, int(score)),
        "note": note,
        "price": price,
        "pivot_high": last_high,
        "pivot_low": last_low,
        "bias15": bias15,
        "volume_spike": volume_spike,
    }


# ============================================================
# STATE MANAGEMENT
# ============================================================

def load_state():

    try:
        data = json.loads(
            STATE_FILE.read_text(encoding="utf-8")
        )

        return data if isinstance(data, dict) else {}

    except Exception:
        return {}


def save_state(state):

    STATE_FILE.write_text(
        json.dumps(
            state,
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )


# ============================================================
# CHART GENERATION
# ============================================================

def make_chart(symbol, df, result):

    path = CHART_DIR / (
        f"{symbol.lower()}_market_cycle.png"
    )

    view = df.tail(100).copy()

    fig, ax = plt.subplots(figsize=(12, 6))

    ax.plot(
        view["time"],
        view["close"],
        linewidth=1.2,
        label="Close",
    )

    if result.get("pivot_high") is not None:

        ax.axhline(
            result["pivot_high"],
            linestyle="--",
            linewidth=1,
            label="Last pivot high",
        )

    if result.get("pivot_low") is not None:

        ax.axhline(
            result["pivot_low"],
            linestyle="--",
            linewidth=1,
            label="Last pivot low",
        )

    ax.set_title(
        f"{symbol} | {result['stage']} | "
        f"Heuristic {result['score']}/100"
    )

    ax.set_xlabel("UTC")
    ax.set_ylabel("Price")

    ax.grid(alpha=0.25)
    ax.legend(loc="best")

    ax.xaxis.set_major_formatter(
        mdates.DateFormatter(
            "%m-%d %H:%M",
            tz=timezone.utc,
        )
    )

    fig.autofmt_xdate()
    fig.tight_layout()

    fig.savefig(path, dpi=140)
    plt.close(fig)

    return path


# ============================================================
# TELEGRAM
# ============================================================

def telegram_send(message, photo_path=None):

    if not BOT_TOKEN or not CHAT_ID:

        log.error(
            "Telegram secrets are missing. "
            "Check TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID."
        )

        return False

    base = (
        f"https://api.telegram.org/bot{BOT_TOKEN}"
    )

    # First attempt: send chart + caption.
    if photo_path and Path(photo_path).exists():

        try:

            with open(photo_path, "rb") as photo:

                response = requests.post(
                    base + "/sendPhoto",
                    data={
                        "chat_id": CHAT_ID,
                        "caption": message[:1024],
                    },
                    files={
                        "photo": photo,
                    },
                    timeout=40,
                )

            response.raise_for_status()

            result = response.json()

            if result.get("ok") is True:

                log.info(
                    "Telegram photo report sent successfully."
                )

                return True

            raise RuntimeError(
                f"Telegram rejected photo: {result}"
            )

        except Exception as exc:

            log.exception(
                "Telegram photo send failed: %s",
                exc,
            )

            log.warning(
                "Trying to send text report instead."
            )

    # Fallback: send text report.
    try:

        response = requests.post(
            base + "/sendMessage",
            data={
                "chat_id": CHAT_ID,
                "text": message[:4000],
                "disable_web_page_preview": True,
            },
            timeout=30,
        )

        response.raise_for_status()

        result = response.json()

        if result.get("ok") is True:

            log.info(
                "Telegram text report sent successfully."
            )

            return True

        log.error(
            "Telegram rejected text message: %s",
            result,
        )

        return False

    except Exception as exc:

        log.exception(
            "Telegram text send failed: %s",
            exc,
        )

        return False


# ============================================================
# REPORT
# ============================================================

def format_report(symbol, result, updated):

    label = MARKETS.get(symbol, symbol)

    return (
        f"MARKET CYCLE DETECTOR | {label}\n"
        f"Symbol: {symbol}\n"
        f"Stage: {result['stage']}\n"
        f"Price: {result['price']:.4f}\n"
        f"Heuristic score: {result['score']}/100\n"
        f"15m context: {result['bias15']}\n"
        f"Last pivot high: "
        f"{result['pivot_high'] if result['pivot_high'] is not None else 'N/A'}\n"
        f"Last pivot low: "
        f"{result['pivot_low'] if result['pivot_low'] is not None else 'N/A'}\n"
        f"Volume spike: "
        f"{'YES' if result['volume_spike'] else 'NO'}\n"
        f"Note: {result['note']}\n"
        f"Updated: {updated}\n"
        f"Paper analysis only. No orders executed."
    )


# ============================================================
# MAIN
# ============================================================

def main():

    log.info("Starting Market Cycle Detector v2.1")

    log.info("Markets: %s", list(MARKETS.keys()))

    if not BOT_TOKEN or not CHAT_ID:

        log.error(
            "Telegram configuration is incomplete. "
            "Reports cannot be sent."
        )

    state = load_state()

    now = datetime.now(timezone.utc)

    updated = now.strftime(
        "%Y-%m-%d %H:%M UTC"
    )

    successful_markets = 0
    successful_telegram = 0

    for symbol, label in MARKETS.items():

        log.info(
            "Analyzing %s (%s)",
            label,
            symbol,
        )

        try:

            # Fetch market data.
            m5 = fetch_candles(
                symbol,
                TIMEFRAME,
            )

            m15 = fetch_candles(
                symbol,
                CONFIRM_TF,
            )

            # Analyze market.
            result = classify(
                m5,
                m15,
            )

            # Generate chart.
            chart = make_chart(
                symbol,
                m5,
                result,
            )

            # Build report.
            report = format_report(
                symbol,
                result,
                updated,
            )

            print("\n" + report)

            successful_markets += 1

            previous = state.get(symbol, {})

            # IMPORTANT:
            # No stage-change condition.
            # No six-hour waiting period.
            # Every successful analysis sends a Telegram report.
            sent = telegram_send(
                report,
                chart,
            )

            if sent:

                successful_telegram += 1

                # Save successful send time only after Telegram confirms.
                state[symbol] = {
                    "stage": result["stage"],
                    "sent_at": now.timestamp(),
                    "price": result["price"],
                    "telegram_status": "sent",
                }

            else:

                # Keep the previous successful send time.
                state[symbol] = {
                    "stage": result["stage"],
                    "sent_at": previous.get("sent_at", 0),
                    "price": result["price"],
                    "telegram_status": "failed",
                }

                log.error(
                    "%s report was NOT delivered to Telegram.",
                    label,
                )

        except Exception as exc:

            log.exception(
                "%s analysis failed: %s",
                label,
                exc,
            )

            error_report = (
                f"MARKET CYCLE DETECTOR ERROR | {label}\n"
                f"Symbol: {symbol}\n"
                f"Error: {type(exc).__name__}: {exc}\n"
                f"Updated: {updated}"
            )

            telegram_send(error_report)

    # Save state after processing both markets.
    save_state(state)

    log.info(
        "Analysis completed: %d/%d markets.",
        successful_markets,
        len(MARKETS),
    )

    log.info(
        "Telegram reports delivered: %d/%d.",
        successful_telegram,
        successful_markets,
    )

    if successful_markets == 0:

        raise SystemExit(
            "No markets were successfully analyzed."
        )

    if successful_telegram < successful_markets:

        log.warning(
            "Some Telegram reports were not delivered. "
            "Check Telegram errors above."
        )

    log.info(
        "Market Cycle Detector v2.1 completed."
    )


if __name__ == "__main__":

    main()
