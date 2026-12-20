#!/usr/bin/env python3
"""Read-only spot volume anomaly scanner for Binance, Bybit and OKX."""
import argparse
import csv
import json
import logging
import os
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone

import ccxt

EXCHANGES = ("binance", "bybit", "okx")
TIMEFRAMES = ("5m", "15m", "1h")
QUOTE = "USDT"
MIN_QUOTE_VOLUME_24H = 1_000_000
MAX_SPREAD_PCT = 0.30
MIN_PRICE_CHANGE_PCT = 0.8
MIN_VOLUME_RATIO = 3.0
CANDLE_LIMIT = 30
MAX_SYMBOLS_PER_EXCHANGE = 30
OUTPUT = "signals.csv"
SEEN_FILE = "seen_signals.json"
SEEN = set()

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


def load_seen():
    global SEEN
    try:
        with open(SEEN_FILE, "r", encoding="utf-8") as f:
            SEEN = set(json.load(f))
    except (FileNotFoundError, json.JSONDecodeError, TypeError):
        SEEN = set()


def save_seen():
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(sorted(SEEN)[-5000:], f, ensure_ascii=False, indent=2)


def make_exchange(exchange_id):
    cls = getattr(ccxt, exchange_id)
    return cls({"enableRateLimit": True, "timeout": 20000,
                "options": {"defaultType": "spot"}})


def pct_spread(ticker):
    bid, ask = ticker.get("bid"), ticker.get("ask")
    if not bid or not ask or bid <= 0:
        return None
    return (ask - bid) / ((ask + bid) / 2) * 100


def score_signal(volume_ratio, price_change, spread, quote_volume, tf_confirmations):
    volume_score = min(30, max(0, (volume_ratio - 1) * 7.5))
    price_score = min(20, max(0, price_change * 8))
    liquidity_score = min(20, max(0, quote_volume / 1_000_000 * 5))
    spread_score = max(0, 20 * (1 - spread / MAX_SPREAD_PCT))
    confirmation_score = min(10, tf_confirmations * 3.4)
    return round(volume_score + price_score + liquidity_score + spread_score + confirmation_score)


def send_telegram(row):
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        logging.info("Telegram not configured; signal remains in logs")
        return
    message = (
        f"🚨 SPOT VOLUME ALERT\n"
        f"{row['exchange']} | {row['symbol']} | {row['timeframe']}\n"
        f"Score: {row['score_0_100']}/100\n"
        f"Volume: x{row['volume_vs_20_candles']} vs 20 candles\n"
        f"Candle: +{row['candle_change_pct']}% | 24h: {row['ticker_24h_change_pct']}%\n"
        f"24h turnover: ${row['quote_volume_24h_usdt']:,.0f}\n"
        f"Spread: {row['spread_pct']}%\n"
        f"Confirmed timeframes: {row['timeframes_confirmed']}\n"
        f"Watchlist only — not a buy instruction."
    )
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    data = urllib.parse.urlencode({"chat_id": chat_id, "text": message}).encode()
    try:
        req = urllib.request.Request(url, data=data, method="POST")
        with urllib.request.urlopen(req, timeout=15) as response:
            if response.status != 200:
                logging.warning("Telegram returned HTTP %s", response.status)
    except Exception as exc:
        logging.warning("Telegram notification failed: %s", exc)


def append_signal(row):
    exists = os.path.exists(OUTPUT)
    with open(OUTPUT, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(row.keys()))
        if not exists:
            writer.writeheader()
        writer.writerow(row)


