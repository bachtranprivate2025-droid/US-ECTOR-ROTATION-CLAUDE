#!/usr/bin/env python3
"""Build data/cross_asset.json for cross-asset.html (Commodity · Crypto · World ETF tracker).

Same engine as build_data.py (Yahoo daily + 5-minute pre-market, ETFIQ net flow, Bybit perps) and the
same rules: performance D/3D/1W/1M, RS vs SPY, score 0.15·RS D + 0.35·RS 1W + 0.50·RS 1M, strength /5,
rotation label, RS 10 sessions, RVOL. Extra for macro assets: 3M / YTD, MA20/50/200 trend, distance
from the 52-week high, and a per-group cross-check (every group holds >= 2 ETFs).

Run `python scripts/build_cross_asset.py --mock` for an offline test.
"""
from __future__ import annotations

import argparse
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_data import (  # noqa: E402
    NY, ROOT, PRE_COVERAGE, LiveFetcher, MockFetcher, align, ddmm, flow_block, log, pct,
    pre_quote, rank_group, rnd, rotation_label, rotation_pick, session_state, set_rating, stock_metrics,
    strength_from_rank, yahoo_sym,
)

ERR: list[str] = []
LONG_N = 100
MIN_SESSIONS = 45  # recently listed ETFs need ~2 months of history before they are ranked


def safe(fn, *a):
    try:
        return fn(*a)
    except Exception as ex:  # noqa: BLE001
        ERR.append(f"{getattr(fn, '__name__', 'fn')} {a[0] if a else ''}: {ex}")
        return None


def sma(arr: list[float], n: int) -> float | None:
    return sum(arr[-n:]) / n if len(arr) >= n else None


def trend_label(c, m20, m50, m200) -> str:
    if None in (c, m50):
        return "N/A"
    if m200 is None:
        return "Trên MA50" if c > m50 else "Dưới MA50"
    if c > m50 > m200:
        return "Uptrend"
    if c < m50 < m200:
        return "Downtrend"
    if c > m50 and m50 <= m200:
        return "Hồi phục"
    if c <= m50 and c > m200:
        return "Điều chỉnh"
    return "Đi ngang"


def compute(entry: dict, bars: list[dict], spy: list[dict], flows: dict | None) -> dict:
    e, s = align(bars, spy)
    n = len(e)
    if n < MIN_SESSIONS:
        raise RuntimeError(f"{entry['ticker']}: only {n} aligned sessions")
    ec, sc = [b["adj"] for b in e], [b["adj"] for b in s]

    def perf(arr, k, i=None):
        i = len(arr) - 1 if i is None else i
        return pct(arr[i], arr[i - k]) if i - k >= 0 else None

    out = {k: entry[k] for k in ("ticker", "name", "group", "cls")}
    out["price"] = rnd(e[-1]["c"], 4)
    out["sessions"] = n
    for key, k in (("D", 1), ("3D", 3), ("W", 5), ("M", 21), ("3M", 63)):
        pe, ps = perf(ec, k), perf(sc, k)
        out["perf" + key] = rnd(pe)
        out["rs" + key] = rnd(pe - ps) if pe is not None and ps is not None else None

    # YTD: from the last close of the previous calendar year
    yr = e[-1]["date"][:4]
    prev = [i for i, b in enumerate(e) if b["date"][:4] < yr]
    if prev:
        i0 = prev[-1]
        py, ps = pct(ec[-1], ec[i0]), pct(sc[-1], sc[i0])
        out["perfYTD"], out["rsYTD"] = rnd(py), rnd(py - ps)
    else:
        out["perfYTD"] = out["rsYTD"] = None

    last15 = list(range(max(0, n - 15), n))
    out["perf15"] = [rnd(pct(ec[i], ec[last15[0]])) for i in last15]
    out["dates15"] = [ddmm(e[i]["date"]) for i in last15]
    last10 = list(range(n - 10, n))
    out["dates10"] = [ddmm(e[i]["date"]) for i in last10]
    out["rs10"] = [rnd(perf(ec, 10, i) - perf(sc, 10, i)) if i >= 10 else None for i in last10]
    r = out["rs10"]
    out["rsTrend"] = "up" if r[-1] is not None and r[-4] is not None and r[-1] >= r[-4] else "down"

    rvol10 = []
    for i in last10:
        prev_v = [b["v"] for b in e[max(0, i - 20):i] if b["v"]]
        avg = sum(prev_v) / len(prev_v) if prev_v else 0
        rvol10.append(rnd(e[i]["v"] / avg) if avg else None)
    out["rvol10"], out["rvol"] = rvol10, rvol10[-1]

    # trend: raw closes (not dividend-adjusted) against their own moving averages
    raw = [b["c"] for b in e]
    c = raw[-1]
    m20, m50, m200 = sma(raw, 20), sma(raw, 50), sma(raw, 200)
    hi = max(b["h"] for b in e[-252:])
    out.update({
        "ma20": rnd(m20), "ma50": rnd(m50), "ma200": rnd(m200),
        "aboveMA20": None if m20 is None else c > m20,
        "aboveMA50": None if m50 is None else c > m50,
        "aboveMA200": None if m200 is None else c > m200,
        "distMA50": rnd(pct(c, m50)) if m50 else None,
        "high52": rnd(hi), "fromHigh52": rnd(pct(c, hi)), "high52Full": n >= 250,
        "trend": trend_label(c, m20, m50, m200),
    })

    sd, sw, sm = out["rsD"], out["rsW"], out["rsM"]
    out["score"] = rnd(0.15 * sd + 0.35 * sw + 0.50 * sm) if None not in (sd, sw, sm) else None
    out["rotation"] = rotation_label(sd, sw, sm)
    out.update(flow_block(flows))
    out["_daily"] = e
    return out


