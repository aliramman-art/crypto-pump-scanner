#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Always-on Telegram button worker for on-demand NDS flag charts."""
import os
import time
import logging
from io import BytesIO

import requests
import nds_m15_flag_monitor as monitor

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("TELEGRAM_TOKEN", "")
ALLOWED_CHAT = os.getenv("TELEGRAM_CHAT_ID") or os.getenv("TELEGRAM_CHAT", "")
API = f"https://api.telegram.org/bot{TOKEN}"
SESSION = requests.Session()
SESSION.headers["User-Agent"] = "NDS-Flag-Button-Bot/1.0"
logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger("NDS-BUTTON-BOT")


def api(method, **kwargs):
    response = SESSION.post(f"{API}/{method}", data=kwargs, timeout=70)
    response.raise_for_status()
    payload = response.json()
    if not payload.get("ok"):
        raise RuntimeError(f"Telegram {method} failed: {payload}")
    return payload["result"]


def send_menu(chat_id):
    api(
        "sendMessage",
        chat_id=chat_id,
        text="انتخاب تایم‌فریم:",
        reply_markup='{"inline_keyboard":[[{"text":"M15","callback_data":"tf:15m"},{"text":"H4","callback_data":"tf:4h"}]]}',
    )


def send_chart(chat_id, path):
    from PIL import Image
    image = Image.open(path).convert("RGB")
    image.thumbnail((6000, 3500), Image.Resampling.LANCZOS)
    buffer = BytesIO()
    image.save(buffer, format="JPEG", quality=91, optimize=True)
    buffer.seek(0)
    response = SESSION.post(
        f"{API}/sendPhoto",
        data={"chat_id": chat_id},
        files={"photo": ("nds_flag_chart.jpg", buffer, "image/jpeg")},
        timeout=90,
    )
    response.raise_for_status()
    result = response.json()
    if not result.get("ok"):
        raise RuntimeError(f"Telegram sendPhoto failed: {result}")


def build_timeframe_charts(chat_id, timeframe):
    for symbol in monitor.SYMBOLS:
        log.info("Generating on-demand chart: %s %s", symbol, timeframe)
        df = monitor.add_atr(monitor.fetch_candles(symbol, timeframe))
        pivots = monitor.find_pivots(df)
        flags = monitor.detect_flags(pivots, df)
        chart_path = monitor.make_chart(df, flags, symbol, timeframe)
        send_chart(chat_id, chart_path)


def main():
    if not TOKEN or not ALLOWED_CHAT:
        raise SystemExit("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID secrets.")
    offset = None
    log.info("Telegram chart button worker started.")
    while True:
        try:
            updates = api(
                "getUpdates",
                timeout=50,
                offset=offset,
                allowed_updates='["message","callback_query"]',
            )
            for update in updates:
                offset = update["update_id"] + 1
                message = update.get("message") or {}
                if message:
                    chat_id = str(message.get("chat", {}).get("id", ""))
                    command = message.get("text", "").strip().split("@")[0]
                    if chat_id == ALLOWED_CHAT and command in ("/start", "/charts"):
                        send_menu(chat_id)
                    continue

                query = update.get("callback_query") or {}
                data = query.get("data", "")
                chat_id = str(query.get("message", {}).get("chat", {}).get("id", ""))
                if chat_id != ALLOWED_CHAT:
                    api("answerCallbackQuery", callback_query_id=query["id"])
                    continue
                timeframe = {"tf:15m": "15m", "tf:4h": "4h"}.get(data)
                api("answerCallbackQuery", callback_query_id=query["id"])
                if timeframe:
                    try:
                        build_timeframe_charts(chat_id, timeframe)
                    except Exception:
                        log.exception("Chart generation failed for %s", timeframe)
                    send_menu(chat_id)
        except KeyboardInterrupt:
            break
        except Exception:
            log.exception("Polling loop error; retrying shortly.")
            time.sleep(5)


if __name__ == "__main__":
    main()
