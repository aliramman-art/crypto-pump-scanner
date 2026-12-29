#!/usr/bin/env python3
"""Create three independent GOLD candlestick charts from Kraken Futures public data."""

import logging
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import pandas as pd
import requests
from matplotlib.patches import Rectangle

BASE_URL = "https://futures.kraken.com/api/charts/v1/trade"
SYMBOL = "PF_XAUUSD"
OUTPUT_DIR = Path("gold_multi_period_charts")
TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID") or os.getenv("TELEGRAM_CHAT")
TIMEOUT = 30

CHARTS = [
    {"name": "GOLD_H4_1M", "resolution": "4h", "days": 30, "title": "GOLD | 4H | LAST 1 MONTH"},
    {"name": "GOLD_M30_2W", "resolution": "30m", "days": 14, "title": "GOLD | 30M | LAST 2 WEEKS"},
    {"name": "GOLD_M5_1D", "resolution": "5m", "days": 1, "title": "GOLD | 5M | LAST 1 DAY"},
]
SECONDS_PER_CANDLE = {"4h": 4 * 3600, "30m": 30 * 60, "5m": 5 * 60}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "gold-multi-period-chart/1.0"})


def fetch_candles(resolution: str, days: int) -> pd.DataFrame:
    """Fetch the requested UTC window and discard any still-forming candle."""
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=days)
    params = {
        "from": int(start.timestamp()),
        "to": int(end.timestamp()),
        "count": min(5000, int(days * 86400 / SECONDS_PER_CANDLE[resolution]) + 10),
    }
    url = f"{BASE_URL}/{SYMBOL}/{resolution}"
    last_error = None

    for attempt in range(1, 4):
        try:
            response = SESSION.get(url, params=params, timeout=TIMEOUT)
            response.raise_for_status()
            payload = response.json()
            rows = payload.get("candles", [])
            if not rows:
                raise RuntimeError(f"No candles returned for {SYMBOL} {resolution}")

            df = pd.DataFrame(rows)
            required = ["time", "open", "high", "low", "close"]
            missing = [col for col in required if col not in df.columns]
            if missing:
                raise RuntimeError(f"Kraken response missing fields: {missing}")

            df["time"] = pd.to_datetime(pd.to_numeric(df["time"]), unit="ms", utc=True)
            for col in ["open", "high", "low", "close"]:
                df[col] = pd.to_numeric(df[col], errors="coerce")
            if "volume" in df.columns:
                df["volume"] = pd.to_numeric(df["volume"], errors="coerce").fillna(0.0)
            else:
                df["volume"] = 0.0

            df = df.dropna(subset=["time", "open", "high", "low", "close"])
            df = df.drop_duplicates(subset=["time"]).sort_values("time")
            df = df[(df["time"] >= pd.Timestamp(start)) & (df["time"] <= pd.Timestamp(end))]

            interval = pd.Timedelta(seconds=SECONDS_PER_CANDLE[resolution])
            # Candle timestamps are opening times. Do not plot the unfinished candle.
            df = df[df["time"] + interval <= pd.Timestamp(end)]
            if df.empty:
                raise RuntimeError(f"No completed candles available for {resolution}")

            expected = int(days * 86400 / SECONDS_PER_CANDLE[resolution])
            logging.info(
                "%s %s: received %d completed candles (approximately %d expected)",
                SYMBOL, resolution, len(df), expected
            )
            return df.reset_index(drop=True)
        except Exception as exc:
            last_error = exc
            logging.warning("Fetch attempt %d/3 failed for %s: %s", attempt, resolution, exc)
            if attempt < 3:
                time.sleep(attempt * 2)

    raise RuntimeError(f"Could not fetch {SYMBOL} {resolution}: {last_error}")


