#!/usr/bin/env python3
"""Read-only USDT perpetual futures scanner. Never places orders."""
import json, logging, os, urllib.parse, urllib.request
import ccxt

EXCHANGES=("binanceusdm","bybit","okx","bingx")
TIMEFRAMES=("5m","15m","1h")
MIN_TURNOVER=2000000
MAX_SPREAD=0.15
MIN_VOL_RATIO=2.2
MAX_SYMBOLS=15
STATE="futures_seen.json"
SEEN=set()
logging.basicConfig(level=logging.INFO,format="%(asctime)s %(levelname)s %(message)s")

def notify(msg):
    token=os.getenv("TELEGRAM_BOT_TOKEN")
    chat=os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat:
        logging.warning("Telegram secrets missing"); return
    data=urllib.parse.urlencode({"chat_id":chat,"text":msg}).encode()
    req=urllib.request.Request("https://api.telegram.org/bot"+token+"/sendMessage",data=data)
    try:
        with urllib.request.urlopen(req,timeout=15) as r:
            if r.status!=200: logging.warning("Telegram HTTP %s",r.status)
    except Exception as e: logging.warning("Telegram error: %s",e)

def optional(fn,*args):
    try: return fn(*args)
    except Exception as e:
        logging.debug("Optional endpoint unavailable: %s",e); return None

def spread(t):
    b,a=t.get("bid"),t.get("ask")
    return ((a-b)/((a+b)/2)*100) if b and a and a>=b else None

def analyze(ex,eid,symbol,ticker,turnover,sp):
    found=[]
    for tf in TIMEFRAMES:
        rows=optional(ex.fetch_ohlcv,symbol,tf,None,27)
        if not rows or len(rows)<23: continue
        closed=rows[:-1]
        c=closed[-1]
        base=sum(x[5]*x[4] for x in closed[-21:-1])/20
        ratio=(c[5]*c[4]/base) if base else 0
        move=((c[4]-c[1])/c[1]*100) if c[1] else 0
        if ratio>=MIN_VOL_RATIO and abs(move)>=0.15:
            found.append((tf,ratio,move,c[0]))
    if not found: return
    tf,ratio,move,ts=max(found,key=lambda x:x[1])
    side="LONG" if move>0 else "SHORT"
    key=f"{eid}|{symbol}|{tf}|{ts}|{side}"
    if key in SEEN: return
    SEEN.add(key)
    funding=oi=pressure=None
    if ex.has.get("fetchFundingRate"):
        r=optional(ex.fetch_funding_rate,symbol)
        if isinstance(r,dict): funding=r.get("fundingRate")
    if ex.has.get("fetchOpenInterest"):
        r=optional(ex.fetch_open_interest,symbol)
        if isinstance(r,dict): oi=r.get("openInterestAmount") or r.get("openInterestValue")
    book=optional(ex.fetch_order_book,symbol,20)
    if book:
        bids=sum(p*a for p,a in book.get("bids",[])[:10])
        asks=sum(p*a for p,a in book.get("asks",[])[:10])
        if bids+asks: pressure=bids/(bids+asks)
    score=min(100,int(30+min(ratio,5)*8+min(turnover/10000000,2)*8+len(found)*5))
    phase="ENTRY CANDIDATE" if ratio>=3 and abs(move)>=0.35 else "EARLY WARNING"
    ftxt=(f"{funding*100:.4f}%" if isinstance(funding,(int,float)) else "n/a")
    oitxt=(f"{oi:.2f}" if isinstance(oi,(int,float)) else "n/a")
    ptxt=(f"{pressure*100:.0f}% bids" if pressure is not None else "n/a")
    msg=(f"FUTURES {phase}\n{eid.upper()} | {symbol} | {tf}\n"
         f"Bias: {side} | Score: {score}/100\n"
         f"Price: {ticker.get('last')} | Volume x{ratio:.2f} | Candle {move:+.2f}%\n"
         f"24h turnover: {turnover:,.0f} USDT | Spread: {sp:.3f}%\n"
         f"Funding: {ftxt} | OI snapshot: {oitxt} | Book: {ptxt}\n"
         f"Volume signal timeframes: {len(found)}\n"
         "READ-ONLY: no orders. Wait for confirmation; not a trade instruction.")
    notify(msg)
    logging.info("%s %s %s %s x%.2f",eid,symbol,side,tf,ratio)

def scan(eid):
    opts={"defaultType":"swap"}
    if eid=="binanceusdm": opts["defaultType"]="future"
    ex=getattr(ccxt,eid)({"enableRateLimit":True,"timeout":25000,"options":opts})
    try:
        ex.load_markets()
        tickers=ex.fetch_tickers()
        candidates=[]
        for sym,t in tickers.items():
            m=ex.markets.get(sym,{})
            if not m or not m.get("swap") or not m.get("active",True): continue
            if m.get("settle")!="USDT" and m.get("quote")!="USDT": continue
            q=t.get("quoteVolume"); sp=spread(t)
            if q is None or q<MIN_TURNOVER or sp is None or sp>MAX_SPREAD: continue
            candidates.append((q,sym,t,sp))
        candidates.sort(reverse=True,key=lambda x:x[0])
        logging.info("%s: %d eligible contracts",eid,len(candidates))
        for q,sym,t,sp in candidates[:MAX_SYMBOLS]:
            analyze(ex,eid,sym,t,q,sp)
    finally: optional(ex.close)

def main():
    global SEEN
    try:
        with open(STATE,encoding="utf-8") as f: SEEN=set(json.load(f))
    except (OSError,ValueError,TypeError): SEEN=set()
    for eid in EXCHANGES:
        try: scan(eid)
        except Exception as e: logging.warning("%s scan failed: %s",eid,e)
    with open(STATE,"w",encoding="utf-8") as f:
        json.dump(sorted(SEEN)[-5000:],f,ensure_ascii=False,indent=2)

if __name__=="__main__":
    logging.info("READ-ONLY mode. Public data only; no order placement.")
    main()