def group_summary(cls: dict, grp: dict, items: list[dict]) -> dict:
    mem = [x for x in items if x["group"] == grp["name"]]
    ok = [x for x in mem if x.get("score") is not None]

    def avg(k):
        v = [x[k] for x in ok if x.get(k) is not None]
        return rnd(sum(v) / len(v)) if v else None

    signs = {(x["rsW"] > 0) for x in ok if x.get("rsW") is not None}
    flows = [x["etfFlowTotal10"] for x in mem if x.get("etfFlowTotal10") is not None]
    best = max(ok, key=lambda x: x["score"]) if ok else None
    sd, sw, sm = avg("rsD"), avg("rsW"), avg("rsM")
    return {
        "cls": cls["key"], "name": grp["name"], "theme": grp["theme"],
        "tickers": [x["ticker"] for x in mem], "count": len(mem),
        "perfD": avg("perfD"), "perfW": avg("perfW"), "perfM": avg("perfM"), "perf3M": avg("perf3M"),
        "rsD": sd, "rsW": sw, "rsM": sm, "rs3M": avg("rs3M"), "score": avg("score"),
        "rotation": rotation_label(sd, sw, sm),
        # cross-check: every member agrees on the sign of 1W RS
        "agree": (len(signs) == 1) if len(ok) >= 2 else None,
        "above50": sum(1 for x in mem if x.get("aboveMA50")), "above200": sum(1 for x in mem if x.get("aboveMA200")),
        "flow10": round(sum(flows)) if flows else None,
        "best": best["ticker"] if best else None,
        "perps": grp.get("perpsLive", []), "related": grp.get("relatedLive", []),
    }