def draw_candlestick_chart(df: pd.DataFrame, config: dict) -> Path:
    """Render a clear candle chart with a separate volume panel."""
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    fig, (ax, volume_ax) = plt.subplots(
        2, 1, figsize=(17, 10), dpi=180, sharex=True,
        gridspec_kw={"height_ratios": [4, 1], "hspace": 0.06}
    )
    fig.patch.set_facecolor("#0b1220")
    for axis in (ax, volume_ax):
        axis.set_facecolor("#0b1220")
        axis.tick_params(colors="#dbe4f0", labelsize=9)
        axis.grid(True, color="#64748b", alpha=0.20, linewidth=0.6)
        for spine in axis.spines.values():
            spine.set_color("#475569")

    dates = mdates.date2num(df["time"].dt.to_pydatetime())
    if len(dates) > 1:
        candle_width = (dates[1] - dates[0]) * 0.68
    else:
        candle_width = 0.02

    for x, row in zip(dates, df.itertuples(index=False)):
        rising = row.close >= row.open
        color = "#22c55e" if rising else "#ef4444"
        ax.vlines(x, row.low, row.high, color=color, linewidth=0.85, zorder=2)
        body_low = min(row.open, row.close)
        body_height = abs(row.close - row.open)
        # Keep doji candles visible without distorting the wick.
        if body_height == 0:
            body_height = max(abs(row.close) * 0.00002, 0.01)
        ax.add_patch(Rectangle(
            (x - candle_width / 2, body_low), candle_width, body_height,
            facecolor=color, edgecolor=color, linewidth=0.45, zorder=3
        ))
        volume_ax.bar(x, row.volume, width=candle_width, color=color, alpha=0.72)

    first_time = df["time"].iloc[0].strftime("%Y-%m-%d %H:%M UTC")
    last_time = df["time"].iloc[-1].strftime("%Y-%m-%d %H:%M UTC")
    latest_close = float(df["close"].iloc[-1])

    ax.set_title(
        config["title"], color="white", fontsize=20, fontweight="bold", pad=15
    )
    ax.text(
        0.01, 0.97,
        f"{SYMBOL}   |   Candles: {len(df)}   |   Last close: {latest_close:,.2f}",
        transform=ax.transAxes, va="top", ha="left",
        color="#e2e8f0", fontsize=10,
        bbox={"boxstyle": "round,pad=0.35", "facecolor": "#172033",
              "edgecolor": "#475569", "alpha": 0.95}
    )
    ax.set_ylabel("Price (USD)", color="#dbe4f0", fontsize=10)
    volume_ax.set_ylabel("Volume", color="#dbe4f0", fontsize=9)
    volume_ax.set_xlabel("Time (UTC)", color="#dbe4f0", fontsize=10)

    locator = mdates.AutoDateLocator(minticks=6, maxticks=12)
    volume_ax.xaxis.set_major_locator(locator)
    volume_ax.xaxis.set_major_formatter(mdates.ConciseDateFormatter(locator))
    volume_ax.tick_params(axis="x", colors="#dbe4f0", rotation=0)

    ax.margins(x=0.01, y=0.08)
    volume_ax.margins(x=0.01, y=0.08)
    fig.text(
        0.01, 0.012, f"Data: Kraken Futures | {first_time} to {last_time}",
        color="#94a3b8", fontsize=8
    )
    fig.tight_layout(rect=(0, 0.035, 1, 1))

    path = OUTPUT_DIR / f"{config['name']}.png"
    fig.savefig(path, facecolor=fig.get_facecolor(), bbox_inches="tight")
    plt.close(fig)
    logging.info("Chart saved: %s", path)
    return path


def send_telegram_photo(path: Path, caption: str) -> bool:
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        logging.warning("Telegram secrets are not configured; chart saved but not sent.")
        return False

    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendPhoto"
    with path.open("rb") as photo:
        response = requests.post(
            url,
            data={"chat_id": TELEGRAM_CHAT_ID, "caption": caption},
            files={"photo": (path.name, photo, "image/png")},
            timeout=45,
        )
    response.raise_for_status()
    result = response.json()
    if not result.get("ok"):
        raise RuntimeError(f"Telegram rejected {path.name}: {result}")
    logging.info("Telegram delivered: %s", path.name)
    return True


def main() -> None:
    completed = []
    errors = []

    for config in CHARTS:
        try:
            candles = fetch_candles(config["resolution"], config["days"])
            chart_path = draw_candlestick_chart(candles, config)
            caption = (
                f"{config['title']}\n"
                f"Symbol: {SYMBOL}\n"
                f"Period: {config['days']} day(s)\n"
                f"Candles: {len(candles)}\n"
                f"Last close: {float(candles['close'].iloc[-1]):,.2f}"
            )
            send_telegram_photo(chart_path, caption)
            completed.append(str(chart_path))
        except Exception as exc:
            logging.exception("Failed to build %s", config["name"])
            errors.append(f"{config['name']}: {exc}")

    if errors:
        raise RuntimeError("Some charts failed:\n" + "\n".join(errors))
    if len(completed) != len(CHARTS):
        raise RuntimeError(f"Expected {len(CHARTS)} charts, created {len(completed)}")


if __name__ == "__main__":
    main()