def analyze_symbol(exchange, exchange_id, symbol, ticker, quote_volume, spread):
    found = []
    for tf in TIMEFRAMES:
        try:
            candles = exchange.fetch_ohlcv(symbol, timeframe=tf, limit=CANDLE_LIMIT)
            if len(candles) < 23:
                continue
            closed = candles[:-1]  # exclude the still-forming candle
            signal_candle = closed[-1]
            previous = closed[-21:-1]
            previous_turnovers = [c[5] * c[4] for c in previous]
            baseline = sum(previous_turnovers) / len(previous_turnovers)
            signal_turnover = signal_candle[5] * signal_candle[4]
            ratio = signal_turnover / baseline if baseline > 0 else 0
            candle_move = ((signal_candle[4] - signal_candle[1]) / signal_candle[1] * 100
                           if signal_candle[1] else 0)
            if ratio >= MIN_VOLUME_RATIO and candle_move >= 0.3:
                found.append({"timeframe": tf, "volume_ratio": ratio,
                              "candle_move": candle_move, "candle_ts": signal_candle[0]})
        except Exception as exc:
            logging.debug("%s %s %s: %s", exchange_id, symbol, tf, exc)
    if not found:
        return None

    best = max(found, key=lambda x: x["volume_ratio"])
    price_change = float(ticker.get("percentage") or 0)
    score = score_signal(best["volume_ratio"], price_change, spread,
                         quote_volume, len(found))
    if score < 65:
        return None

    key = f"{exchange_id}|{symbol}|{best['timeframe']}|{best['candle_ts']}"
    if key in SEEN:
        return None
    SEEN.add(key)
    return {
        "detected_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "exchange": exchange_id.upper(), "symbol": symbol,
        "timeframe": best["timeframe"], "score_0_100": score,
        "volume_vs_20_candles": round(best["volume_ratio"], 2),
        "candle_change_pct": round(best["candle_move"], 2),
        "ticker_24h_change_pct": round(price_change, 2),
        "quote_volume_24h_usdt": round(quote_volume, 2),
        "spread_pct": round(spread, 3), "timeframes_confirmed": len(found),
        "status": "WATCHLIST_ONLY",
    }


def scan_once():
    for exchange_id in EXCHANGES:
        exchange = make_exchange(exchange_id)
        try:
            exchange.load_markets()
            tickers = exchange.fetch_tickers()
            candidates = []
            for symbol, ticker in tickers.items():
                market = exchange.markets.get(symbol, {})
                if not market or not market.get("spot") or not market.get("active", True):
                    continue
                if not symbol.endswith("/" + QUOTE):
                    continue
                quote_volume = ticker.get("quoteVolume")
                if quote_volume is None or quote_volume < MIN_QUOTE_VOLUME_24H:
                    continue
                spread = pct_spread(ticker)
                if spread is None or spread > MAX_SPREAD_PCT:
                    continue
                if float(ticker.get("percentage") or 0) < MIN_PRICE_CHANGE_PCT:
                    continue
                candidates.append((quote_volume, symbol, ticker, spread))
            candidates.sort(reverse=True, key=lambda x: x[0])
            logging.info("%s: %d liquid candidates", exchange_id, len(candidates))
            for quote_volume, symbol, ticker, spread in candidates[:MAX_SYMBOLS_PER_EXCHANGE]:
                result = analyze_symbol(exchange, exchange_id, symbol, ticker, quote_volume, spread)
                if result:
                    append_signal(result)
                    send_telegram(result)
                    logging.info("SIGNAL score=%s %s %s %s volume=x%s",
                                 result["score_0_100"], result["exchange"], symbol,
                                 result["timeframe"], result["volume_vs_20_candles"])
        except Exception as exc:
            logging.warning("%s scan failed: %s", exchange_id, exc)
        finally:
            try:
                exchange.close()
            except Exception:
                pass


def main():
    parser = argparse.ArgumentParser(description="Read-only spot volume anomaly scanner")
    parser.add_argument("--once", action="store_true", help="run one scan and exit")
    args = parser.parse_args()
    logging.info("READ-ONLY mode. No orders, no exchange API keys. Signals are not buy recommendations.")
    load_seen()
    scan_once()
    save_seen()


if __name__ == "__main__":
    main()
