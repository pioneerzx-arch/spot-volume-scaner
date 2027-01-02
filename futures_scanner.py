#!/usr/bin/env python3
"""Read-only USDT perpetual scanner. Public market data only; never places orders."""
import json, logging, os, time, urllib.parse, urllib.request
from datetime import datetime, timezone
import ccxt

EXCHANGES = ("bingx",)
TIMEFRAMES = ("5m", "15m", "1h", "4h", "1d")
ENTRY_TIMEFRAMES = ("15m", "1h")
ALIGNMENT_TIMEFRAMES = ("5m", "15m", "1h", "4h")
# Broader universe: include smaller-cap contracts, while retaining liquidity/spread guards.
MIN_TURNOVER = 500_000
MAX_SPREAD = 0.12
MIN_VOL_RATIO = 2.2
MAX_SYMBOLS = 80
STATE = "futures_seen.json"
OI_FILE = "oi_history.json"
SNAPSHOT_FILE = "market_snapshot.json"
PREVIOUS_FILE = "previous_snapshot.json"
STATUS_FILE = "scanner_status.json"
SEEN = set()
OI_HISTORY = {}
SNAPSHOT = {"updated_at": None, "mode": "READ_ONLY", "exchanges": {}}
PREV_SNAPSHOT = {}
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


def read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError, TypeError):
        return default


def notify(msg):
    # Telegram delivery is paused for the improved test scanner; scanning/logging continue.
    if os.getenv("TELEGRAM_ENABLED", "false").strip().lower() not in ("1", "true", "yes", "on"):
        logging.info("Telegram delivery disabled; notification suppressed")
        return False
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat = os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat:
        logging.warning("Telegram secrets missing")
        return
    data = urllib.parse.urlencode({"chat_id": chat, "text": msg}).encode()
    req = urllib.request.Request("https://api.telegram.org/bot" + token + "/sendMessage", data=data)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            payload = json.loads(r.read().decode("utf-8"))
            if r.status == 200 and payload.get("ok") is True:
                message_id = payload.get("result", {}).get("message_id")
                logging.info("Telegram delivery confirmed; message_id=%s", message_id)
                return True
            logging.error("Telegram API rejected message: %s", payload.get("description", payload))
            return False
    except Exception as e:
        logging.error("Telegram delivery failed: %s", e)
        return False


