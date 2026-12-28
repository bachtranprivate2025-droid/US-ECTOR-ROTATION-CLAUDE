#!/usr/bin/env python3
"""Build data/rotation.json for the US Sector Rotation dashboard.

Sources
- Prices (daily + 5-minute pre-market): Yahoo Finance chart API
- ETF net flow (USD, daily): ETFIQ Open Data  https://etfiq.com/data/
- Next earnings date of the representative stock: TradingView scanner
- Perpetual availability: Bybit v5 instruments-info (falls back to a stored snapshot)
- Sector breadth (% members above MA20/50/200): TradingView scanner; members from SSGA SPDR
  daily holdings, else a TradingView-industry proxy

Only the Python standard library is used, so the GitHub Action needs no installs.
Run `python scripts/build_data.py --mock` to build from synthetic prices (offline test).
"""
from __future__ import annotations

import argparse
import json
import math
import random
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
ROOT = Path(__file__).resolve().parents[1]
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"
)

# Rotation rule (same thresholds for completed sessions and pre-market)
ROT_FROM_MAX = -1.0   # source ETF performance must be <= -1%
ROT_TO_MIN = 0.5      # destination ETF performance must be >= +0.5%
ROT_SPREAD_MIN = 2.0  # spread >= 2 percentage points
PRE_FRESH_MIN = 20    # a pre-market price older than this is "delayed"
PRE_STALE_MIN = 60    # older than this: no RS
PRE_COVERAGE = 0.8    # >= 80% of ETFs must have fresh prices to confirm a pre rotation

ERRORS: list[str] = []


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- HTTP helpers
def http(url: str, data: bytes | None = None, headers: dict | None = None,
         timeout: int = 25, retries: int = 3) -> bytes:
    h = {"User-Agent": UA, "Accept": "application/json,text/plain,*/*"}
    if headers:
        h.update(headers)
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, data=data, headers=h)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (400, 401, 403, 404):
                break
        except Exception as e:  # noqa: BLE001
            last = e
        time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"{url[:90]} → {last}")


def http_json(url: str, **kw):
    return json.loads(http(url, **kw).decode("utf-8"))


