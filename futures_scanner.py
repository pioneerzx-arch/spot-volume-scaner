#!/usr/bin/env python3
"""Read-only USDT perpetual scanner. Public market data only; never places orders."""
import json, logging, os, time, urllib.parse, urllib.request
from datetime import datetime, timezone
import ccxt

EXCHANGES = ("bingx",)
TIMEFRAMES = ("5m", "15m", "1h")
MIN_TURNOVER = 2_000_000
MAX_SPREAD = 0.15
MIN_VOL_RATIO = 2.2
MAX_SYMBOLS = 15
STATE = "futures_seen.json"
OI_FILE = "oi_history.json"
SNAPSHOT_FILE = "market_snapshot.json"
PREVIOUS_FILE = "previous_snapshot.json"
STATUS_FILE = "scanner_status.json"\nOUTCOME_FILE = "signal_outcomes.json"
SEEN = set()
OI_HISTORY = {}
SNAPSHOT = {"updated_at": None, "mode": "READ_ONLY", "exchanges": {}}
PREV_SNAPSHOT = {}\nOUTCOMES = {"pending": [], "completed": []}
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


def read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError, TypeError):
        return default


def notify(msg):
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat = os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat:
        logging.warning("Telegram secrets missing")
        return
    data = urllib.parse.urlencode({"chat_id": chat, "text": msg}).encode()
    req = urllib.request.Request("https://api.telegram.org/bot" + token + "/sendMessage", data=data)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            if r.status != 200:
                logging.warning("Telegram HTTP %s", r.status)
    except Exception as e:
        logging.warning("Telegram error: %s", e)


def send_status_if_due(errors):
    status = read_json(STATUS_FILE, {})
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    error_text = "; ".join(errors)[:700] if errors else None
    previous_error = status.get("last_error")

    if error_text:
        if error_text != previous_error:
            notify(
                "⚠️ FUTURES SCANNER ERROR\\n"
                "BingX scan failed.\\n"
                f"Time (UTC): {now_iso}\\n"
                f"Reason: {error_text}\\n"
                "The scanner will retry on the next scheduled run."
            )
            status["last_error"] = error_text
    else:
        if previous_error:
            notify(
                "✅ FUTURES SCANNER RECOVERED\\n"
                "BingX market data is available again.\\n"
                f"Time (UTC): {now_iso}"
            )
            status["last_error"] = None

        last_ping = status.get("last_heartbeat")
        due = True
        if last_ping:
            try:
                from datetime import timedelta
                due = now - datetime.fromisoformat(last_ping) >= timedelta(hours=1)
            except (TypeError, ValueError):
                due = True
        if due:
            scanned = SNAPSHOT.get("exchanges", {}).get("bingx", {}).get("contracts_scanned", 0)
            notify(
                "🟢 FUTURES SCANNER STATUS: RUNNING\\n"
                "Exchange: BingX | Market data: OK\\n"
                f"Contracts scanned: {scanned}\\n"
                f"Time (UTC): {now_iso}\\n"
                "Mode: read-only; no orders are placed."
            )
            status["last_heartbeat"] = now_iso

    with open(STATUS_FILE, "w", encoding="utf-8") as f:
        json.dump(status, f, ensure_ascii=False, indent=2)


def optional(fn, *args):
    try:
        return fn(*args)
    except Exception as e:
        logging.debug("Optional endpoint unavailable: %s", e)
        return None


def spread(t):
    b, a = t.get("bid"), t.get("ask")
    return ((a - b) / ((a + b) / 2) * 100) if b and a and a >= b else None


def number(value):
    try:
        v = float(value)
        return v if v == v and abs(v) != float("inf") else None
    except (TypeError, ValueError):
        return None


def oi_change(eid, symbol, oi):
    """Compare current OI with the closest stored sample at least ~5m old."""
    if oi is None:
        return None
    key = eid + "|" + symbol
    now = int(time.time())
    samples = OI_HISTORY.setdefault(key, [])
    baseline = None
    for sample in reversed(samples):
        age = now - sample["ts"]
        if age >= 240:
            baseline = sample
            break
    samples.append({"ts": now, "oi": oi})
    OI_HISTORY[key] = samples[-36:]
    if baseline and baseline["oi"]:
        return (oi / baseline["oi"] - 1) * 100
    return None


def get_oi(ex, symbol):
    if not ex.has.get("fetchOpenInterest"):
        return None
    result = optional(ex.fetch_open_interest, symbol)
    if not isinstance(result, dict):
        return None
    return number(result.get("openInterestValue") or result.get("openInterestAmount") or result.get("openInterest"))