def send_status_if_due(errors):
    status = read_json(STATUS_FILE, {})
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    error_text = "; ".join(errors)[:700] if errors else None
    previous_error = status.get("last_error")

    # One-time delivery diagnostic. It retries on the next run until Telegram
    # explicitly confirms delivery, then stays quiet.
    if not status.get("telegram_diagnostic_sent"):
        diagnostic_ok = notify(
            "🧪 FUTURES SCANNER TELEGRAM TEST\n"
            "Telegram connection and message delivery are working.\n"
            f"Time (UTC): {now_iso}\n"
            "This is a one-time diagnostic, not a trading signal."
        )
        if diagnostic_ok:
            status["telegram_diagnostic_sent"] = True

    if error_text:
        if error_text != previous_error:
            notify(
                "⚠️ FUTURES SCANNER ERROR\n"
                "BingX scan failed.\n"
                f"Time (UTC): {now_iso}\n"
                f"Reason: {error_text}\n"
                "The scanner will retry on the next scheduled run."
            )
            status["last_error"] = error_text
    else:
        if previous_error:
            notify(
                "✅ FUTURES SCANNER RECOVERED\n"
                "BingX market data is available again.\n"
                f"Time (UTC): {now_iso}"
            )
            status["last_error"] = None

    # Periodic RUNNING heartbeat intentionally disabled; Telegram will receive
    # trading alerts and meaningful error/recovery notices only.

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
    """Median of three short-interval order-book samples; return pressure and stability."""
    samples = []
    for idx in range(3):
        book = optional(ex.fetch_order_book, symbol, 20)
        if book:
            bids = sum(p * a for p, a in book.get("bids", [])[:10])
            asks = sum(p * a for p, a in book.get("asks", [])[:10])
            if bids + asks:
                samples.append(bids / (bids + asks))
        if idx < 2:
            time.sleep(0.8)
    if not samples:
        return None, 0
    samples.sort()
    pressure = samples[len(samples) // 2]
    stability = sum(1 for value in samples if (value >= 0.5) == (pressure >= 0.5))
    return pressure, stability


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
        # The reference range excludes both confirmation candles.
        prior_high = max(x[2] for x in closed[-22:-2])
        prior_low = min(x[3] for x in closed[-22:-2])
        side_up = move >= 0
        breakout_level = prior_high if side_up else prior_low
        previous_close = closed[-2][4]
        close_position = ((c[4] - c[3]) / (c[2] - c[3])) if c[2] > c[3] else 0.5
        breakout = (
            c[4] > prior_high and previous_close > prior_high and close_position >= 0.65
            if side_up else
            c[4] < prior_low and previous_close < prior_low and close_position <= 0.35
        )
        # ATR and recent range are used to calculate reference risk levels.
        trs = []
        for idx in range(max(1, len(closed) - 14), len(closed)):
            prev_close = closed[idx - 1][4]
            high, low = closed[idx][2], closed[idx][3]
            trs.append(max(high - low, abs(high - prev_close), abs(low - prev_close)))
        atr = sum(trs) / len(trs) if trs else None
        metrics[tf] = {
            "volume_ratio": round(ratio, 3),
            "candle_change_pct": round(move, 3),
            "close": c[4],
            "candle_ts": c[0],
            "breakout": bool(breakout),
            "breakout_level": breakout_level,
            "close_position": round(close_position, 3),
            "atr": round(atr, 10) if atr is not None else None,
            "atr_pct": round((atr / c[4]) * 100, 3) if atr is not None and c[4] else None,
        }
        # Entry candidates remain on faster charts; 4h/1d provide trend context.
        if tf in ENTRY_TIMEFRAMES and ratio >= MIN_VOL_RATIO and abs(move) >= 0.15:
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


def analyze(ex, eid, symbol, ticker, turnover, sp):
    metrics, found = candle_metrics(ex, symbol)
    oi = get_oi(ex, symbol)
    funding = get_funding(ex, symbol)
    pressure, book_stability = book_pressure(ex, symbol)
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
        "orderbook_stable_samples": book_stability,
        "timeframes": metrics,
        "signal_side": side,
        "signal_timeframes": len(found),
    }
    reversal_from = None
    previous = PREV_SNAPSHOT.get("exchanges", {}).get(eid, {}).get("markets", [])
    old_item = next((x for x in previous if x.get("symbol") == symbol), None)
    if old_item and old_item.get("signal_side") in ("LONG", "SHORT"):
        old_side = old_item["signal_side"]
        m5 = metrics.get("5m", {})
        m5_move = number(m5.get("candle_change_pct"))
        # Send a weakening alert only when BOTH price momentum and the order book
        # strongly oppose the previous bias. Minor counter-moves are intentionally silent.
        reversal = ((old_side == "LONG" and m5_move is not None and m5_move <= -0.5) or
                    (old_side == "SHORT" and m5_move is not None and m5_move >= 0.5))
        pressure_against = ((old_side == "LONG" and pressure is not None and pressure <= 0.40) or
                            (old_side == "SHORT" and pressure is not None and pressure >= 0.60))
        if reversal and pressure_against:
            if side in ("LONG", "SHORT") and side != old_side:
                reversal_from = old_side
            extreme = ((old_side == "LONG" and pressure <= 0.30) or
                       (old_side == "SHORT" and pressure >= 0.70))
            severity = "CRITICAL" if abs(m5_move) >= 0.8 and extreme else "HIGH"
            warn_ts = m5.get("candle_ts") or int(time.time() // 300) * 300000
            # One alert per symbol/bias/severity per 30-minute window; stronger
            # CRITICAL alerts have their own key and can escalate a HIGH warning.
            bucket = int(time.time() // 1800)
            warn_key = f"WEAKEN|{eid}|{symbol}|{old_side}|{severity}|{bucket}"
            if warn_key not in SEEN:
                SEEN.add(warn_key)
                cause = "price reversal + strong opposing order-book pressure"
                notify(
                    f"!TEST!\nFUTURES SETUP WEAKENING — {severity}\n{eid.upper()} | {symbol}\n"
                    f"Previous bias: {old_side} | Current price: {last}\n"
                    f"5m candle: {m5_move:+.3f}% | Book bid share: {pressure * 100:.1f}%\n"
                    f"Reason: {cause}\n"
                    "Manual review required; this is not an automatic exit instruction."
                )

    if strongest:
        tf, ratio, move, ts, breakout = strongest
        aligned_tfs = [
            chart for chart in ALIGNMENT_TIMEFRAMES
            if chart in metrics and (
                (side == "LONG" and metrics[chart]["candle_change_pct"] > 0) or
                (side == "SHORT" and metrics[chart]["candle_change_pct"] < 0)
            )
        ]
        aligned_timeframes = len(aligned_tfs)
        daily_move = number(metrics.get("1d", {}).get("candle_change_pct"))
        daily_context = (
            "LONG" if daily_move is not None and daily_move > 0 else
            "SHORT" if daily_move is not None and daily_move < 0 else "FLAT/NA"
        )
        score, book_aligned, checks = adaptive_quality(
            side, ratio, move, oi_delta, pressure, breakout,
            aligned_timeframes, turnover, sp
        )
        daily_opposed = daily_context in ("LONG", "SHORT") and daily_context != side
        if daily_opposed:
            score = max(0, score - 15)
            checks.append("against 1D trend (-15)")
        atr_pct = number(metrics.get(tf, {}).get("atr_pct"))
        late_entry = (
            (atr_pct is not None and abs(move) > max(1.5 * atr_pct, 0.9))
            or abs(move) >= 2.5
        )
        if late_entry:
            checks.append("late-entry risk")
        stable_book = book_stability >= 2
        strong_book = (
            pressure is not None and
            ((side == "LONG" and pressure >= 0.60) or
             (side == "SHORT" and pressure <= 0.40))
        )
        # QUALITY is deliberately less restrictive than PREMIUM so useful
        # setups are not discarded by a single borderline confirmation.
        quality_book = (
            pressure is not None and
            ((side == "LONG" and pressure >= 0.55) or
             (side == "SHORT" and pressure <= 0.45))
        )
        quality_candidate = (
            score >= 75 and oi_delta is not None and oi_delta >= 0.30
            and quality_book and breakout and stable_book and not late_entry
        )
        # PREMIUM retains the stricter original confirmation thresholds.
        premium_candidate = (
            score >= 85 and oi_delta is not None and oi_delta >= 0.50
            and strong_book and breakout and stable_book and not late_entry
            and aligned_timeframes >= 2 and not daily_opposed
        )
        early_candidate = (
            ratio >= MIN_VOL_RATIO and abs(move) >= 0.20
            and aligned_timeframes >= 1 and not late_entry
        )
        tier = "PREMIUM" if premium_candidate else "QUALITY" if quality_candidate else "EARLY" if early_candidate else None
        if tier:
            key = f"{tier}|{eid}|{symbol}|{tf}|{ts}|{side}"
            if key not in SEEN:
                SEEN.add(key)
                if tier == "EARLY":
                    if pressure is not None:
                        bid_share = pressure * 100
                        ask_share = 100 - bid_share
                        book_text = (
                            f"Bids {bid_share:.1f}% | Asks {ask_share:.1f}% "
                            f"| Stability {book_stability}/3"
                        )
                    else:
                        book_text = "Unavailable"
                    notify(
                        f"!TEST!\n👀 FUTURES EARLY — OBSERVATION ONLY\n{eid.upper()} | {symbol} | {tf}\n"
                        f"Bias: {side} | Volume x{ratio:.2f} | Candle {move:+.2f}%\n"
                        f"Order Book: {book_text}\n"
                        f"Aligned TFs: {aligned_timeframes}/4 | 1D: {daily_context}\n"
                        "Not a confirmed entry. Order-book data is informational, not confirmation."
                    )
                    logging.info("%s %s %s EARLY x%.2f", eid, symbol, side, ratio)
                else:
                    ftxt = f"{funding * 100:.4f}%" if funding is not None else "n/a"
                    oitxt = f"{oi:.2f}" if oi is not None else "n/a"
                    odtxt = f"{oi_delta:+.2f}%" if oi_delta is not None else "not enough history"
                    ptxt = f"{pressure * 100:.1f}% bids" if pressure is not None else "n/a"
                    checktxt = ", ".join(checks) if checks else "limited confirmation"
                    atr = number(metrics.get(tf, {}).get("atr"))
                    if last is not None and atr is not None and atr > 0:
                        risk_distance = max(atr * 1.5, last * 0.002)
                        if side == "LONG":
                            stop = last - risk_distance
                            target1 = last + risk_distance
                            target2 = last + risk_distance * 2
                        else:
                            stop = last + risk_distance
                            target1 = last - risk_distance
                            target2 = last - risk_distance * 2
                        risk_text = (
                            f"Reference entry: {last:g} | Stop: {stop:g} | "
                            f"TP1: {target1:g} (1:1) | TP2: {target2:g} (1:2)"
                        )
                    else:
                        risk_text = "Reference entry/SL/TP: unavailable (ATR data missing)"
                    title = "🚨 FUTURES PREMIUM SETUP" if tier == "PREMIUM" else "🟡 FUTURES QUALITY SETUP"
                    if reversal_from:
                        title = f"🔄 {tier} REVERSAL — {reversal_from} → {side}"
                    msg = (
                        f"!TEST!\n{title}\n{eid.upper()} | {symbol} | {tf}\n"
                        f"Bias: {side} | Quality: {score}/100\n"
                        f"Price: {last} | Volume x{ratio:.2f} | Candle {move:+.2f}%\n"
                        f"{risk_text}\n"
                        f"24h turnover: {turnover:,.0f} USDT | Spread: {sp:.3f}%\n"
                        f"Funding: {ftxt} | OI: {oitxt} | OI change: {odtxt} | Book: {ptxt}\n"
                        f"Breakout: confirmed | Book stability: {book_stability}/3 | "
                        f"Aligned TFs: {aligned_timeframes}/4 | 1D context: {daily_context}\n"
                        f"Quality checks: {checktxt}\n"
                        "READ-ONLY: no orders. Levels are estimates, not trade instructions."
                    )
                    notify(msg)
                    logging.info("%s %s %s %s quality=%d x%.2f", eid, symbol, side, tier, score, ratio)
        else:
            logging.info(
                "%s %s %s rejected: quality=%d OI=%s book=%s breakout=%s aligned_tfs=%d",
                eid, symbol, side, score, oi_delta, pressure, breakout, aligned_timeframes
            )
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