# ---------------------------------------------------------------- live fetchers
class LiveFetcher:
    YAHOO_HOSTS = ("query1.finance.yahoo.com", "query2.finance.yahoo.com")

    def _yahoo(self, sym: str, params: dict) -> dict:
        q = urllib.parse.urlencode(params)
        last = None
        for host in self.YAHOO_HOSTS:
            try:
                j = http_json(f"https://{host}/v8/finance/chart/{urllib.parse.quote(sym)}?{q}")
                res = (j.get("chart") or {}).get("result") or []
                if res:
                    return res[0]
                last = (j.get("chart") or {}).get("error")
            except Exception as e:  # noqa: BLE001
                last = e
        raise RuntimeError(f"Yahoo {sym}: {last}")

    def daily(self, sym: str, rng: str = "6mo") -> list[dict]:
        res = self._yahoo(sym, {"range": rng, "interval": "1d", "includePrePost": "false",
                                "events": "div,split"})
        ts = res.get("timestamp") or []
        q = (res.get("indicators", {}).get("quote") or [{}])[0]
        adj = ((res.get("indicators", {}).get("adjclose") or [{}])[0]).get("adjclose") or [None] * len(ts)
        meta = res.get("meta") or {}
        live_px, live_t = meta.get("regularMarketPrice"), meta.get("regularMarketTime")
        live_d = datetime.fromtimestamp(live_t, NY).date() if live_t else None
        bars = []
        for i, t in enumerate(ts):
            c = q.get("close", [None])[i]
            d0 = datetime.fromtimestamp(t, NY).date()
            if c is None and live_px and d0 == live_d:
                # Yahoo often leaves today's daily bar empty (null close) during and hours after
                # the session: fill it from the live regular-market quote in meta.
                c = live_px
                hi, lo = meta.get("regularMarketDayHigh"), meta.get("regularMarketDayLow")
                bars.append({"date": d0.isoformat(), "o": (q.get("open") or [None] * len(ts))[i] or c,
                             "h": max(hi or c, c), "l": min(lo or c, c), "c": c, "adj": c,
                             "v": meta.get("regularMarketVolume") or 0})
                continue
            if c is None:
                continue
            d = datetime.fromtimestamp(t, NY).date()
            bars.append({
                "date": d.isoformat(),
                "o": q.get("open", [None])[i] or c,
                "h": q.get("high", [None])[i] or c,
                "l": q.get("low", [None])[i] or c,
                "c": c,
                "adj": adj[i] if i < len(adj) and adj[i] is not None else c,
                "v": q.get("volume", [None])[i] or 0,
            })
        # one bar per date (Yahoo can repeat the live bar)
        dedup = {}
        for b in bars:
            dedup[b["date"]] = b
        return [dedup[k] for k in sorted(dedup)]

    def intraday(self, sym: str) -> list[dict]:
        res = self._yahoo(sym, {"range": "1d", "interval": "5m", "includePrePost": "true"})
        ts = res.get("timestamp") or []
        q = (res.get("indicators", {}).get("quote") or [{}])[0]
        out = []
        for i, t in enumerate(ts):
            c = q.get("close", [None])[i]
            if c is None:
                continue
            out.append({"ts": int(t), "c": c, "v": q.get("volume", [None])[i] or 0})
        return out

    def etfiq(self, sym: str) -> dict | None:
        try:
            return http_json(f"https://etfiq.com/data/flows/funds/{sym.lower()}.json")
        except RuntimeError as e:
            if "404" in str(e):
                return None
            raise

    def earnings(self, tv_symbols: list[str]) -> dict[str, str]:
        body = json.dumps({
            "symbols": {"tickers": tv_symbols, "query": {"types": []}},
            "columns": ["earnings_release_next_date", "earnings_release_date"],
        }).encode()
        j = http_json("https://scanner.tradingview.com/america/scan", data=body,
                      headers={"Content-Type": "application/json",
                               "Origin": "https://www.tradingview.com",
                               "Referer": "https://www.tradingview.com/"})
        today = datetime.now(NY).date()
        out = {}
        for row in j.get("data", []):
            vals = [v for v in (row.get("d") or []) if isinstance(v, (int, float)) and v > 0]
            dates = sorted({datetime.fromtimestamp(v, NY).date() for v in vals})
            future = [d for d in dates if d >= today]
            if future:
                out[row["s"]] = future[0].isoformat()
        return out

    def _tv_scan(self, body: dict) -> list[dict]:
        j = http_json("https://scanner.tradingview.com/america/scan", data=json.dumps(body).encode(),
                      headers={"Content-Type": "application/json",
                               "Origin": "https://www.tradingview.com",
                               "Referer": "https://www.tradingview.com/"}, timeout=40)
        cols = body["columns"]
        return [dict(zip(cols, row.get("d") or []), symbol=row.get("s")) for row in j.get("data", [])]

    def tv_universe(self) -> list[dict]:
        return self._tv_scan({
            "filter": [{"left": "market_cap_basic", "operation": "egreater", "right": 3e8},
                       {"left": "type", "operation": "equal", "right": "stock"},
                       {"left": "is_primary", "operation": "equal", "right": True}],
            "markets": ["america"],
            "columns": ["name", "sector", "industry", "close", "SMA20", "SMA50", "SMA200",
                        "EMA20", "EMA50", "price_52_week_high", "price_52_week_low", "Perf.3M", "Perf.6M", "change"],
            "sort": {"sortBy": "market_cap_basic", "sortOrder": "desc"},
            "range": [0, 6000]})

    def tv_sp500(self) -> set[str]:
        rows = self._tv_scan({"symbols": {"symbolset": ["SYML:SP;SPX"]}, "columns": ["name"], "range": [0, 600]})
        return {r["name"] for r in rows if r.get("name")}

    def ssga_holdings(self, etf: str) -> list[str]:
        blob = http(SSGA_HOLDINGS.format(t=etf.lower()), timeout=40, retries=2,
                    headers={"Accept": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet,*/*"})
        return holdings_from_rows(read_xlsx_rows(blob))

    def daily_long(self, sym: str) -> list[dict]:
        res = self._yahoo(sym, {"range": "1y", "interval": "1d", "includePrePost": "false"})
        ts = res.get("timestamp") or []
        q = (res.get("indicators", {}).get("quote") or [{}])[0]
        out = {}
        for i, t in enumerate(ts):
            c = (q.get("close") or [None] * len(ts))[i]
            if c is not None:
                out[datetime.fromtimestamp(t, NY).date().isoformat()] = c
        return [{"date": d, "c": c} for d, c in sorted(out.items())]

    def previous_data(self) -> dict | None:
        import os
        repo = os.environ.get("GITHUB_REPOSITORY", "")
        if "/" not in repo:
            return None
        owner, name = repo.split("/", 1)
        best = None
        for url in (f"https://raw.githubusercontent.com/{repo}/live-data/rotation.json?t={int(time.time())}",
                    f"https://{owner.lower()}.github.io/{name}/data/rotation.json?t={int(time.time())}"):
            try:
                j = http_json(url, retries=2)
            except Exception as ex:  # noqa: BLE001
                log(f"previous data unavailable from {url.split('?')[0]}: {ex}")
                continue
            if best is None or str(j.get("updatedAt", "")) > str(best.get("updatedAt", "")):
                best = j
        return best

    def bybit(self) -> set[str]:
        symbols, cursor = set(), ""
        for _ in range(10):
            url = "https://api.bybit.com/v5/market/instruments-info?category=linear&limit=1000"
            if cursor:
                url += "&cursor=" + urllib.parse.quote(cursor)
            j = http_json(url, retries=2)
            if j.get("retCode") != 0:
                raise RuntimeError(f"Bybit retCode {j.get('retCode')}: {j.get('retMsg')}")
            res = j.get("result") or {}
            for it in res.get("list", []):
                if it.get("status") == "Trading":
                    symbols.add(it.get("symbol"))
            cursor = res.get("nextPageCursor") or ""
            if not cursor:
                break
        return symbols


# ---------------------------------------------------------------- mock fetcher
class MockFetcher(LiveFetcher):
    """Synthetic prices so the pipeline and UI can be tested offline."""

    def __init__(self, now_ny: datetime):
        self.now = now_ny
        self.days = []
        d = now_ny.date()
        while len(self.days) < 126:
            if d.weekday() < 5:
                self.days.append(d)
            d -= timedelta(days=1)
        self.days.reverse()
        if now_ny.time() < datetime.strptime("09:30", "%H:%M").time():
            self.days = [x for x in self.days if x < now_ny.date()]

    def daily(self, sym, rng="6mo"):
        rnd = random.Random(sym)
        drift = rnd.uniform(-0.0015, 0.002)
        vol = rnd.uniform(0.007, 0.02)
        p, out = rnd.uniform(40, 600), []
        base_v = rnd.uniform(2e6, 4e7)
        for d in self.days:
            r = rnd.gauss(drift, vol)
            o = p
            c = p * (1 + r)
            h = max(o, c) * (1 + abs(rnd.gauss(0, vol / 2)))
            l = min(o, c) * (1 - abs(rnd.gauss(0, vol / 2)))
            out.append({"date": d.isoformat(), "o": o, "h": h, "l": l, "c": c, "adj": c,
                        "v": base_v * rnd.uniform(0.5, 2.0)})
            p = c
        return out

    def intraday(self, sym):
        rnd = random.Random(sym + "pre")
        last_close = self.daily(sym)[-1]["c"]
        start = self.now.replace(hour=4, minute=0, second=0, microsecond=0)
        bars, t, p = [], start, last_close
        lag = rnd.choice([0, 0, 0, 5, 15, 30, 90])
        while t <= self.now - timedelta(minutes=lag):
            p *= 1 + rnd.gauss(0, 0.0012)
            bars.append({"ts": int(t.timestamp()), "c": p, "v": 0})
            t += timedelta(minutes=5)
        if sym == "XLB":
            return []
        return bars

    def etfiq(self, sym):
        rnd = random.Random(sym + "flow")
        if sym in ("JETS", "VNQ", "OIH", "VIS", "SLX", "GDX", "VGT"):
            return {"daily": [], "monthly": [{"m": "2026-10", "flow": rnd.gauss(0, 3e8), "src": "nport"}]}
        return {"daily": [{"d": d.isoformat(), "flow": rnd.gauss(0, 2.5e8)} for d in self.days[-14:-1]]}

    def earnings(self, tv_symbols):
        rnd = random.Random(1)
        return {s: (self.now.date() + timedelta(days=rnd.randint(1, 100))).isoformat() for s in tv_symbols}

    def bybit(self):
        raise RuntimeError("mock: Bybit offline")

    def tv_universe(self):
        rnd_ = random.Random(7)
        inds = ["Semiconductors", "Packaged Software", "Regional Banks", "Major Banks", "Biotechnology",
                "Pharmaceuticals: Major", "Medical Specialties", "Internet Retail", "Restaurants",
                "Aerospace & Defense", "Airlines", "Railroads", "Oil & Gas Production", "Contract Drilling",
                "Electric Utilities", "Real Estate Investment Trusts", "Steel", "Precious Metals",
                "Food: Major Diversified", "Internet Software/Services", "Chemicals: Specialty"]
        out = []
        for i in range(900):
            c = rnd_.uniform(10, 500)
            out.append({"name": f"S{i:03d}", "industry": inds[i % len(inds)], "sector": "x", "close": c,
                        "SMA20": c * rnd_.uniform(0.9, 1.1), "SMA50": c * rnd_.uniform(0.88, 1.12),
                        "SMA200": c * rnd_.uniform(0.8, 1.2), "EMA20": c * rnd_.uniform(0.9, 1.1),
                        "EMA50": c * rnd_.uniform(0.88, 1.12), "price_52_week_high": c * rnd_.uniform(1.0, 1.8),
                        "price_52_week_low": c * rnd_.uniform(0.5, 1.0), "Perf.3M": rnd_.uniform(-40, 60),
                        "Perf.6M": rnd_.uniform(-50, 90), "change": rnd_.gauss(0.2, 2.5)})
        return out

    def tv_sp500(self):
        return {f"S{i:03d}" for i in range(0, 900, 2)}

    def ssga_holdings(self, etf):
        if etf in ("XLRE", "XTL"):
            raise RuntimeError("mock: SSGA offline")
        r = random.Random(etf)
        return sorted(r.sample([f"S{i:03d}" for i in range(900)], 40))

    def daily_long(self, sym):
        return [{"date": b["date"], "c": b["c"]} for b in self.daily(sym)]

    def previous_data(self):
        return None


# ---------------------------------------------------------------- math helpers
def pct(a: float, b: float) -> float | None:
    if a is None or b in (None, 0):
        return None
    return (a / b - 1.0) * 100.0


def rnd(x, n=4):
    if x is None or (isinstance(x, float) and (math.isnan(x) or math.isinf(x))):
        return None
    return round(x, n)


def ddmm(iso: str) -> str:
    return f"{iso[8:10]}/{iso[5:7]}"


def rotation_label(rs_d, rs_w, rs_m) -> str:
    if None in (rs_d, rs_w, rs_m):
        return "N/A"
    if rs_w > 0 and rs_m > 0:
        return "Leading mạnh" if rs_d > 0 else "Leading bền / nghỉ"
    if rs_w > 0 and rs_m <= 0:
        return "Improving ngắn hạn" if rs_d > 0 else "Trung tính"
    if rs_d > 0:  # rs_w <= 0
        return "Hồi kỹ thuật"
    return "Weakening" if rs_m > 0 else "Lagging"


def strength_from_rank(rank: int, n: int) -> int:
    if n <= 1:
        return 3
    p = (rank - 1) / (n - 1)
    return max(1, min(5, 6 - math.ceil(p * 5 - 1e-9)))


# ---------------------------------------------------------------- core metrics
def align(etf: list[dict], spy: list[dict]):
    m = {b["date"]: b for b in etf}
    rows = [(s, m[s["date"]]) for s in spy if s["date"] in m]
    return [r[1] for r in rows], [r[0] for r in rows]


def compute_etf(entry: dict, bars: list[dict], spy: list[dict], flows: dict | None,
                earnings: dict, bybit_etf: set, bybit_stock: dict) -> dict:
    e, s = align(bars, spy)
    n = len(e)
    if n < 45:
        raise RuntimeError(f"{entry['ticker']}: only {n} aligned sessions")
    ec = [b["adj"] for b in e]
    sc = [b["adj"] for b in s]

    def perf(arr, k, i=None):
        i = len(arr) - 1 if i is None else i
        return pct(arr[i], arr[i - k]) if i - k >= 0 else None

    out = {"ticker": entry["ticker"], "name": entry["name"], "group": entry.get("group"),
           "stocks": " · ".join(entry["stocks"]) if entry["stocks"] else "N/A",
           "price": rnd(e[-1]["c"], 4)}
    for key, k in (("D", 1), ("3D", 3), ("W", 5), ("M", 21)):
        pe, ps = perf(ec, k), perf(sc, k)
        out["perf" + key] = rnd(pe)
        out["rs" + key] = rnd(pe - ps) if pe is not None and ps is not None else None

    last15 = list(range(n - 15, n))
    base = ec[last15[0]]
    out["perf15"] = [rnd(pct(ec[i], base)) for i in last15]
    out["dates15"] = [ddmm(e[i]["date"]) for i in last15]

    last10 = list(range(n - 10, n))
    out["dates10"] = [ddmm(e[i]["date"]) for i in last10]
    out["rs10"] = [rnd(perf(ec, 10, i) - perf(sc, 10, i)) for i in last10]

    rvol10, ad10 = [], []
    for i in last10:
        prev = [b["v"] for b in e[max(0, i - 20):i] if b["v"]]
        avg = sum(prev) / len(prev) if prev else 0
        rv = e[i]["v"] / avg if avg else None
        rvol10.append(rnd(rv))
        h, l, c = e[i]["h"], e[i]["l"], e[i]["c"]
        clv = ((c - l) - (h - c)) / (h - l) if h > l else 0.0
        ad10.append(rnd(clv * min(rv, 3.0)) if rv is not None else None)
    out["rvol10"], out["adProxy10"] = rvol10, ad10
    out["rvol"] = rvol10[-1]
    valid_ad = [x for x in ad10 if x is not None]
    out["adProxy10Total"] = rnd(sum(valid_ad)) if valid_ad else None
    out["adProxy3"] = rnd(sum(x for x in ad10[-3:] if x is not None)) if valid_ad else None

    r = out["rs10"]
    out["rsTrend"] = "up" if r[-1] is not None and r[-4] is not None and r[-1] >= r[-4] else "down"

    sd, sw, sm = out["rsD"], out["rsW"], out["rsM"]
    out["score"] = rnd(0.15 * sd + 0.35 * sw + 0.50 * sm) if None not in (sd, sw, sm) else None
    out["rotation"] = rotation_label(sd, sw, sm)

    # ETF net flow
    out.update(flow_block(flows))

    confirmed = (sw is not None and sw > 0 and out.get("etfFlowTotal10") is not None
                 and out["etfFlowTotal10"] > 0)
    out["catalystConfirmed"] = bool(confirmed)
    out["catalyst"] = ("RS + net flow xác nhận: " if confirmed else "Theo dõi: ") + entry["theme"]

    tv = entry.get("earnings")
    ed = earnings.get(tv) if tv else None
    if not ed and entry.get("earningsFallback"):
        if entry["earningsFallback"] >= datetime.now(NY).date().isoformat():
            ed = entry["earningsFallback"]
    out["earningsTicker"] = tv.split(":")[1] if tv else None
    out["earningsDate"] = ed
    out["earningsRaw"] = tv

    out["bybitEtfPerp"] = f"{entry['ticker']}USDT.P" if entry["ticker"] in bybit_etf else None
    out["bybitStockPerps"] = [
        {"ticker": t, "symbol": bybit_stock[t] + ".P"} for t in entry["stocks"] if t in bybit_stock
    ]
    out["_daily"] = e  # internal; removed before writing
    return out


def flow_block(flows: dict | None) -> dict:
    if flows is None:
        return {"etfFlowCoverage": "unavailable", "etfFlow10": [], "etfFlowDates10": [],
                "etfFlowTotal10": None, "etfFlow3": None, "etfFlowAsOf": None}
    daily = [x for x in (flows.get("daily") or []) if isinstance(x.get("flow"), (int, float)) and x.get("d")]
    daily.sort(key=lambda x: x["d"])
    fresh = daily and daily[-1]["d"] >= (datetime.now(NY).date() - timedelta(days=12)).isoformat()
    if fresh:
        last = daily[-10:]
        vals = [x["flow"] for x in last]
        return {"etfFlowCoverage": "daily", "etfFlow10": [round(v) for v in vals],
                "etfFlowDates10": [x["d"] for x in last], "etfFlowTotal10": round(sum(vals)),
                "etfFlow3": round(sum(vals[-3:])), "etfFlowAsOf": last[-1]["d"]}
    monthly = [x for x in (flows.get("monthly") or []) if isinstance(x.get("flow"), (int, float))]
    monthly.sort(key=lambda x: x.get("m", ""))
    if monthly:
        m = monthly[-1]
        return {"etfFlowCoverage": "monthly", "etfFlow10": [], "etfFlowDates10": [],
                "etfFlowTotal10": None, "etfFlow3": None, "etfFlowAsOf": m.get("m"),
                "etfFlowMonthly": round(m["flow"])}
    return {"etfFlowCoverage": "unavailable", "etfFlow10": [], "etfFlowDates10": [],
            "etfFlowTotal10": None, "etfFlow3": None, "etfFlowAsOf": None}


def rank_group(items: list[dict]) -> None:
    ok = [x for x in items if x.get("score") is not None]
    ok.sort(key=lambda x: x["score"], reverse=True)
    for i, x in enumerate(ok, 1):
        x["rank"] = i
        x["strength"] = strength_from_rank(i, len(ok))
    for x in items:
        x.setdefault("rank", None)
        x.setdefault("strength", None)


def rotation_pick(perfs: dict[str, float]) -> dict | None:
    vals = {k: v for k, v in perfs.items() if v is not None}
    if len(vals) < 2:
        return None
    frm = min(vals, key=vals.get)
    to = max(vals, key=vals.get)
    spread = vals[to] - vals[frm]
    return {"from": frm, "fromPerf": rnd(vals[frm]), "to": to, "toPerf": rnd(vals[to]),
            "spread": rnd(spread),
            "confirmed": vals[frm] <= ROT_FROM_MAX and vals[to] >= ROT_TO_MIN and spread >= ROT_SPREAD_MIN}


def daily_rotations(items: list[dict], sessions: int = 10) -> list[dict]:
    by_t = {x["ticker"]: {b["date"]: b["adj"] for b in x["_daily"]} for x in items}
    dates = sorted(set.intersection(*(set(v) for v in by_t.values())))
    out = []
    for i in range(len(dates) - 1, max(0, len(dates) - 1 - sessions), -1):
        d, p = dates[i], dates[i - 1]
        perfs = {t: pct(v[d], v[p]) for t, v in by_t.items()}
        r = rotation_pick(perfs)
        if r:
            r["date"] = d
            out.append(r)
    return out



# ---------------------------------------------------------------- sector leader map
def yahoo_sym(t: str) -> str:
    return t.replace(".", "-")


def stock_metrics(bars: list[dict], spy: list[dict]) -> dict | None:
    raw = [b["adj"] for b in bars if b.get("adj")]
    m12 = rnd(pct(raw[-1], raw[0])) if len(raw) >= 240 else None          # ≈ 12-month return (1y range)
    above200 = (raw[-1] > sum(raw[-200:]) / 200) if len(raw) >= 200 else None
    e, s = align(bars, spy)
    if len(e) < 25:
        return None
    ec, sc = [b["adj"] for b in e], [b["adj"] for b in s]
    out = {}
    for key, k in (("D", 1), ("W", 5), ("M", 21)):
        pe, ps = pct(ec[-1], ec[-1 - k]), pct(sc[-1], sc[-1 - k])
        out["perf" + key] = rnd(pe)
        out["rs" + key] = rnd(pe - ps) if pe is not None and ps is not None else None
    sd, sw, sm = out["rsD"], out["rsW"], out["rsM"]
    out["score"] = rnd(0.15 * sd + 0.35 * sw + 0.50 * sm) if None not in (sd, sw, sm) else None
    out["m12"], out["above200"] = m12, above200
    out["_close"] = e[-1]["c"]
    return out


def set_rating(rows: list[dict], key: str, out: str) -> None:
    ok = sorted([r for r in rows if r.get(key) is not None], key=lambda r: r[key])
    n = len(ok)
    for i, r in enumerate(ok):
        r[out] = int(round(1 + 98 * i / (n - 1))) if n > 1 else 50


def attach_leaders(items: list[dict], cfg_main: list[dict], stock_daily: dict, spy: list[dict],
                   bybit_stock: dict) -> None:
    """RS Rating 1-99 = percentile of the fast 1-day RS vs SPY across all leader stocks."""
    metrics = {}
    for t, bars in stock_daily.items():
        if bars:
            m = stock_metrics(bars, spy)
            if m and m["rsD"] is not None:
                metrics[t] = m
    set_rating(list(metrics.values()), "rsD", "rating")
    by_t = {e["ticker"]: e for e in cfg_main}
    for x in items:
        lst = [dict(t=t, **{k: v for k, v in metrics[t].items() if not k.startswith("_")})
               for t in by_t.get(x["ticker"], {}).get("leaders", []) if t in metrics]
        for r in lst:
            r["bybit"] = bybit_stock[r["t"]] + ".P" if r["t"] in bybit_stock else None
        lst.sort(key=lambda r: r["rating"], reverse=True)
        x["leaders"] = lst
        # Leader = strongest 12-month return among stocks above their SMA200 (the pick that held up in
        # the SPY-pullback backtest); if none qualifies, the best multi-timeframe RS score.
        trend = [r for r in lst if r.get("above200") and r.get("m12") is not None]
        if trend:
            b = max(trend, key=lambda r: r["m12"]); x["leader"] = dict(t=b["t"], basis="12m", m12=b["m12"], score=b.get("score"))
        else:
            sc = [r for r in lst if r.get("score") is not None]
            b = max(sc, key=lambda r: r["score"]) if sc else None
            x["leader"] = dict(t=b["t"], basis="score", m12=b.get("m12"), score=b["score"]) if b else None
        x["_leaderClose"] = {t: metrics[t]["_close"] for t in by_t.get(x["ticker"], {}).get("leaders", []) if t in metrics}


# ---------------------------------------------------------------- sector breadth
# % of an ETF's member stocks closing above MA20 / MA50 / MA200 (TradingView scanner, live).
# Members: the fund's own daily holdings file for State Street SPDR ETFs; for other ETFs a proxy
# = US stocks (market cap >= $300M) whose TradingView industry matches the keywords below.
SSGA_HOLDINGS = ("https://www.ssga.com/us/en/intermediary/library-content/products/fund-data/"
                 "etfs/us/holdings-daily-us-en-{t}.xlsx")
SSGA_ETFS = {"XLK", "XLF", "XLV", "XLY", "XLC", "XLI", "XLE", "XLP", "XLU", "XLRE", "XLB",
             "KRE", "XBI", "XAR", "XOP", "XME", "XTL", "XTN", "XRT", "XHB", "KBE", "KIE"}
# Fallback for the 11 SPDR sectors (S&P 500 members only), first match wins, in this order.
MAIN_KEYS = [
    ("XLRE", ["real estate"]),
    ("XLU", ["electric utilities", "gas distributors", "water utilities", "alternative power"]),
    ("XLE", ["oil", "contract drilling", "coal"]),
    ("XLV", ["pharmaceutical", "biotechnology", "medical", "managed health", "hospital",
             "services to the health"]),
    ("XLF", ["bank", "investment manager", "insurance", "finance/rental", "financial conglomerate",
             "data processing", "investment trusts/mutual"]),
    ("XLC", ["internet software", "telecommunications", "cable/satellite", "movies", "advertising",
             "publishing", "broadcasting"]),
    ("XLP", ["food", "beverages", "household/personal", "tobacco", "discount stores", "drugstore"]),
    ("XLK", ["semiconductor", "packaged software", "information technology services", "computer",
             "electronic components", "electronic equipment", "electronic production",
             "telecommunications equipment"]),
    ("XLY", ["retail", "specialty stores", "department stores", "restaurants", "hotels", "casinos",
             "motor vehicles", "automotive", "homebuilding", "recreational", "apparel",
             "home improvement", "electronics/appliance", "consumer services", "home furnishings"]),
    ("XLB", ["chemicals", "steel", "aluminum", "precious metals", "other metals", "containers",
             "construction materials", "forest products", "pulp", "industrial specialties"]),
    ("XLI", ["aerospace", "airlines", "air freight", "railroads", "trucking", "machinery",
             "electrical products", "building products", "engineering", "industrial conglomerates",
             "environmental services", "commercial services", "personnel services", "marine shipping",
             "office equipment", "other transportation", "metal fabrication"]),
]
SUB_KEYS = {
    "SMH": ["semiconductor"], "SOXX": ["semiconductor"],
    "DRAM": ["semiconductor", "computer peripherals"],
    "VGT": ["semiconductor", "packaged software", "information technology services", "computer",
            "electronic components", "electronic equipment", "telecommunications equipment"],
    "IGV": ["packaged software"],
    "SKYY": ["packaged software", "internet software", "data processing", "information technology services"],
    "CLOU": ["packaged software", "internet software", "data processing"],
    "PNQI": ["internet software", "internet retail"],
    "CIBR": ["packaged software"], "HACK": ["packaged software"], "BUG": ["packaged software"],
    "IYZ": ["telecommunications", "cable/satellite"],
    "IAT": ["regional bank"],
    "IYG": ["bank", "investment manager", "finance/rental", "financial conglomerate"],
    "IAI": ["investment bank", "investment manager"],
    "IPAY": ["data processing", "finance/rental"],
    "IBB": ["biotechnology"], "PJP": ["pharmaceutical"],
    "IHI": ["medical specialties"], "MDEV": ["medical specialties"],
    "IHF": ["managed health", "hospital", "medical/nursing", "services to the health", "medical distributors"],
    "IYC": ["retail", "specialty stores", "department stores", "restaurants", "hotels", "casinos",
            "apparel", "home improvement", "consumer services", "movies"],
    "ONLN": ["internet retail"],
    "PEJ": ["hotels", "restaurants", "casinos", "movies", "consumer services"],
    "KXI": ["food", "beverages", "household/personal", "tobacco"],
    "PBJ": ["food", "beverages"],
    "SHLD": ["aerospace"],
    "VIS": ["aerospace", "airlines", "air freight", "railroads", "trucking", "machinery",
            "electrical products", "building products", "engineering", "industrial conglomerates",
            "environmental services", "commercial services"],
    "IYT": ["airlines", "air freight", "railroads", "trucking", "marine shipping", "other transportation"],
    "JETS": ["airlines"],
    "OIH": ["contract drilling", "oilfield services"],
    "ICLN": ["alternative power"], "TAN": ["alternative power"],
    "IDU": ["electric utilities", "gas distributors", "water utilities"],
    "IYR": ["real estate investment trusts"], "VNQ": ["real estate investment trusts"],
    "SLX": ["steel"], "GDX": ["precious metals"], "GDXJ": ["precious metals"],
    "IAK": ["insurance"], "IHE": ["pharmaceutical"], "IEO": ["oil & gas production"],
    "IFRA": ["engineering", "electric utilities", "construction materials", "railroads", "gas distributors"],
    "PICK": ["steel", "aluminum", "other metals"],
    "COPX": ["other metals"], "ITB": ["homebuilding"], "ITA": ["aerospace"], "ARKG": ["biotechnology"],
    "PAVE": ["engineering", "building products", "construction materials", "trucks/construction", "electrical products"],
}
BREADTH_MIN_MEMBERS = 5
BREADTH_KEEP_DAYS = 30
SEED_SESSIONS = 25
SEED_BUDGET_S = 240


def read_xlsx_rows(blob: bytes) -> list[list[str]]:
    """Minimal .xlsx reader (first sheet, cell text only) using the standard library."""
    import io
    import re
    import zipfile
    import xml.etree.ElementTree as ET
    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    z = zipfile.ZipFile(io.BytesIO(blob))
    shared = []
    if "xl/sharedStrings.xml" in z.namelist():
        for si in ET.fromstring(z.read("xl/sharedStrings.xml")).findall("m:si", ns):
            shared.append("".join(t.text or "" for t in si.iter(f"{{{ns['m']}}}t")))
    sheet = sorted(n for n in z.namelist() if n.startswith("xl/worksheets/sheet"))[0]
    rows = []
    for r in ET.fromstring(z.read(sheet)).iter(f"{{{ns['m']}}}row"):
        vals = {}
        for c in r.findall("m:c", ns):
            col = re.match(r"[A-Z]+", c.get("r", "A")).group(0)
            idx = 0
            for ch in col:
                idx = idx * 26 + ord(ch) - 64
            v = c.find("m:v", ns)
            if c.get("t") == "inlineStr":
                txt = "".join(t.text or "" for t in c.iter(f"{{{ns['m']}}}t"))
            elif v is None:
                txt = ""
            elif c.get("t") == "s":
                txt = shared[int(v.text)]
            else:
                txt = v.text or ""
            vals[idx - 1] = txt
        if vals:
            rows.append([vals.get(i, "") for i in range(max(vals) + 1)])
    return rows


def holdings_from_rows(rows: list[list[str]]) -> list[str]:
    import re
    head = next((i for i, r in enumerate(rows) if any(str(c).strip().lower() == "ticker" for c in r)), None)
    if head is None:
        return []
    col = [str(c).strip().lower() for c in rows[head]].index("ticker")
    out = []
    for r in rows[head + 1:]:
        t = str(r[col]).strip().upper() if col < len(r) else ""
        if not t and out:
            break
        t = t.replace(" ", ".").replace("/", ".")
        if re.fullmatch(r"[A-Z]{1,5}(\.[A-Z])?", t):
            out.append(t)
    return out


def above(close, ma) -> bool | None:
    if not isinstance(close, (int, float)) or not isinstance(ma, (int, float)) or ma <= 0:
        return None
    return close > ma


def breadth_of(members: list[dict]) -> dict | None:
    if len(members) < BREADTH_MIN_MEMBERS:
        return None
    out = {"n": len(members)}
    for k in ("ma20", "ma50", "ma200"):
        flags = [m[k] for m in members if m[k] is not None]
        out[k] = rnd(100.0 * sum(flags) / len(flags), 1) if len(flags) >= BREADTH_MIN_MEMBERS else None
    return out


def resolve_members(groups: dict, universe: dict, sp500: set, holdings: dict) -> dict:
    """ETF ticker -> (list of member names, source)."""
    out = {}
    main_fb = {t: [] for t, _ in MAIN_KEYS}
    for name in sp500:
        ind = (universe.get(name) or {}).get("industry", "").lower()
        for t, keys in MAIN_KEYS:
            if any(k in ind for k in keys):
                main_fb[t].append(name)
                break
    for gname, entries in groups.items():
        for e in entries:
            t = e["ticker"]
            h = [s for s in holdings.get(t) or [] if s in universe]
            if len(h) >= BREADTH_MIN_MEMBERS:
                out[t] = (h, "holdings")
            elif t in main_fb and main_fb[t]:
                out[t] = (main_fb[t], "industry")
            elif SUB_KEYS.get(t):
                keys = SUB_KEYS[t]
                out[t] = ([s for s, u in universe.items() if any(k in u["industry"].lower() for k in keys)],
                          "industry")
    return out


MARKET_KEEP_DAYS = 160


def market_seed() -> dict:
    """config/market_breadth_seed.json (written by the backfill workflow): fresh copy from main if possible."""
    import os
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if "/" in repo:
        try:
            return http_json(f"https://raw.githubusercontent.com/{repo}/main/config/market_breadth_seed.json?t={int(time.time())}", retries=1)
        except Exception:  # noqa: BLE001
            pass
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config", "market_breadth_seed.json")) as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return {}


def market_breadth(rows: list[dict], sp500: set, out: dict) -> None:
    """Market-wide breadth from the TradingView universe (US stocks > $300M), stored in out['market'].

    leaders  = RS top 20% (0.4·Perf 3M + 0.6·Perf 6M, percentile in the universe), close > EMA20 > EMA50,
               within 25% of the 52-week high  (a "leader scan")
    laggards = RS bottom 20%, close < EMA20 < EMA50, within 25% of the 52-week low (mirror image)
    up4/down4 = stocks up / down at least 4% today (momentum breadth)
    """
    num = lambda v: isinstance(v, (int, float))  # noqa: E731
    pool = [r for r in rows if num(r.get("close")) and num(r.get("Perf.3M")) and num(r.get("Perf.6M"))]
    if len(pool) < 200:
        return
    score = sorted((0.4 * r["Perf.3M"] + 0.6 * r["Perf.6M"], i) for i, r in enumerate(pool))
    pct = {i: k / (len(score) - 1) for k, (_, i) in enumerate(score)}
    lead = lag = 0
    lead_names = []
    for i, r in enumerate(pool):
        c, e20, e50, hi, lo = r["close"], r.get("EMA20"), r.get("EMA50"), r.get("price_52_week_high"), r.get("price_52_week_low")
        if not (num(e20) and num(e50)):
            continue
        if pct[i] >= 0.8 and c > e20 > e50 and num(hi) and hi > 0 and c >= 0.75 * hi:
            lead += 1
            lead_names.append((pct[i], r["name"], r.get("sector") or ""))
        elif pct[i] <= 0.2 and c < e20 < e50 and num(lo) and lo > 0 and c <= 1.25 * lo:
            lag += 1
    chg = [r["change"] for r in rows if num(r.get("change"))]

    def share(sel):
        o = {"n": len(sel)}
        for k, ma in (("ma20", "SMA20"), ("ma50", "SMA50"), ("ma200", "SMA200")):
            f = [above(r.get("close"), r.get(ma)) for r in sel]
            f = [x for x in f if x is not None]
            o[k] = rnd(100.0 * sum(f) / len(f), 1) if f else None
        return o
    sectors = {}
    for _, n, sec in lead_names:
        sectors[sec] = sectors.get(sec, 0) + 1
    out["market"] = {
        "universe": len(pool), "leaders": lead, "laggards": lag,
        "up4": sum(1 for x in chg if x >= 4), "down4": sum(1 for x in chg if x <= -4),
        "adv": sum(1 for x in chg if x > 0), "dec": sum(1 for x in chg if x < 0),
        "sp500": share([r for r in rows if r.get("name") in sp500]), "all": share(rows),
        "leaderSectors": dict(sorted(sectors.items(), key=lambda kv: -kv[1])),
        "topLeaders": [n for _, n, _ in sorted(lead_names, reverse=True)[:40]],
    }
    log(f"market breadth: {out['market']['leaders']} leaders / {out['market']['laggards']} laggards of {len(pool)}")


def compute_breadth(fetcher, groups: dict, result: dict, today: str, now: datetime, safe) -> dict:
    """Attach x['breadth'] to every ETF row; return the updated breadth history."""
    t0 = time.time()
    meta = {"source": "TradingView scanner (MA20/50/200) · holdings SPDR (SSGA) · proxy theo ngành",
            "holdings": 0, "industry": 0, "none": 0}
    result_meta = {}
    try:
        uni_rows = fetcher.tv_universe()
        sp500 = fetcher.tv_sp500()
    except Exception as ex:  # noqa: BLE001
        ERRORS.append(f"breadth universe: {ex}")
        return {"meta": meta, "history": {}}
    try:
        market_breadth(uni_rows, sp500, result_meta)
    except Exception as ex:  # noqa: BLE001  market gauge is optional
        ERRORS.append(f"market breadth: {ex}")
    universe = {}
    for r in uni_rows:
        universe[r["name"]] = {"industry": r.get("industry") or "", "sector": r.get("sector") or "",
                               "ma20": above(r.get("close"), r.get("SMA20")),
                               "ma50": above(r.get("close"), r.get("SMA50")),
                               "ma200": above(r.get("close"), r.get("SMA200"))}
    inds = {}
    for u in universe.values():
        inds[u["industry"]] = inds.get(u["industry"], 0) + 1
    log(f"breadth: universe={len(universe)} sp500={len(sp500)} industries={len(inds)}")
    log("breadth industries: " + " | ".join(f"{k}:{v}" for k, v in sorted(inds.items())))

    all_t = [e["ticker"] for g in groups.values() for e in g if e["ticker"] in SSGA_ETFS]
    with ThreadPoolExecutor(6) as pool:
        holdings = dict(zip(all_t, pool.map(lambda t: safe(fetcher.ssga_holdings, t), all_t)))
    members = resolve_members(groups, universe, sp500, holdings)

    prev = fetcher.previous_data() or {}
    hist = {d: dict(v) for d, v in (prev.get("breadthHistory") or {}).items()}
    hist[today] = {}
    for items in result.values():
        for x in items:
            names, src = members.get(x["ticker"], ([], None))
            b = breadth_of([universe[n] for n in names if n in universe])
            if b:
                b["src"] = src
                meta[src] += 1
                if b["ma50"] is not None:
                    hist[today][x["ticker"]] = b["ma50"]
            else:
                meta["none"] += 1
            x["breadth"] = b

    # one-time seed of past sessions (MA50 only) so Δ5 / Δ20 work from day one
    past = sorted(d for d in hist if d < today)
    if len(past) < 21:
        try:
            seed = seed_breadth(fetcher, members, today, t0, safe)
            for d, row in seed.items():
                hist.setdefault(d, {})
                for k, v in row.items():
                    hist[d].setdefault(k, v)
            log(f"breadth seed: {len(seed)} sessions")
        except Exception as ex:  # noqa: BLE001
            ERRORS.append(f"breadth seed: {ex}")

    dates = sorted(hist)[-BREADTH_KEEP_DAYS:]
    hist = {d: hist[d] for d in dates}
    for items in result.values():
        for x in items:
            b = x.get("breadth")
            if not b or b["ma50"] is None:
                continue
            seq = [hist[d].get(x["ticker"]) for d in dates]
            for k, lag in (("ma50chg5", 5), ("ma50chg20", 20)):
                ago = seq[-1 - lag] if len(seq) > lag else None
                b[k] = rnd(b["ma50"] - ago, 1) if isinstance(ago, (int, float)) else None
    meta["sessions"] = len(dates)
    log(f"breadth done in {time.time() - t0:.1f}s {meta}")
    mkt = result_meta.get("market")
    mhist = {d: dict(v) for d, v in (prev.get("marketBreadthHistory") or {}).items()}
    for d, v in (market_seed().get("history") or {}).items():   # Yahoo backfill; live values win
        if d < today and d not in mhist:
            mhist[d] = v
    if mkt:
        mhist[today] = {k: mkt[k] for k in ("leaders", "laggards", "up4", "down4")} | {
            "ma20": mkt["sp500"]["ma20"], "ma50": mkt["sp500"]["ma50"], "ma200": mkt["sp500"]["ma200"]}
    mdates = sorted(mhist)[-MARKET_KEEP_DAYS:]
    return {"meta": meta, "history": hist, "market": mkt, "marketHistory": {d: mhist[d] for d in mdates}}


def seed_breadth(fetcher, members: dict, today: str, t0: float, safe) -> dict:
    names = sorted({n for ns, _ in members.values() for n in ns})
    deadline = t0 + SEED_BUDGET_S
    closes = {}

    def get(n):
        if time.time() > deadline:
            return None
        return safe(fetcher.daily_long, yahoo_sym(n))

    with ThreadPoolExecutor(16) as pool:
        for n, bars in zip(names, pool.map(get, names)):
            if bars:
                closes[n] = {b["date"]: b["c"] for b in bars}
    if len(closes) < 0.8 * len(names):
        raise RuntimeError(f"only {len(closes)}/{len(names)} stocks fetched in time")
    all_dates = sorted({d for c in closes.values() for d in c if d < today})[-SEED_SESSIONS:]
    flags = {}  # stock -> {date: above MA50}
    for n, c in closes.items():
        ds = sorted(c)
        vals = [c[d] for d in ds]
        idx = {d: i for i, d in enumerate(ds)}
        f = {}
        for d in all_dates:
            i = idx.get(d)
            if i is not None and i >= 49:
                f[d] = vals[i] > sum(vals[i - 49:i + 1]) / 50
        flags[n] = f
    out = {}
    for d in all_dates:
        row = {}
        for t, (ns, _) in members.items():
            fl = [flags[n][d] for n in ns if n in flags and d in flags[n]]
            if len(fl) >= BREADTH_MIN_MEMBERS:
                row[t] = rnd(100.0 * sum(fl) / len(fl), 1)
        out[d] = row
    return out

# ---------------------------------------------------------------- pre-market
def session_state(now: datetime, spy_last_date: str) -> str:
    if now.weekday() >= 5:
        return "completed"
    t = now.hour * 60 + now.minute
    if 4 * 60 <= t < 9 * 60 + 30:
        return "premarket"
    if 9 * 60 + 30 <= t < 16 * 60 and spy_last_date == now.date().isoformat():
        return "regular"
    return "completed"


def pre_quote(bars: list[dict], prev_close: float, now: datetime, spy_bars: list[dict] | None,
              spy_prev: float | None) -> dict:
    today = now.date()
    pre = [b for b in bars
           if datetime.fromtimestamp(b["ts"], NY).date() == today
           and datetime.fromtimestamp(b["ts"], NY).hour * 60 + datetime.fromtimestamp(b["ts"], NY).minute < 570]
    if not pre:
        return {"price": None, "perf": None, "rs": None, "volume": None, "asOf": None,
                "ageMinutes": None, "status": "none"}
    last = pre[-1]
    vol = sum(b["v"] or 0 for b in pre)
    age = (now.timestamp() - last["ts"]) / 60.0
    perf = pct(last["c"], prev_close)
    q = {"price": rnd(last["c"]), "perf": rnd(perf), "rs": None, "volume": vol or None,
         "asOf": datetime.fromtimestamp(last["ts"], timezone.utc).isoformat().replace("+00:00", "Z"),
         "ageMinutes": rnd(age, 1),
         "status": "live" if age <= PRE_FRESH_MIN else ("delayed" if age <= PRE_STALE_MIN else "stale")}
    if spy_bars is not None and spy_prev and q["status"] != "stale":
        same = [b for b in spy_bars if b["ts"] == last["ts"]]
        if not same:
            earlier = [b for b in spy_bars if 0 <= last["ts"] - b["ts"] <= 600]
            same = earlier[-1:] if earlier else []
        if same:
            q["rs"] = rnd(perf - pct(same[0]["c"], spy_prev))
            q["benchmarkAsOf"] = datetime.fromtimestamp(same[0]["ts"], timezone.utc).isoformat().replace("+00:00", "Z")
    return q


# Index lines drawn on the performance chart (toggle "SPY + NQ"); NQ is tracked with QQQ, the cash
# Nasdaq-100 ETF, so its sessions and pre-market quotes line up with the sector ETFs.
INDEX_LINES = [("SPY", "SPY"), ("QQQ", "NQ")]
LONG_N = 100  # sessions kept for the chart's long window (Yahoo daily range 6mo ≈ 125 sessions)


# ---------------------------------------------------------------- main build
def build(fetcher: LiveFetcher, now: datetime) -> dict:
    cfg = json.loads((ROOT / "config" / "universe.json").read_text("utf-8"))
    bench = cfg["benchmark"]
    groups = {"main": cfg["main"], "sub": cfg["sub"]}
    tickers = [bench] + [e["ticker"] for g in groups.values() for e in g]

    def safe(fn, sym):
        try:
            return fn(sym)
        except Exception as ex:  # noqa: BLE001
            ERRORS.append(f"{fn.__name__} {sym}: {ex}")
            return None

    idx_t = [t for t, _ in INDEX_LINES if t != bench]
    with ThreadPoolExecutor(8) as pool:
        daily = dict(zip(tickers + idx_t, pool.map(lambda t: safe(fetcher.daily, t), tickers + idx_t)))
    if now.hour * 60 + now.minute < 570:  # before the 09:30 open: today's daily bar is not a session yet
        today = now.date().isoformat()
        daily = {k: ([b for b in v if b["date"] < today] if v else v) for k, v in daily.items()}
    spy = daily.get(bench)
    if not spy or len(spy) < 45:
        raise SystemExit("SPY daily data unavailable — aborting so the previous data stays online.")

    session = session_state(now, spy[-1]["date"])
    log(f"session={session} spyLast={spy[-1]['date']} errors={len(ERRORS)}")

    with ThreadPoolExecutor(8) as pool:
        flows = dict(zip(tickers[1:], pool.map(lambda t: safe(fetcher.etfiq, t), tickers[1:])))

    tv_syms = sorted({e["earnings"] for g in groups.values() for e in g if e.get("earnings")})
    try:
        earnings = fetcher.earnings(tv_syms)
    except Exception as ex:  # noqa: BLE001
        ERRORS.append(f"TradingView earnings: {ex}")
        earnings = {}

    snap = cfg["bybitSnapshot"]
    bybit_src = "Bybit v5 instruments-info"
    try:
        live = fetcher.bybit()
        bybit_etf = {t for t in snap["etf"] if f"{t}USDT" in live}
        bybit_stock = {t: s for t, s in snap["stock"].items() if s in live}
        bybit_ok = True
    except Exception as ex:  # noqa: BLE001
        log(f"Bybit fallback to snapshot: {ex}")
        bybit_etf, bybit_stock = set(snap["etf"]), dict(snap["stock"])
        bybit_src = f"Bybit snapshot {snap['asOf']}"
        bybit_ok = False

    result = {}
    for gname, entries in groups.items():
        items = []
        for entry in entries:
            bars = daily.get(entry["ticker"])
            if not bars:
                continue
            try:
                items.append(compute_etf(entry, bars, spy, flows.get(entry["ticker"]),
                                         earnings, bybit_etf, bybit_stock))
            except Exception as ex:  # noqa: BLE001
                ERRORS.append(f"compute {entry['ticker']}: {ex}")
        rank_group(items)
        result[gname] = items

    # ---- leader map (main sectors: top holdings; sub-sectors: their representative stocks)
    main_lt = {t for e in groups["main"] for t in e.get("leaders", [])}
    sub_cfg = [dict(e, leaders=e.get("stocks") or []) for e in groups["sub"]]
    sub_lt = {t for e in sub_cfg for t in e["leaders"]}
    leader_t = sorted(main_lt | sub_lt)
    with ThreadPoolExecutor(8) as pool:
        # 1y of daily bars so each stock also gets a 12-month return and its SMA200 (leader pick)
        stock_daily = dict(zip(leader_t, pool.map(lambda t: safe(lambda sym: fetcher.daily(sym, "1y"), yahoo_sym(t)), leader_t)))
    if now.hour * 60 + now.minute < 570:
        today = now.date().isoformat()
        stock_daily = {k: ([b for b in v if b["date"] < today] if v else v) for k, v in stock_daily.items()}
    # RS Rating is a percentile within each group's own stock pool (main ≈110 leaders, sub ≈130 stocks)
    attach_leaders(result["main"], groups["main"], {t: v for t, v in stock_daily.items() if t in main_lt}, spy, bybit_stock)
    attach_leaders(result["sub"], sub_cfg, {t: v for t, v in stock_daily.items() if t in sub_lt}, spy, bybit_stock)

    breadth = compute_breadth(fetcher, groups, result, spy[-1]["date"], now, safe)

    spy_c = [b["adj"] for b in spy]
    benchmark = {"ticker": bench, "price": rnd(spy[-1]["c"]),
                 "perfD": rnd(pct(spy_c[-1], spy_c[-2])), "perf3D": rnd(pct(spy_c[-1], spy_c[-4])),
                 "perfW": rnd(pct(spy_c[-1], spy_c[-6])), "perfM": rnd(pct(spy_c[-1], spy_c[-22])),
                 "perf15": [rnd(pct(c, spy_c[-15])) for c in spy_c[-15:]]}

    # ---- index lines for the performance chart (SPY + NQ via QQQ), aligned to SPY's 15 sessions
    idx_pre = {}
    def index_line(t, label):
        bars = daily.get(t) or []
        by = {b["date"]: b["adj"] for b in bars}
        dates = [b["date"] for b in spy[-15:]]
        cl = [by.get(d2) for d2 in dates]
        if not bars or cl[0] is None or any(c is None for c in cl):
            ERRORS.append(f"index line {t}: missing daily bars")
            return None
        return {"ticker": t, "label": label, "perfD": rnd(pct(cl[-1], cl[-2])), "perf15": [rnd(pct(c, cl[0])) for c in cl]}

    # ---- pre-market
    pre_block = {"date": now.date().isoformat(), "active": False, "benchmark": None,
                 "coverage": {"main": 0, "sub": 0}, "rotations": {"main": None, "sub": None},
                 "fresh": {"main": 0, "sub": 0}}
    if session == "premarket":
        all_t = [bench] + [x["ticker"] for g in result.values() for x in g]
        with ThreadPoolExecutor(8) as pool:
            intr = dict(zip(all_t, pool.map(lambda t: safe(fetcher.intraday, t), all_t)))
        spy_prev = spy[-1]["c"]
        spy_bars = intr.get(bench) or []
        bq = pre_quote(spy_bars, spy_prev, now, None, None)
        if bq["price"] is not None:
            bq["rs"] = 0.0
        pre_block["benchmark"] = bq
        pre_block["active"] = bq["price"] is not None
        for t in idx_t:
            ib = safe(fetcher.intraday, t) or []
            if daily.get(t):
                idx_pre[t] = pre_quote(ib, daily[t][-1]["c"], now, spy_bars, spy_prev)
        for gname, items in result.items():
            for x in items:
                x["pre"] = pre_quote(intr.get(x["ticker"]) or [], x["_daily"][-1]["c"], now,
                                     spy_bars, spy_prev)
            with_rs = [x for x in items if x["pre"]["rs"] is not None]
            fresh = [x for x in items if x["pre"]["status"] == "live"]
            pre_block["coverage"][gname] = len(with_rs)
            pre_block["fresh"][gname] = len(fresh)
            pick = rotation_pick({x["ticker"]: x["pre"]["perf"] for x in with_rs})
            if pick:
                pick["confirmed"] = bool(pick["confirmed"] and len(fresh) >= PRE_COVERAGE * len(items))
            pre_block["rotations"][gname] = pick
        with ThreadPoolExecutor(8) as pool:
            s_intr = dict(zip(leader_t, pool.map(lambda t: safe(fetcher.intraday, yahoo_sym(t)), leader_t)))
        for x in result["main"] + result["sub"]:
            closes = x.get("_leaderClose", {})
            for r in x.get("leaders", []):
                q = pre_quote(s_intr.get(r["t"]) or [], closes.get(r["t"]), now, None, None)
                spy_pre = bq["perf"]
                rs = rnd(q["perf"] - spy_pre) if q["perf"] is not None and spy_pre is not None else None
                r["pre"] = {"perf": q["perf"], "rs": rs, "status": q["status"]}
        for gname in ("main", "sub"):
            set_rating([r["pre"] for x in result[gname] for r in x.get("leaders", [])], "rs", "rating")

    rot = {g: daily_rotations(items) for g, items in result.items() if items}

    # ---- long window for the performance chart: cumulative % over SPY's last LONG_N sessions
    long_dates = [b["date"] for b in spy[-LONG_N:]]
    def long_perf(bars):
        by = {b["date"]: b["adj"] for b in bars or []}
        cl = [by.get(d2) for d2 in long_dates]
        first = next((c for c in cl if c), None)
        if first is None:
            return None
        return [rnd(pct(c, first), 3) if c else None for c in cl]
    for items in result.values():
        for x in items:
            x["perfLong"] = long_perf(x.get("_daily"))
    idx_long = {t: long_perf(daily.get(t)) for t, _ in INDEX_LINES}

    cov = {"daily": 0, "monthly": 0, "unavailable": 0}
    for items in result.values():
        for x in items:
            cov[x["etfFlowCoverage"]] = cov.get(x["etfFlowCoverage"], 0) + 1
            x.pop("_daily", None)
            x.pop("_leaderClose", None)

    return {
        "updatedAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "asOf": spy[-1]["date"],
        "session": session,
        "source": "Yahoo Finance chart data + ETFIQ fund flows + TradingView earnings + Bybit instruments",
        "refreshSeconds": 60,
        "benchmark": benchmark,
        "datesLong": [ddmm(d2) for d2 in long_dates],
        "indices": [dict(line, perfLong=idx_long.get(t), pre=(pre_block["benchmark"] if t == bench else idx_pre.get(t)))
                    for t, lab in INDEX_LINES for line in [index_line(t, lab)] if line],
        "preMarket": pre_block,
        "etfFlowSource": "ETFIQ Open Data",
        "etfFlowCoverage": cov,
        "bybitPerpSource": bybit_src,
        "bybitPerpCoverage": {"live": bybit_ok, "etf": len(bybit_etf), "stock": len(bybit_stock)},
        "main": result["main"],
        "sub": result["sub"],
        "dailyRotations": rot.get("main", []),
        "subDailyRotations": rot.get("sub", []),
        "breadthMeta": breadth["meta"],
        "breadthHistory": breadth["history"],
        "marketBreadth": breadth.get("market"),
        "marketBreadthHistory": breadth.get("marketHistory") or {},
        "errors": ERRORS[:50],
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mock", action="store_true", help="synthetic data, no network")
    ap.add_argument("--now", help="override New York time, e.g. 2026-11-16T07:50")
    ap.add_argument("--out", default=str(ROOT / "data" / "rotation.json"))
    a = ap.parse_args()
    now = datetime.fromisoformat(a.now).replace(tzinfo=NY) if a.now else datetime.now(NY)
    fetcher = MockFetcher(now) if a.mock else LiveFetcher()
    data = build(fetcher, now)
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), "utf-8")
    log(f"wrote {out} main={len(data['main'])} sub={len(data['sub'])} errors={len(data['errors'])}")
    for e in data["errors"][:15]:
        log("  ! " + e)


if __name__ == "__main__":
    main()
