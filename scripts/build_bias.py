#!/usr/bin/env python3
"""Build data/bias.json for daily-bias.html (live daily bias of SPY · QQQ · DIA).

What is computed (rules and hit rates come from the backtests of 11–12/2026, see README):
1. Call (known after the close): position of the close inside the regular-session range (top third /
   bottom third) + close versus the 70% value area (30-minute bars, 40 bins) → which side of
   yesterday's range (PDH / PDL) is the likely draw.
2. At 09:30: the open versus the value area and the nearer of PDH / PDL = default first target.
3. At 10:00: the first 30-minute bar toward / against that target.
4. Regime (QQQ, SPY vs SMA200 / SMA50), swing signals (SPY pullback, RSI oversold, H4 pullback,
   NQ 24h rejection) and the 12-month leaders that those signals buy.
5. Journal: the same call replayed on the last ~58 sessions, so the page shows its own hit rate.

Slow data (2 years of daily bars, 30-minute / 1-hour history, calendar) is cached with --cache, so the
live loop only downloads a few small files every minute. Standard library only.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_data import NY, ROOT, LiveFetcher, http_json, log, rnd  # noqa: E402

TRIO = [("SPY", "S&P 500 · ES"), ("QQQ", "Nasdaq 100 · NQ"), ("DIA", "Dow Jones · YM")]
SECTORS = ["XLK", "XLF", "XLV", "XLY", "XLC", "XLI", "XLP", "XLE", "XLU", "XLRE", "XLB"]
# the 22 sub-sector ETFs of the pullback backtest (one per family)
SUBS = ["XBI", "XME", "XOP", "SMH", "IDU", "PJP", "OIH", "IGV", "SKYY", "IHF", "CIBR", "IYZ", "IAI", "XAR",
        "IYR", "IHI", "IYT", "JETS", "PBJ", "ONLN", "PEJ", "KRE"]
FAMILY = {"SKYY": "IGV", "JETS": "IYT"}
BINS, VA_PCT = 40, 0.70
OPEN_M, CLOSE_M, OR_END = 570, 960, 600
SLOW_TTL, SLOW_TTL_CLOSED = 1800, 300
HOLIDAYS = {"2026-12-25", "2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26", "2027-05-31", "2027-06-18",
            "2027-07-05", "2027-09-06", "2027-11-25", "2027-12-24"}
HALF_DAYS = {"2027-11-26": 780}   # 13:00 close
CAL_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
ERR: list[str] = []


# ---------------------------------------------------------------- sources
class Live(LiveFetcher):
    def bars(self, sym: str, rng: str, interval: str, pre: bool = False) -> list[dict]:
        res = self._yahoo(sym, {"range": rng, "interval": interval, "includePrePost": "true" if pre else "false"})
        ts, q = res.get("timestamp") or [], (res.get("indicators", {}).get("quote") or [{}])[0]
        out = []
        for i, t in enumerate(ts):
            c = (q.get("close") or [None] * len(ts))[i]
            if c is None:
                continue
            g = lambda k: (q.get(k) or [None] * len(ts))[i]  # noqa: E731
            o = g("open") or c
            out.append({"t": int(t), "o": o, "h": max(g("high") or c, c, o), "l": min(g("low") or c, c, o), "c": c, "v": g("volume") or 0})
        return out

    def day_bars(self, sym: str) -> list[dict]:
        return self.daily(sym, "2y")

    def calendar(self) -> list[dict]:
        return http_json(CAL_URL, retries=2)


class Fixture:
    """Real bars saved from TradingView (offline test): <EXCH>_<SYM>__<interval>.json, cut at --now."""
    MAP = {"SPY": "AMEX_SPY", "QQQ": "NASDAQ_QQQ", "DIA": "AMEX_DIA", "NQ=F": "CME_MINI_NQ1_", "^VIX": "CBOE_VIX"}

    def __init__(self, folder: str, now: datetime):
        self.dir, self.now = Path(folder), now

    def _raw(self, sym, interval):
        if sym not in self.MAP:
            raise RuntimeError(f"fixture has no {sym}")
        return json.loads((self.dir / f"{self.MAP[sym]}__{interval}.json").read_text())["bars"]

    def bars(self, sym, rng, interval, pre=False):
        iv = {"60m": "1h"}.get(interval, interval)
        cut = self.now.timestamp()
        out = [dict(b, v=b["v"] or 0) for b in self._raw(sym, iv) if b["t"] < cut]
        if rng == "5d":
            out = [b for b in out if b["t"] > cut - 5 * 86400]
        return out

    def day_bars(self, sym):
        out = []
        today, m = self.now.date().isoformat(), mins(self.now)
        for b in self._raw(sym, "1D"):
            d = ny(b["t"]).date().isoformat()
            if d > today or (d == today and m < OPEN_M):
                continue
            b = {"date": d, "o": b["o"], "h": b["h"], "l": b["l"], "c": b["c"], "adj": b["c"], "v": b["v"] or 0}
            if d == today and m < CLOSE_M:   # rebuild the running bar from 5-minute bars
                r = [x for x in self.bars(sym, "", "5m") if ny(x["t"]).date().isoformat() == d and OPEN_M <= mins(ny(x["t"])) < CLOSE_M]
                if not r:
                    continue
                b.update(o=r[0]["o"], h=max(x["h"] for x in r), l=min(x["l"] for x in r), c=r[-1]["c"], adj=r[-1]["c"])
            out.append(b)
        return out

    def calendar(self):
        raise RuntimeError("fixture: no calendar")


# ---------------------------------------------------------------- helpers
def ny(t: int) -> datetime:
    return datetime.fromtimestamp(t, NY)


def mins(d: datetime) -> int:
    return d.hour * 60 + d.minute


def safe(fn, *a, default=None):
    try:
        return fn(*a)
    except Exception as ex:  # noqa: BLE001
        ERR.append(f"{getattr(fn, '__name__', 'fn')} {a[0] if a and isinstance(a[0], str) else ''}: {ex}"[:200])
        return default


def is_session(d: date) -> bool:
    return d.weekday() < 5 and d.isoformat() not in HOLIDAYS


def next_session(d: date) -> date:
    d += timedelta(days=1)
    while not is_session(d):
        d += timedelta(days=1)
    return d


def sma(a: list[float], n: int, i: int | None = None):
    i = len(a) - 1 if i is None else i
    return sum(a[i - n + 1:i + 1]) / n if i - n + 1 >= 0 else None


def wilder(vals: list[float], n: int) -> list[float | None]:
    out: list[float | None] = [None] * len(vals)
    if len(vals) < n:
        return out
    x = sum(vals[:n]) / n
    out[n - 1] = x
    for i in range(n, len(vals)):
        x = (x * (n - 1) + vals[i]) / n
        out[i] = x
    return out


def atr(b: list[dict], n: int = 14) -> list[float | None]:
    tr = [b[0]["h"] - b[0]["l"]] + [max(b[i]["h"] - b[i]["l"], abs(b[i]["h"] - b[i - 1]["c"]), abs(b[i]["l"] - b[i - 1]["c"]))
                                    for i in range(1, len(b))]
    return wilder(tr, n)


def rsi(c: list[float], n: int) -> list[float | None]:
    up = [max(c[i] - c[i - 1], 0) for i in range(1, len(c))]
    dn = [max(c[i - 1] - c[i], 0) for i in range(1, len(c))]
    u, d = wilder(up, n), wilder(dn, n)
    return [None] + [None if x is None else (100.0 if y == 0 else 100 - 100 / (1 + x / y)) for x, y in zip(u, d)]


def value_area(bars: list[dict]):
    """70% value area (volume spread evenly over each bar's range), same as the Pine script."""
    if not bars:
        return None, None, None
    hi, lo = max(b["h"] for b in bars), min(b["l"] for b in bars)
    if hi <= lo:
        return None, None, None
    step, vols = (hi - lo) / BINS, [0.0] * BINS
    for b in bars:
        b0 = max(0, min(BINS - 1, int((b["l"] - lo) // step)))
        b1 = max(0, min(BINS - 1, int((b["h"] - lo) // step)))
        for j in range(b0, b1 + 1):
            vols[j] += (b["v"] or 0) / (b1 - b0 + 1)
    tot = sum(vols)
    if tot <= 0:
        return None, None, None
    p = vols.index(max(vols))
    acc, up, dn = vols[p], p, p
    while acc < VA_PCT * tot and (up < BINS - 1 or dn > 0):
        a = vols[up + 1] if up < BINS - 1 else -1.0
        b = vols[dn - 1] if dn > 0 else -1.0
        if a >= b:
            up += 1; acc += a
        else:
            dn -= 1; acc += b
    return lo + (up + 1) * step, lo + dn * step, lo + (p + 0.5) * step


def call_of(h, l, c, vah, val) -> dict:
    clv = (c - l) / (h - l) if h > l else 0.5
    cv = 1 if clv >= 0.667 else -1 if clv <= 0.333 else 0
    vv = 0 if vah is None else 1 if c > vah else -1 if c < val else 0
    s = cv + vv
    return {"side": (s > 0) - (s < 0), "candle": cv, "va": vv, "clv": rnd(clv, 3)}


def rth_days(b30: list[dict]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for b in b30:
        t = ny(b["t"])
        if OPEN_M <= mins(t) < CLOSE_M:
            out.setdefault(t.date().isoformat(), []).append(b)
    return out


# ---------------------------------------------------------------- one session
# Chance that a level still untouched is traded before the close, by x = distance in ATR(14) / sqrt(share of the
# session left). Measured on 64,297 half-hour states of SPY, QQQ (07/2020–12/2026) and DIA (01/2023–12/2026);
# the curve is stable by time of day, side and period.
CURVE = [(0, 1.0), (.025, .954), (.075, .843), (.125, .75), (.175, .648), (.25, .548), (.35, .386), (.45, .304), (.55, .225), (.70, .147),
         (.90, .089), (1.15, .05), (1.5, .025), (2.1, .013), (2.8, .001), (9, 0.0)]


def p_touch(dist_atr: float, m: int, end: int = CLOSE_M) -> float | None:
    left = (end - max(m, OPEN_M)) / (CLOSE_M - OPEN_M)
    if left <= 0 or dist_atr is None:
        return None
    x = max(0.0, dist_atr) / left ** 0.5
    for (x0, y0), (x1, y1) in zip(CURVE, CURVE[1:]):
        if x <= x1:
            return rnd(y0 + (y1 - y0) * (x - x0) / (x1 - x0), 3)
    return 0.0


def view(call: int, o: float | None, L: dict, a: float, or_dir: int | None, touch: dict | None) -> dict:
    """Side and checklist for an open (real or provisional) against yesterday's levels."""
    if o is None:
        return {"side": 0, "state": "none"}
    if o > L["pdh"] or o < L["pdl"]:
        return {"side": 0, "state": "gap", "gap": 1 if o > L["pdh"] else -1}
    up, dn = (L["pdh"] - o) / a, (o - L["pdl"]) / a
    side = 1 if up < dn else -1
    dist = min(up, dn)
    zone = 0 if L["vah"] is None else 1 if o > L["vah"] else -1 if o < L["val"] else 0
    checks = {"call": 1 if call == side else -1 if call == -side else 0,
              "zone": 1 if zone == side else -1 if zone == -side else 0,
              "or30": None if or_dir is None else 1 if or_dir == side else -1 if or_dir == -side else 0}
    state = "live"
    if touch:
        first = touch.get("first")
        state = "hit" if first == side else "fail" if first == -side else "both" if first == 0 else "live"
    return {"side": side, "state": state, "zone": zone, "distAtr": rnd(dist, 3), "distUp": rnd(up, 3), "distDn": rnd(dn, 3),
            "target": rnd(L["pdh"] if side > 0 else L["pdl"], 2), "against": rnd(L["pdl"] if side > 0 else L["pdh"], 2),
            "score": sum(1 for v in checks.values() if v == 1), "of": sum(1 for v in checks.values() if v is not None),
            "checks": checks}


def touches(bars: list[dict], pdh: float, pdl: float) -> dict:
    tu = next((b["t"] for b in bars if b["h"] > pdh), None)
    td = next((b["t"] for b in bars if b["l"] < pdl), None)
    first = None
    if tu or td:
        first = 0 if tu == td else 1 if (tu or 9e18) < (td or 9e18) else -1
    return {"up": tu, "dn": td, "first": first}


def session_block(day: str, ref: dict, va: tuple, a: float, b5: list[dict], now: datetime, last_px: float | None) -> dict:
    """ref = daily bar of the previous session, va = its value area, b5 = 5-minute bars incl. extended hours."""
    L = {"pdh": ref["h"], "pdl": ref["l"], "vah": va[0], "val": va[1], "poc": va[2]}
    call = call_of(ref["h"], ref["l"], ref["c"], va[0], va[1])
    end = HALF_DAYS.get(day, CLOSE_M)
    today = [b for b in b5 if ny(b["t"]).date().isoformat() == day]
    rth = [b for b in today if OPEN_M <= mins(ny(b["t"])) < end]
    pre = [b for b in today if mins(ny(b["t"])) < OPEN_M]
    out = {"date": day, "ref": ref["date"], "levels": {k: rnd(v, 2) for k, v in L.items()}, "refClose": rnd(ref["c"], 2), "call": call, "atr": rnd(a, 2)}
    if rth:
        o = rth[0]["o"]
        orb = [b for b in rth if mins(ny(b["t"])) < OR_END]
        past_or = now.date().isoformat() > day or mins(now) >= OR_END
        ob = {"o": rnd(o, 2), "h": rnd(max(b["h"] for b in orb), 2), "l": rnd(min(b["l"] for b in orb), 2), "c": rnd(orb[-1]["c"], 2)} if orb else None
        d = None
        if past_or and orb:
            d = (orb[-1]["c"] > o) - (orb[-1]["c"] < o)
        tc = touches(rth, L["pdh"], L["pdl"])
        # a level already taken inside the first 30 minutes: the bar is no confirmation any more
        in_or = tc["first"] is not None and min(x for x in (tc["up"], tc["dn"]) if x) < orb[-1]["t"] + 300 if orb and tc["first"] is not None else False
        out.update({"open": rnd(o, 2), "provisional": False, "or30": ob, "orDir": d, "orTouched": bool(in_or), "touch": tc,
                    "hi": rnd(max(b["h"] for b in rth), 2), "lo": rnd(min(b["l"] for b in rth), 2), "px": rnd(rth[-1]["c"], 2), "pxT": rth[-1]["t"],
                    "view": view(call["side"], o, L, a, d, tc)})
        out["view"]["orTouched"] = bool(in_or)
    else:
        px = pre[-1]["c"] if pre else last_px
        out.update({"open": None, "provisional": True, "px": rnd(px, 2), "pxT": pre[-1]["t"] if pre else None, "pre": bool(pre),
                    "view": view(call["side"], px, L, a, None, None)})
    # live odds of trading PDH / PDL before the close (None = already traded or session over)
    t = out.get("touch") or {}
    live = now.date().isoformat() <= day and not (now.date().isoformat() == day and mins(now) >= end)
    mm = mins(now) if now.date().isoformat() == day else OPEN_M
    ok = live and out.get("px") is not None
    out["p"] = {"up": p_touch((L["pdh"] - out["px"]) / a, mm, end) if ok and not t.get("up") and out["px"] <= L["pdh"] else None,
                "dn": p_touch((out["px"] - L["pdl"]) / a, mm, end) if ok and not t.get("dn") and out["px"] >= L["pdl"] else None}
    out["line"] = [[mins(ny(b["t"])), rnd(b["c"], 2)] for b in today if 240 <= mins(ny(b["t"])) < 960]
    return out


# ---------------------------------------------------------------- journal
def journal(daily: list[dict], days30: dict) -> dict:
    idx = {b["date"]: i for i, b in enumerate(daily)}
    A = atr(daily)
    rows, dates = [], sorted(d for d in days30 if d in idx)
    for p, d in zip(dates, dates[1:]):
        i = idx[d]
        if i == 0 or daily[i - 1]["date"] != p or len(days30[p]) < 6 or A[i - 1] is None:
            continue
        ref, cur, bars = daily[i - 1], daily[i], days30[d]
        va = value_area(days30[p])
        c = call_of(ref["h"], ref["l"], ref["c"], va[0], va[1])["side"]
        L = {"pdh": ref["h"], "pdl": ref["l"], "vah": va[0], "val": va[1]}
        tc = touches(bars, ref["h"], ref["l"])
        ob = bars[0]
        orb = (ob["c"] > ob["o"]) - (ob["c"] < ob["o"])
        v = view(c, ob["o"], L, A[i - 1], orb, tc)
        up, dn = cur["h"] > ref["h"], cur["l"] < ref["l"]
        rows.append({"d": d, "call": c, "hit": None if c == 0 else (up if c > 0 else dn), "up": up, "dn": dn,
                     "side": v["side"], "state": v["state"], "score": v.get("score"), "or": v.get("checks", {}).get("or30"),
                     "orT": tc["first"] is not None and min(x for x in (tc["up"], tc["dn"]) if x) == ob["t"],
                     "green": cur["c"] > ref["c"], "chg": rnd((cur["c"] / ref["c"] - 1) * 100, 2)})

    def rate(sel, ok):
        s = [r for r in rows if sel(r)]
        return {"n": len(s), "k": sum(1 for r in s if ok(r))}
    st = {"n": len(rows),
          "up": rate(lambda r: r["call"] > 0, lambda r: r["up"]), "dn": rate(lambda r: r["call"] < 0, lambda r: r["dn"]),
          "baseUp": rate(lambda r: True, lambda r: r["up"]), "baseDn": rate(lambda r: True, lambda r: r["dn"]),
          "near": rate(lambda r: r["side"] and r["state"] in ("hit", "fail"), lambda r: r["state"] == "hit"),
          "orYes": rate(lambda r: r["side"] and r["or"] == 1 and not r["orT"], lambda r: r["state"] == "hit"),
          "orNo": rate(lambda r: r["side"] and r["or"] == -1 and not r["orT"], lambda r: r["state"] == "hit"),
          "dir": rate(lambda r: r["call"], lambda r: r["green"] == (r["call"] > 0))}
    return {"stats": st, "rows": rows[-20:][::-1], "from": rows[0]["d"] if rows else None}


# ---------------------------------------------------------------- weekly target, regime, swing signals
def weeks(daily: list[dict]) -> list[dict]:
    out: list[dict] = []
    for b in daily:
        k = date.fromisoformat(b["date"]).isocalendar()[:2]
        if out and out[-1]["k"] == k:
            w = out[-1]; w["h"] = max(w["h"], b["h"]); w["l"] = min(w["l"], b["l"]); w["c"] = b["c"]; w["days"].append(b["date"])
        else:
            out.append({"k": k, "h": b["h"], "l": b["l"], "c": b["c"], "days": [b["date"]]})
    return out


def week_block(daily: list[dict], days30: dict, day: str) -> dict | None:
    """Levels and call of the last closed week, seen from session `day`."""
    k = date.fromisoformat(day).isocalendar()[:2]
    W = weeks(daily)
    done = [w for w in W if w["k"] < k]
    if not done:
        return None
    w = done[-1]
    va = value_area([b for d in w["days"] for b in days30.get(d, [])])
    c = call_of(w["h"], w["l"], w["c"], va[0], va[1])
    cur = [w2 for w2 in W if w2["k"] == k]
    return {"pwh": rnd(w["h"], 2), "pwl": rnd(w["l"], 2), "side": c["side"],
            "upDone": bool(cur and cur[-1]["h"] > w["h"]), "dnDone": bool(cur and cur[-1]["l"] < w["l"])}


def regime(d: list[dict]) -> dict:
    c = [b["c"] for b in d]
    m200, m200p, m50, m50p = sma(c, 200), sma(c, 200, len(c) - 21), sma(c, 50), sma(c, 50, len(c) - 11)
    px = c[-1]
    if px < m200:
        k = "long_down" if m200 < m200p else "new_down"
    else:
        k = "correction" if px < m50 and m50 < m50p else "up"
    return {"key": k, "date": d[-1]["date"], "c": rnd(px, 2), "ma200": rnd(m200, 2), "ma50": rnd(m50, 2),
            "d200": rnd((px / m200 - 1) * 100, 2), "d50": rnd((px / m50 - 1) * 100, 2), "slope200": rnd((m200 / m200p - 1) * 100, 2),
            "rsi14": rnd(rsi(c, 14)[-1], 1), "rsi2": rnd(rsi(c, 2)[-1], 1)}


def pullback(b: list[dict], ma: list, a: list, side: int = 1, look: int = 60) -> dict:
    """side=1: from above, touches MA + 0.25 ATR and closes on/above MA. side=-1: mirrored (rejection)."""
    n, sig = len(b), None

    def zone(i):
        return None if ma[i - 1] is None or a[i - 1] is None else ma[i - 1] + side * 0.25 * a[i - 1]

    def free(i):
        z = zone(i)
        return z is not None and (b[i]["l"] > z if side > 0 else b[i]["h"] < z)
    for i in range(max(4, n - look), n):
        z = zone(i)
        if z is None or not all(free(j) for j in (i - 1, i - 2, i - 3)):
            continue
        touch = b[i]["l"] <= z if side > 0 else b[i]["h"] >= z
        prev_ok = b[i - 1]["c"] > z if side > 0 else b[i - 1]["c"] < z
        hold = b[i]["c"] >= ma[i - 1] if side > 0 else b[i]["c"] < ma[i - 1]
        if touch and prev_ok and hold:
            sig = i
    arm = 0
    for j in range(n - 1, 4, -1):
        if not free(j):
            break
        arm += 1
    m, at = ma[-1], a[-1]
    return {"ago": None if sig is None else n - 1 - sig, "sigT": None if sig is None else b[sig].get("date") or ny(b[sig]["t"]).isoformat()[:16],
            "ma": rnd(m, 2), "zone": rnd(m + side * 0.25 * at, 2) if m and at else None, "armed": arm >= 3, "armN": min(arm, 3),
            "distAtr": rnd((b[-1]["c"] - m) / at, 2) if m and at else None}


def cross_down(x: list, lvl: float, look: int = 30):
    n = len(x)
    for i in range(n - 1, max(1, n - look), -1):
        if x[i] is not None and x[i - 1] is not None and x[i] < lvl <= x[i - 1]:
            return n - 1 - i
    return None


def h4_rth(b1h: list[dict], now: datetime) -> list[dict]:
    out: list[dict] = []
    for b in b1h:
        t = ny(b["t"])
        m = mins(t)
        if not OPEN_M <= m < CLOSE_M:
            continue
        k = (t.date().isoformat(), 0 if m < 810 else 1)
        if out and out[-1]["k"] == k:
            x = out[-1]; x["h"] = max(x["h"], b["h"]); x["l"] = min(x["l"], b["l"]); x["c"] = b["c"]
        else:
            out.append({"k": k, "t": b["t"], "o": b["o"], "h": b["h"], "l": b["l"], "c": b["c"]})
    d, m = now.date().isoformat(), mins(now)
    return [x for x in out if not (x["k"][0] == d and m < (810 if x["k"][1] == 0 else CLOSE_M))]


def h4_nq(b1h: list[dict], now: datetime) -> list[dict]:
    out: list[dict] = []
    for b in b1h:
        t = ny(b["t"])
        start = t.replace(minute=0, second=0, microsecond=0) - timedelta(hours=(t.hour - 18) % 24 % 4)
        k = start.isoformat()[:13]
        if out and out[-1]["k"] == k:
            x = out[-1]; x["h"] = max(x["h"], b["h"]); x["l"] = min(x["l"], b["l"]); x["c"] = b["c"]
        else:
            out.append({"k": k, "t": int(start.timestamp()), "end": int(start.timestamp()) + 4 * 3600, "o": b["o"], "h": b["h"], "l": b["l"], "c": b["c"]})
    return [x for x in out if x["end"] <= now.timestamp()]


def swing(spy: list[dict], qqq: list[dict], h1: dict, now: datetime) -> dict:
    """All on completed bars. `ago` = bars since the last signal (0 = the last completed bar)."""
    c, a = [b["c"] for b in spy], atr(spy)
    ma50 = [sma(c, 50, i) for i in range(len(c))]
    W, wk = weeks(spy), {}
    for i, w in enumerate(W):
        wk[w["k"]] = i
    wc = [w["c"] for w in W]

    def weekly(n):   # for bar i the average uses closed weeks only; shifted because pullback() reads ma[i-1]
        own = [sma(wc, n, wk[date.fromisoformat(b["date"]).isocalendar()[:2]] - 1) for b in spy]
        nxt = date.fromisoformat(spy[-1]["date"])
        k = next_session(nxt).isocalendar()[:2]
        tail = own[-1] if k == nxt.isocalendar()[:2] else sma(wc, n, len(wc) - 1)
        return own[1:] + [tail]
    out = {"spy": {"MA50 ngày": pullback(spy, ma50, a), "MA10 tuần": pullback(spy, weekly(10), a), "MA20 tuần": pullback(spy, weekly(20), a)}}
    q = [b["c"] for b in qqq]
    r14, r2 = rsi(q, 14), rsi(q, 2)
    out["rsi"] = {"r14": rnd(r14[-1], 1), "r14ago": cross_down(r14, 30), "r2": rnd(r2[-1], 1), "r2ago": cross_down(r2, 5)}
    for sym, lens in (("QQQ", (100, 200)), ("SPY", (200,))):
        b = h4_rth(h1.get(sym) or [], now)
        if len(b) < 210:
            continue
        x, at = [k["c"] for k in b], atr(b)
        blk = {f"MA{n} H4": pullback(b, [sma(x, n, i) for i in range(len(x))], at, look=40) for n in lens}
        if sym == "QQQ":
            h14, h2 = rsi(x, 14), rsi(x, 2)
            blk["rsi"] = {"r14": rnd(h14[-1], 1), "r14ago": cross_down(h14, 30), "r2": rnd(h2[-1], 1), "r2ago": cross_down(h2, 5)}
        out["h4" + sym] = blk
    b = h4_nq(h1.get("NQ=F") or [], now)
    if len(b) > 110:
        x = [k["c"] for k in b]
        out["nq24"] = dict(pullback(b, [sma(x, 100, i) for i in range(len(x))], atr(b), side=-1, look=40), c=rnd(x[-1], 2))
    return out


def leaders(etf: dict, tickers: list[str]) -> dict:
    rows = []
    for t in tickers:
        b = etf.get(t)
        if not b or len(b) < 251:
            continue
        c, adj = [x["c"] for x in b], [x["adj"] for x in b]
        m = sma(c, 200)
        rows.append({"t": t, "m12": rnd((adj[-1] / adj[-251] - 1) * 100, 1), "above200": c[-1] > m, "d": b[-1]["date"]})
    rows.sort(key=lambda r: -r["m12"])
    top, fam = [], set()
    for r in rows:
        f = FAMILY.get(r["t"], r["t"])
        if r["above200"] and f not in fam and len(top) < 3:
            top.append(r["t"]); fam.add(f)
    return {"top": top, "rows": rows, "n": len(rows)}


# ---------------------------------------------------------------- build
def load_slow(src, now: datetime, phase: str, cache: Path | None) -> dict:
    key = f"{now.date().isoformat()}|{phase}"
    ttl = SLOW_TTL_CLOSED if phase == "closed" else SLOW_TTL
    old = None
    if cache and cache.exists():
        old = safe(lambda: json.loads(cache.read_text()))
        if old and old.get("key") == key and time.time() - old.get("at", 0) < ttl:
            return old
    jobs = {("daily", t): (src.day_bars, t) for t, _ in TRIO}
    jobs.update({("etf", t): (src.day_bars, t) for t in SECTORS + SUBS})
    jobs.update({("b30", t): (src.bars, t, "60d", "30m") for t, _ in TRIO})
    jobs.update({("h1", "SPY"): (src.bars, "SPY", "1y", "60m"), ("h1", "QQQ"): (src.bars, "QQQ", "1y", "60m"),
                 ("h1", "NQ=F"): (src.bars, "NQ=F", "3mo", "60m"), ("cal", "x"): (src.calendar,)})
    with ThreadPoolExecutor(8) as ex:
        got = {k: ex.submit(safe, *v) for k, v in jobs.items()}
        got = {k: f.result() for k, f in got.items()}
    slow = {"key": key, "at": time.time(), "daily": {}, "etf": {}, "b30": {}, "h1": {}, "cal": got[("cal", "x")]}
    for (g, t), v in got.items():
        if g == "cal":
            continue
        slow[g][t] = v if v else ((old or {}).get(g) or {}).get(t)   # keep the previous copy if one request failed
    if slow["cal"] is None and old:
        slow["cal"] = old.get("cal")
    if cache:
        cache.write_text(json.dumps(slow))
    return slow


def calendar_rows(raw: list[dict] | None, now: datetime) -> list[dict] | None:
    if raw is None:
        return None
    out = []
    for e in raw:
        if e.get("country") != "USD" or e.get("impact") not in ("High", "Medium", "Holiday"):
            continue
        t = datetime.fromisoformat(e["date"]).astimezone(NY)
        if now.date() <= t.date() <= now.date() + timedelta(days=4):
            out.append({"t": int(t.timestamp()), "d": t.date().isoformat(), "title": str(e.get("title", ""))[:90], "impact": e["impact"],
                        "fc": e.get("forecast") or "", "pv": e.get("previous") or ""})
    return sorted(out, key=lambda x: x["t"])


def build(src, now: datetime, cache: Path | None = None) -> dict:
    today, m = now.date().isoformat(), mins(now)
    open_day = is_session(now.date())
    end = HALF_DAYS.get(today, CLOSE_M)
    phase = "closed" if not open_day or m >= end or m < 240 else "pre" if m < OPEN_M else "or" if m < OR_END else "open"
    before_open = open_day and m < OPEN_M
    slow = load_slow(src, now, phase, cache)
    with ThreadPoolExecutor(4) as ex:
        f5 = {t: ex.submit(safe, src.bars, t, "5d", "5m", True) for t, _ in TRIO}
        fv = ex.submit(safe, src.day_bars, "^VIX")
        b5 = {t: f.result() or [] for t, f in f5.items()}
        vix = fv.result()
    target = now.date() if open_day and m < end else next_session(now.date())
    symbols = []
    for t, name in TRIO:
        daily, b30 = slow["daily"].get(t), slow["b30"].get(t)
        if not daily or not b30:
            ERR.append(f"{t}: missing history")
            continue
        days30 = rth_days(b30)
        done = [b for b in daily if b["date"] < today or (b["date"] == today and phase == "closed" and not before_open)]
        # the 30-minute feed ends the session: the day's own high / low / close decide the levels
        A = atr(done)
        last_px = (b5[t][-1]["c"] if b5[t] else done[-1]["c"])
        ref = done[-1]
        s = {"t": t, "name": name}
        s["cur"] = session_block(target.isoformat(), ref, value_area(days30.get(ref["date"], [])), A[-1], b5[t], now, last_px)
        s["cur"]["week"] = week_block(done, days30, target.isoformat())
        p = done[-2]
        s["last"] = session_block(ref["date"], p, value_area(days30.get(p["date"], [])), A[-2], b5[t], now, None)
        s["last"].update(close=rnd(ref["c"], 2), chg=rnd((ref["c"] / p["c"] - 1) * 100, 2))
        s["prevClose"] = rnd(ref["c"], 2)
        s["journal"] = journal(done, {d: b for d, b in days30.items() if d <= ref["date"]})
        s["_done"] = done
        symbols.append(s)
    by = {s["t"]: s.pop("_done") for s in symbols}
    reg = {t: regime(by[t]) for t in ("QQQ", "SPY") if t in by and len(by[t]) > 221}
    sw = safe(swing, by["SPY"], by["QQQ"], slow["h1"], now) if "SPY" in by and "QQQ" in by else None
    etf = {k: [b for b in v if b["date"] < today or phase == "closed" and not before_open] for k, v in slow["etf"].items() if v}
    vx = None
    if vix and len(vix) > 1:
        vx = {"c": rnd(vix[-1]["c"], 2), "prev": rnd(vix[-2]["c"], 2), "date": vix[-1]["date"]}
    if len(symbols) < 2:
        raise RuntimeError("not enough index data: " + "; ".join(ERR[:5]))
    return {
        "updatedAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"), "builtFor": now.isoformat()[:19],
        "phase": phase, "session": target.isoformat(), "today": today, "halfDay": target.isoformat() in HALF_DAYS,
        "source": "Yahoo Finance · ForexFactory", "symbols": symbols, "vix": vx, "regime": reg, "swing": sw,
        "leaders": {"sector": leaders(etf, SECTORS), "sub": leaders(etf, SUBS)},
        "calendar": safe(calendar_rows, slow.get("cal"), now), "errors": ERR[:30],
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(ROOT / "data" / "bias.json"))
    ap.add_argument("--cache", help="file that keeps the slow data between runs of the live loop")
    ap.add_argument("--fixture", help="folder with saved bars (offline test)")
    ap.add_argument("--now", help="New York time, e.g. 2026-12-30T10:05 (with --fixture)")
    a = ap.parse_args()
    now = datetime.fromisoformat(a.now).replace(tzinfo=NY) if a.now else datetime.now(NY)
    src = Fixture(a.fixture, now) if a.fixture else Live()
    data = build(src, now, Path(a.cache) if a.cache else None)
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), "utf-8")
    log(f"wrote {out} phase={data['phase']} session={data['session']} errors={len(data['errors'])}")
    for e in data["errors"][:12]:
        log("  ! " + e)


if __name__ == "__main__":
    main()
