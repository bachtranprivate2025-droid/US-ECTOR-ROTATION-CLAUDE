"""Backfill the market-breadth history (Leader / Bottom scan counts, % above MAs) from free Yahoo daily bars.

The live build (build_data.market_breadth) computes today's numbers from the TradingView scanner every minute,
but cannot look back. This script rebuilds the last N sessions with the same rules, on the same universe
(today's TradingView list: US primary stocks with market cap > $300M), using yfinance daily OHLC:

  leader  = RS top 20% (0.4·Perf 3M + 0.6·Perf 6M, percentile across the universe that day),
            close > EMA20 > EMA50, close within 25% of the 52-week high
  bottom  = RS bottom 20%, close < EMA20 < EMA50, close within 25% of the 52-week low
  up4/down4 = daily change ≥ +4% / ≤ −4%;  ma20/ma50/ma200 = % of S&P 500 members above the SMA

Output: config/market_breadth_seed.json  {date: {leaders, laggards, up4, down4, ma20, ma50, ma200, n}}
Note: the universe is today's list, so older sessions carry some survivorship bias.
"""
import json
import sys
import time
import urllib.request

import numpy as np
import pandas as pd
import yfinance as yf

SESSIONS = int(sys.argv[1]) if len(sys.argv) > 1 else 160
OUT = "config/market_breadth_seed.json"
HDR = {"Content-Type": "application/json", "Origin": "https://www.tradingview.com", "Referer": "https://www.tradingview.com/"}


def tv_scan(body: dict) -> list[dict]:
    req = urllib.request.Request("https://scanner.tradingview.com/america/scan", data=json.dumps(body).encode(), headers=HDR)
    with urllib.request.urlopen(req, timeout=60) as r:
        j = json.load(r)
    return [dict(zip(body["columns"], row.get("d") or []), symbol=row.get("s")) for row in j.get("data", [])]


def main() -> int:
    uni = tv_scan({"filter": [{"left": "market_cap_basic", "operation": "egreater", "right": 3e8},
                              {"left": "type", "operation": "equal", "right": "stock"},
                              {"left": "is_primary", "operation": "equal", "right": True}],
                   "markets": ["america"], "columns": ["name"], "sort": {"sortBy": "market_cap_basic", "sortOrder": "desc"},
                   "range": [0, 6000]})
    sp = {r["name"] for r in tv_scan({"symbols": {"symbolset": ["SYML:SP;SPX"]}, "columns": ["name"], "range": [0, 600]})}
    names = sorted({r["name"] for r in uni if r.get("name")})
    ysym = {n: n.replace(".", "-").replace("/", "-") for n in names}
    print(f"universe {len(names)} · S&P 500 {len(sp)}", flush=True)

    C, H, L = {}, {}, {}
    syms = list(ysym.values())
    for i in range(0, len(syms), 150):
        chunk = syms[i:i + 150]
        for attempt in range(4):
            try:
                df = yf.download(chunk, period="2y", interval="1d", auto_adjust=True, group_by="ticker",
                                 threads=True, progress=False)
                break
            except Exception as ex:  # noqa: BLE001
                print("retry", ex, flush=True); time.sleep(20 * (attempt + 1))
        else:
            continue
        for s in chunk:
            try:
                d = df[s] if isinstance(df.columns, pd.MultiIndex) else df
            except KeyError:
                continue
            d = d.dropna(subset=["Close"])
            if len(d) < 140:
                continue
            C[s], H[s], L[s] = d["Close"], d["High"], d["Low"]
        print(f"{min(i + 150, len(syms))}/{len(syms)} downloaded, usable {len(C)}", flush=True)
        time.sleep(2)
    if len(C) < 0.7 * len(names):
        print(f"too few series ({len(C)}/{len(names)})"); return 1

    close = pd.DataFrame(C).sort_index()
    close.index = pd.to_datetime(close.index).tz_localize(None).normalize()
    close = close[~close.index.duplicated()]
    high = pd.DataFrame(H); low = pd.DataFrame(L)
    for f in (high, low):
        f.index = pd.to_datetime(f.index).tz_localize(None).normalize()
    high = high[~high.index.duplicated()].reindex(close.index); low = low[~low.index.duplicated()].reindex(close.index)
    real = close.notna().sum(axis=1)
    close = close[real >= 0.5 * close.shape[1]]          # drop holidays / stray rows (e.g. 25/12 from a few tickers)
    high, low = high.reindex(close.index), low.reindex(close.index)
    close = close.ffill(limit=3)
    e20 = close.ewm(span=20, adjust=False, min_periods=20).mean()
    e50 = close.ewm(span=50, adjust=False, min_periods=50).mean()
    s20, s50, s200 = (close.rolling(n, min_periods=n).mean() for n in (20, 50, 200))
    hi52 = high.rolling(252, min_periods=120).max(); lo52 = low.rolling(252, min_periods=120).min()
    rs = 0.4 * (close / close.shift(63) - 1) + 0.6 * (close / close.shift(126) - 1)
    pct = rs.rank(axis=1, pct=True)
    chg = (close / close.shift(1) - 1) * 100
    lead = (pct >= 0.8) & (close > e20) & (e20 > e50) & (close >= 0.75 * hi52)
    lag = (pct <= 0.2) & (close < e20) & (e20 < e50) & (close <= 1.25 * lo52)
    spc = [ysym[n] for n in names if n in sp and ysym[n] in close.columns]

    out = {}
    for dt in close.index[-SESSIONS:]:
        if rs.loc[dt].notna().sum() < 0.5 * close.shape[1]:
            continue
        row = {"leaders": int(lead.loc[dt].sum()), "laggards": int(lag.loc[dt].sum()),
               "up4": int((chg.loc[dt] >= 4).sum()), "down4": int((chg.loc[dt] <= -4).sum()), "n": int(close.loc[dt].notna().sum())}
        for k, sma in (("ma20", s20), ("ma50", s50), ("ma200", s200)):
            a = close.loc[dt, spc] > sma.loc[dt, spc]
            v = sma.loc[dt, spc].notna()
            row[k] = round(float(100.0 * a[v].sum() / max(1, v.sum())), 1)
        out[dt.strftime("%Y-%m-%d")] = row
    meta = {"source": "Yahoo Finance daily (yfinance) · universe = TradingView US stocks > $300M today",
            "built": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "universe": len(names), "usable": int(close.shape[1])}
    with open(OUT, "w") as f:
        json.dump({"meta": meta, "history": out}, f, separators=(",", ":"))
    last = list(out.items())[-3:]
    print(f"wrote {OUT}: {len(out)} sessions; last {last}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