def get_funding(ex, symbol):
    if not ex.has.get("fetchFundingRate"):
        return None
    result = optional(ex.fetch_funding_rate, symbol)
    return number(result.get("fundingRate")) if isinstance(result, dict) else None


def book_pressure(ex, symbol):
    book = optional(ex.fetch_order_book, symbol, 20)
    if not book:
        return None
    bids = sum(p * a for p, a in book.get("bids", [])[:10])
    asks = sum(p * a for p, a in book.get("asks", [])[:10])
    return bids / (bids + asks) if bids + asks else None


def candle_metrics(ex, symbol):
    found = []
    metrics = {}
    for tf in TIMEFRAMES:
        rows = optional(ex.fetch_ohlcv, symbol, tf, None, 27)
        if not rows or len(rows) < 23:
            continue
        closed = rows[:-1]
        c = closed[-1]
        base = sum(x[5] * x[4] for x in closed[-21:-1]) / 20
        quote_volume = c[5] * c[4]
        ratio = quote_volume / base if base else 0
        move = ((c[4] - c[1]) / c[1] * 100) if c[1] else 0
        prior_high = max(x[2] for x in closed[-21:-1])
        prior_low = min(x[3] for x in closed[-21:-1])
        breakout = c[4] > prior_high if move >= 0 else c[4] < prior_low
        metrics[tf] = {
            "volume_ratio": round(ratio, 3),
            "candle_change_pct": round(move, 3),
            "close": c[4],
            "candle_ts": c[0],
            "breakout": bool(breakout),
        }
        if ratio >= MIN_VOL_RATIO and abs(move) >= 0.15:
            found.append((tf, ratio, move, c[0], bool(breakout)))
    return metrics, found



def adaptive_quality(side, ratio, move, oi_delta, pressure, breakout, aligned_timeframes, turnover, sp):
    """Adaptive directional quality score; missing optional data gives no bonus."""
    score = 0
    checks = []
    if ratio >= 5:
        score += 25
        checks.append("volume strong")
    elif ratio >= 3.5:
        score += 20
        checks.append("volume good")
    elif ratio >= 2.5:
        score += 15
        checks.append("volume elevated")
    if abs(move) >= 0.5:
        score += 15
    elif abs(move) >= 0.25:
        score += 10
    if oi_delta is not None:
        if oi_delta > 0.5:
            score += 20
            checks.append("OI rising")
        elif oi_delta > 0.15:
            score += 15
            checks.append("OI rising")
        elif oi_delta >= 0:
            score += 5
            checks.append("OI flat")
        else:
            score -= 15
            checks.append("OI falling")
    book_aligned = False
    if pressure is not None:
        if side == "LONG":
            book_aligned = pressure >= 0.55
            if pressure >= 0.60:
                score += 20
                checks.append("buyers dominate")
            elif pressure >= 0.55:
                score += 15
                checks.append("buyers lead")
            elif pressure >= 0.50:
                score += 5
            elif pressure <= 0.40:
                score -= 15
                checks.append("book against LONG")
        else:
            book_aligned = pressure <= 0.45
            if pressure <= 0.40:
                score += 20
                checks.append("sellers dominate")
            elif pressure <= 0.45:
                score += 15
                checks.append("sellers lead")
            elif pressure <= 0.50:
                score += 5
            elif pressure >= 0.60:
                score -= 15
                checks.append("book against SHORT")
    if breakout:
        score += 15
        checks.append("breakout")
    if aligned_timeframes >= 3:
        score += 20
        checks.append("3+ timeframes")
    elif aligned_timeframes >= 2:
        score += 15
        checks.append("2 timeframes")
    if turnover >= 10_000_000:
        score += 5
    if sp is not None and sp <= 0.03:
        score += 5
    return max(0, min(100, int(score))), book_aligned, checks



def update_outcomes(symbol, price):
    """Record realized price change at 15/30/60 minutes for previously alerted setups."""
    if price is None:
        return
    now = int(time.time())
    remaining = []
    for item in OUTCOMES.get("pending", []):
        if item.get("symbol") != symbol:
            remaining.append(item)
            continue
        age = now - item["ts"]
        for label, seconds in (("15m", 900), ("30m", 1800), ("60m", 3600)):
            if age >= seconds and label not in item["results"]:
                raw = (price / item["entry"] - 1) * 100 if item.get("entry") else None
                signed = raw if item.get("side") == "LONG" else -raw
                item["results"][label] = round(signed, 3) if signed is not None else None
        if len(item["results"]) == 3:
            OUTCOMES.setdefault("completed", []).append(item)
        else:
            remaining.append(item)
    OUTCOMES["pending"] = remaining
    OUTCOMES["completed"] = OUTCOMES.get("completed", [])[-1000:]