def build(fetcher: LiveFetcher, now: datetime) -> dict:
    cfg = json.loads((ROOT / "config" / "cross_asset.json").read_text("utf-8"))
    bench = cfg["benchmark"]
    entries = []
    for cl in cfg["classes"]:
        for g in cl["groups"]:
            for e in g["etfs"]:
                entries.append(dict(e, group=g["name"], cls=cl["key"]))
    ctx_t = [c["ticker"] for c in cfg["context"]]
    tickers = list(dict.fromkeys([bench] + ctx_t + [e["ticker"] for e in entries]))

    with ThreadPoolExecutor(8) as pool:
        daily = dict(zip(tickers, pool.map(lambda t: safe(fetcher.daily, t, "1y"), tickers)))
    if now.hour * 60 + now.minute < 570:  # before the open today's bar is not a session yet
        today = now.date().isoformat()
        daily = {k: ([b for b in v if b["date"] < today] if v else v) for k, v in daily.items()}
    spy = daily.get(bench)
    if not spy or len(spy) < MIN_SESSIONS:
        raise SystemExit("SPY daily data unavailable — aborting so the previous data stays online.")
    session = session_state(now, spy[-1]["date"])

    etf_t = [e["ticker"] for e in entries]
    with ThreadPoolExecutor(8) as pool:
        flows = dict(zip(etf_t, pool.map(lambda t: safe(fetcher.etfiq, t), etf_t)))

    # Bybit: the group's underlying perp (BTCUSDT, XAUTUSDT…) and an ETF perp if Bybit lists one
    try:
        live = fetcher.bybit()
        bybit_ok = True
    except Exception as ex:  # noqa: BLE001
        log(f"Bybit unavailable: {ex}")
        live, bybit_ok = set(), False
    def listed(p):  # live Bybit list when it answers, else the checked snapshot in config
        return (p in live) or not bybit_ok
    for cl in cfg["classes"]:
        for g in cl["groups"]:
            g["perpsLive"] = [p for p in g.get("perps", []) if listed(p)]
            g["relatedLive"] = [p for p in g.get("related", []) if listed(p)]

    all_perps = {p for cl in cfg["classes"] for g in cl["groups"] for p in g.get("perps", [])}
    items = []
    for e in entries:
        bars = daily.get(e["ticker"])
        if not bars:
            continue
        try:
            x = compute(e, bars, spy, flows.get(e["ticker"]))
            sym = f"{e['ticker']}USDT"
            # live list when Bybit answers, else the snapshot in config (bybitAsOf)
            coin = sym in all_perps  # e.g. Bitwise "XRP" ETF vs the XRPUSDT coin perp
            # perp of the asset the ETF holds (GLD → XAUUSDT, USO → CLUSDT, IBIT → BTCUSDT…)
            x["bybitPerp"] = (e["perp"] + ".P") if e.get("perp") and listed(e["perp"]) else None
            x["bybitEtfPerp"] = (sym + ".P") if not coin and (sym in live if bybit_ok else e.get("bybit") == sym) else None
            items.append(x)
        except Exception as ex:  # noqa: BLE001
            ERR.append(f"compute {e['ticker']}: {ex}")

    # rank inside each class, then across the whole universe
    classes_out = []
    for cl in cfg["classes"]:
        mine = [x for x in items if x["cls"] == cl["key"]]
        rank_group(mine)
        classes_out.append({"key": cl["key"], "label": cl["label"], "icon": cl.get("icon", ""),
                            "groups": [group_summary(cl, g, mine) for g in cl["groups"]]})
    ok = sorted([x for x in items if x.get("score") is not None], key=lambda x: x["score"], reverse=True)
    for i, x in enumerate(ok, 1):
        x["rankAll"], x["strengthAll"] = i, strength_from_rank(i, len(ok))
    groups_all = sorted([g for c in classes_out for g in c["groups"] if g["score"] is not None],
                        key=lambda g: g["score"], reverse=True)
    for i, g in enumerate(groups_all, 1):
        g["rank"], g["strength"] = i, strength_from_rank(i, len(groups_all))

    # representative stocks per group (leader map): metrics vs SPY, RS Rating = percentile of 1-day RS
    stock_t = sorted({t for cl in cfg["classes"] for g in cl["groups"] for t in g.get("stocks", [])})
    with ThreadPoolExecutor(8) as pool:
        s_daily = dict(zip(stock_t, pool.map(lambda t: safe(fetcher.daily, yahoo_sym(t), "1y"), stock_t)))
    if now.hour * 60 + now.minute < 570:
        today_ = now.date().isoformat()
        s_daily = {k: ([b for b in v if b["date"] < today_] if v else v) for k, v in s_daily.items()}
    snap = {}
    try:
        snap = json.loads((ROOT / "config" / "universe.json").read_text("utf-8")).get("bybitSnapshot", {}).get("stock", {})
    except Exception:  # noqa: BLE001
        pass

    def stock_perp(t):
        if bybit_ok:
            b = t.replace(".", "")
            hit = next((x for x in (b + "USDT", b + "STOCKUSDT", b + "XUSDT") if x in live), None)
            return hit + ".P" if hit else None
        return snap[t] + ".P" if t in snap else None
    smet = {}
    for t, bars in s_daily.items():
        m = stock_metrics(bars, spy) if bars else None
        if m and m.get("rsD") is not None:
            m["bybit"] = stock_perp(t)
            smet[t] = m
    set_rating(list(smet.values()), "rsD", "rating")
    for c in classes_out:
        cfg_g = {g["name"]: g for cl in cfg["classes"] if cl["key"] == c["key"] for g in cl["groups"]}
        for g in c["groups"]:
            lst = [dict(t=t, **{k: v for k, v in smet[t].items() if not k.startswith("_")})
                   for t in cfg_g.get(g["name"], {}).get("stocks", []) if t in smet]
            g["leaders"] = sorted(lst, key=lambda r: r["rating"], reverse=True)

    # daily rotation pick per class (same thresholds as the sector dashboard)
    def rot_hist(mine, sessions=10):
        if len(mine) < 2:
            return []
        by_t = {x["ticker"]: {b["date"]: b["adj"] for b in x["_daily"]} for x in mine}
        dates = sorted(set.intersection(*(set(v) for v in by_t.values())))
        out = []
        for i in range(len(dates) - 1, max(0, len(dates) - 1 - sessions), -1):
            r = rotation_pick({t: pct(v[dates[i]], v[dates[i - 1]]) for t, v in by_t.items()})
            if r:
                r["date"] = dates[i]
                out.append(r)
        return out
    for c in classes_out:
        c["rotations"] = rot_hist([x for x in items if x["cls"] == c["key"]])

    # context lines (SPY, QQQ, ACWI, UUP)
    context = []
    for c in cfg["context"]:
        b = daily.get(c["ticker"])
        if not b or len(b) < 64:
            continue
        cl_ = [x["adj"] for x in b]
        context.append({"ticker": c["ticker"], "label": c["label"], "price": rnd(b[-1]["c"]),
                        "perfD": rnd(pct(cl_[-1], cl_[-2])), "perfW": rnd(pct(cl_[-1], cl_[-6])),
                        "perfM": rnd(pct(cl_[-1], cl_[-22])), "perf3M": rnd(pct(cl_[-1], cl_[-64]))})

    # pre-market
    pre_block = {"active": False, "benchmark": None, "fresh": 0, "coverage": 0, "rotations": {}}
    if session == "premarket":
        all_t = [bench] + [x["ticker"] for x in items]
        with ThreadPoolExecutor(8) as pool:
            intr = dict(zip(all_t, pool.map(lambda t: safe(fetcher.intraday, t), all_t)))
        spy_prev, spy_bars = spy[-1]["c"], intr.get(bench) or []
        bq = pre_quote(spy_bars, spy_prev, now, None, None)
        if bq["price"] is not None:
            bq["rs"] = 0.0
        pre_block.update(benchmark=bq, active=bq["price"] is not None)
        for x in items:
            x["pre"] = pre_quote(intr.get(x["ticker"]) or [], x["_daily"][-1]["c"], now, spy_bars, spy_prev)
        pre_block["coverage"] = sum(1 for x in items if x["pre"]["rs"] is not None)
        pre_block["fresh"] = sum(1 for x in items if x["pre"]["status"] == "live")
        with ThreadPoolExecutor(8) as pool:
            s_intr = dict(zip(list(smet), pool.map(lambda t: safe(fetcher.intraday, yahoo_sym(t)), list(smet))))
        pres = []
        for c in classes_out:
            for g in c["groups"]:
                for r in g.get("leaders", []):
                    q = pre_quote(s_intr.get(r["t"]) or [], smet[r["t"]]["_close"], now, None, None)
                    rs = rnd(q["perf"] - bq["perf"]) if q["perf"] is not None and bq["perf"] is not None else None
                    r["pre"] = {"perf": q["perf"], "rs": rs, "status": q["status"]}
                    pres.append(r["pre"])
        set_rating([p for p in pres if p["rs"] is not None], "rs", "rating")
        for c in classes_out:
            mine = [x for x in items if x["cls"] == c["key"] and x["pre"]["rs"] is not None]
            pick = rotation_pick({x["ticker"]: x["pre"]["perf"] for x in mine})
            if pick:
                tot = sum(1 for x in items if x["cls"] == c["key"])
                fresh = sum(1 for x in mine if x["pre"]["status"] == "live")
                pick["confirmed"] = bool(pick["confirmed"] and fresh >= PRE_COVERAGE * tot)
            pre_block["rotations"][c["key"]] = pick

    long_dates = [b["date"] for b in spy[-LONG_N:]]
    for x in items:
        by = {b["date"]: b["adj"] for b in x["_daily"]}
        cl_ = [by.get(d) for d in long_dates]
        first = next((v for v in cl_ if v), None)
        x["perfLong"] = [rnd(pct(v, first), 3) if v else None for v in cl_] if first else None
        x.pop("_daily", None)
    spy_c = [b["adj"] for b in spy[-LONG_N:]]
    spy_long = [rnd(pct(v, spy_c[0]), 3) for v in spy_c]
    index_long = {"SPY": spy_long}
    for t in ("QQQ",):  # NQ tracked with QQQ so its sessions line up with the ETFs
        by = {b["date"]: b["adj"] for b in daily.get(t) or []}
        cl_ = [by.get(d) for d in long_dates]
        first = next((v for v in cl_ if v), None)
        if first:
            index_long[t] = [rnd(pct(v, first), 3) if v else None for v in cl_]

    return {
        "updatedAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "asOf": spy[-1]["date"], "session": session, "refreshSeconds": 60,
        "source": "Yahoo Finance chart data + ETFIQ fund flows + Bybit instruments",
        "benchmark": bench, "context": context,
        "datesLong": [ddmm(d) for d in long_dates], "benchLong": spy_long, "indexLong": index_long,
        "bybitLive": bybit_ok, "bybitAsOf": cfg.get("bybitAsOf"), "bybitNote": cfg.get("bybitNote"), "preMarket": pre_block,
        "classes": classes_out, "items": items, "errors": ERR[:50],
    }


class MockXA(MockFetcher):
    """MockFetcher with a year of sessions so MA200 / 52-week figures are exercised offline."""

    def __init__(self, now_ny: datetime):
        super().__init__(now_ny)
        days, d = [], now_ny.date()
        while len(days) < 260:
            if d.weekday() < 5:
                days.append(d)
            d -= timedelta(days=1)
        days.reverse()
        if now_ny.time() < datetime.strptime("09:30", "%H:%M").time():
            days = [x for x in days if x < now_ny.date()]
        self.days = days


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mock", action="store_true")
    ap.add_argument("--now", help="override New York time, e.g. 2026-12-08T07:50")
    ap.add_argument("--out", default=str(ROOT / "data" / "cross_asset.json"))
    a = ap.parse_args()
    now = datetime.fromisoformat(a.now).replace(tzinfo=NY) if a.now else datetime.now(NY)
    data = build(MockXA(now) if a.mock else LiveFetcher(), now)
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), "utf-8")
    log(f"wrote {out} items={len(data['items'])} errors={len(data['errors'])}")
    for e in data["errors"][:15]:
        log("  ! " + e)


if __name__ == "__main__":
    main()