def analyze(ex, eid, symbol, ticker, turnover, sp):
    metrics, found = candle_metrics(ex, symbol)
    oi = get_oi(ex, symbol)
    funding = get_funding(ex, symbol)
    pressure = book_pressure(ex, symbol)
    oi_delta = oi_change(eid, symbol, oi)
    last = number(ticker.get("last"))
    side = None
    strongest = None
    if found:
        strongest = max(found, key=lambda x: x[1])
        side = "LONG" if strongest[2] > 0 else "SHORT"
    snapshot_item = {
        "symbol": symbol,
        "price": last,
        "turnover_24h_usdt": round(turnover, 2),
        "spread_pct": round(sp, 5) if sp is not None else None,
        "funding_rate": funding,
        "funding_pct": round(funding * 100, 5) if funding is not None else None,
        "open_interest": oi,
        "oi_change_since_5m_plus_pct": round(oi_delta, 3) if oi_delta is not None else None,
        "orderbook_bid_share_pct": round(pressure * 100, 1) if pressure is not None else None,
        "timeframes": metrics,
        "signal_side": side,
        "signal_timeframes": len(found),
    }
    previous = PREV_SNAPSHOT.get("exchanges", {}).get(eid, {}).get("markets", [])
    old_item = next((x for x in previous if x.get("symbol") == symbol), None)
    if old_item and old_item.get("signal_side") in ("LONG", "SHORT"):
        old_side = old_item["signal_side"]
        m5 = metrics.get("5m", {})
        m5_move = number(m5.get("candle_change_pct"))
        reversal = ((old_side == "LONG" and m5_move is not None and m5_move <= -0.4) or
                    (old_side == "SHORT" and m5_move is not N    update_outcomes(symbol, last)
    if strongest:
        tf, ratio, move, ts, breakout = strongest
        aligned_found = [x for x in found if (x[2] > 0 and side == "LONG") or (x[2] < 0 and side == "SHORT")]
        aligned_timeframes = len({x[0] for x in aligned_found})
        score, book_aligned, checks = adaptive_quality(
            side, ratio, move, oi_delta, pressure, breakout,
            aligned_timeframes, turnover, sp
        )
        if score >= 65:
            key = f"{eid}|{symbol}|{tf}|{ts}|{side}"
            if key not in SEEN:
                SEEN.add(key)
                candidate = (
                    score >= 80 and oi_delta is not None and oi_delta > 0.15
                    and book_aligned and (breakout or abs(move) >= 0.45)
                )
                confirmed = (
                    score >= 85 and oi_delta is not None and oi_delta > 0.15
                    and book_aligned and breakout and aligned_timeframes >= 2
                )
                phase = "CONFIRMED SETUP" if confirmed else ("ENTRY CANDIDATE" if candidate else "EARLY WARNING")
                ftxt = f"{funding * 100:.4f}%" if funding is not None else "n/a"
                oitxt = f"{oi:.2f}" if oi is not None else "n/a"
                odtxt = f"{oi_delta:+.2f}%" if oi_delta is not None else "not enough history"
                ptxt = f"{pressure * 100:.0f}% bids" if pressure is not None else "n/a"
                checktxt = ", ".join(checks) if checks else "limited confirmation"
                msg = (
                    f"FUTURES {phase}\\n{eid.upper()} | {symbol} | {tf}\\n"
                    f"Bias: {side} | Quality: {score}/100\\n"
                    f"Price: {last} | Volume x{ratio:.2f} | Candle {move:+.2f}%\\n"
                    f"24h turnover: {turnover:,.0f} USDT | Spread: {sp:.3f}%\\n"
                    f"Funding: {ftxt} | OI: {oitxt} | OI change: {odtxt} | Book: {ptxt}\\n"
                    f"Breakout: {'yes' if breakout else 'no'} | Signal timeframes: {aligned_timeframes}\\n"
                    f"Quality checks: {checktxt}\\n"
                    "READ-ONLY: no orders. A scanner signal is not a trade instruction."
                )
                notify(msg)
                if candidate or confirmed:
                    OUTCOMES.setdefault("pending", []).append({
                        "symbol": symbol, "side": side, "entry": last,
                        "ts": int(time.time()), "quality": score, "phase": phase,
                        "results": {}
                    })
                    OUTCOMES["pending"] = OUTCOMES["pending"][-300:]
                logging.info("%s %s %s %s quality=%d phase=%s x%.2f", eid, symbol, side, tf, score, phase, ratio)
        else:
            logging.info("%s %s %s rejected by adaptive filter: quality=%d", eid, symbol, side, score)
lse "n/a"
                checktxt = ", ".join(checks) if checks else "limited confirmation"
                msg = (
                    f"FUTURES {phase}\\n{eid.upper()} | {symbol} | {tf}\\n"
                    f"Bias: {side} | Quality: {score}/100\\n"
                    f"Price: {last} | Volume x{ratio:.2f} | Candle {move:+.2f}%\\n"
                    f"24h turnover: {turnover:,.0f} USDT | Spread: {sp:.3f}%\\n"
                    f"Funding: {ftxt} | OI: {oitxt} | OI change: {odtxt} | Book: {ptxt}\\n"
                    f"Breakout: {'yes' if breakout else 'no'} | Signal timeframes: {aligned_timeframes}\\n"
                    f"Quality checks: {checktxt}\\n"
                    "READ-ONLY: no orders. A scanner signal is not a trade instruction."
                )
                notify(msg)
                logging.info("%s %s %s %s quality=%d x%.2f", eid, symbol, side, tf, score, ratio)
        else:
            logging.info("%s %s %s rejected by adaptive filter: quality=%d", eid, symbol, side, score)
    return snapshot_item


def scan(eid):
    opts = {"defaultType": "swap"}
    if eid == "binanceusdm":
        opts["defaultType"] = "future"
    ex = getattr(ccxt, eid)({"enableRateLimit": True, "timeout": 25000, "options": opts})
    try:
        ex.load_markets()
        tickers = ex.fetch_tickers()
        candidates = []
        for sym, t in tickers.items():
            m = ex.markets.get(sym, {})
            if not m or not m.get("swap") or not m.get("active", True):
                continue
            if m.get("settle") != "USDT" and m.get("quote") != "USDT":
                continue
            q = number(t.get("quoteVolume"))
            sp = spread(t)
            if q is None or q < MIN_TURNOVER or sp is None or sp > MAX_SPREAD:
                continue
            candidates.append((q, sym, t, sp))
        candidates.sort(reverse=True, key=lambda x: x[0])
        logging.info("%s: %d eligible contracts", eid, len(candidates))
        items = []
        for q, sym, t, sp in candidates[:MAX_SYMBOLS]:
            item = analyze(ex, eid, sym, t, q, sp)
            if item:
                items.append(item)
        SNAPSHOT["exchanges"][eid] = {
            "contracts_scanned": len(items),
            "markets": items,
        }
    finally:
        optional(ex.close)


def main():
    global SEEN, OI_HISTORY
    SEEN = set(read_json(STATE, []))
    OI_HISTORY = read_json(OI_FILE, {})
    global PREV_SNAPSHOT
    PREV_SNAPSHOT = read_json(PREVIOUS_FILE, {})
    errors = []
    for eid in EXCHANGES:
        try:
            scan(eid)
        except Exception as e:
            logging.exception("%s scan failed", eid)
            errors.append(f"{eid}: {type(e).__name__}: {e}")
            SNAPSHOT["exchanges"][eid] = {"error": str(e), "markets": []}
    SNAPSHOT["updated_at"] = datetime.now(timezone.utc).isoformat()
    send_status_if_due(errors)
    with open(STATE, "w", encoding="utf-8") as f:
        json.dump(sorted(SEEN)[-5000:], f, ensure_ascii=False, indent=2)
    with open(OI_FILE, "w", encoding="utf-8") as f:
        json.dump(OI_HISTORY, f, ensure_ascii=False, separators=(",", ":"))
    with open(SNAPSHOT_FILE, "w", encoding="utf-8") as f:
        json.dump(SNAPSHOT, f, ensure_ascii=False, indent=2)
    previous = {"exchanges": {}}
    for eid, data in SNAPSHOT["exchanges"].items():
        previous["exchanges"][eid] = {
            "markets": [item for item in data.get("markets", []) if item.get("signal_side")]
        }
    with open(PREVIOUS_FILE, "w", encoding="utf-8") as f:
        json.dump(previous, f, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    logging.info("READ-ONLY mode. Public market data only; no order placement.")
    main()
