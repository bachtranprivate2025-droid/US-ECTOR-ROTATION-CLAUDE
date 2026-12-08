#!/usr/bin/env python3
"""Build 1-minute intraday files for the "Intraday Rotation" page (intraday.html).

One file per New York session: 720 one-minute slots from 04:00 to 15:59 ET (pre-market + regular
session) for SPY/QQQ/IWM, ES/NQ futures (ES=F, NQ=F) and every ETF in config/universe.json (11 main
sectors + sub-sections). Futures use the previous session's 15:59 ET price as "pc", so their perf is
measured from the same moment as the ETFs' previous close.

  --live OUT.json        today's session so far (run every minute by scripts/live_loop.py)
  --archive DIR          completed sessions of the last --days days → DIR/<YYYY-MM-DD>.json + DIR/index.json
                         + DIR/summary.json (15-minute closes of every stored session)
  --mock                 synthetic prices, no network (offline test)

Day file format
  {"date", "updated", "session": "pre|regular|closed", "start": "04:00", "step": 1, "n": 720,
   "open_idx": 330, "last_idx": <last slot with data>, "names": {...}, "groups": {"index", "main", "sub"},
   "tickers": {"XLK": {"pc": prev close, "o": 09:30 open, "c": [720 closes|null], "v": [720 volumes]}}}

Only the Python standard library is used. Yahoo serves 1-minute bars for the last ~30 days
(at most 7 days per request), so --days is capped at 29.
"""
from __future__ import annotations

import argparse
import json
import math
import random
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_data import NY, ROOT, LiveFetcher, log  # noqa: E402

START = dtime(4, 0)          # slot 0 = 04:00 ET
N_SLOTS = 720                # 04:00 → 15:59
OPEN_IDX = 330               # 09:30
INDEXES = ["SPY", "QQQ", "IWM"]
INDEX_NAMES = {"SPY": "S&P 500", "QQQ": "Nasdaq 100", "IWM": "Russell 2000"}
FUT = {"ES": "ES=F", "NQ": "NQ=F"}   # chart key -> Yahoo symbol (front-month continuous)
FUT_NAMES = {"ES": "E-mini S&P 500 (ES=F)", "NQ": "E-mini Nasdaq 100 (NQ=F)"}
KEEP_DAYS = 90               # archive retention (calendar days)


def universe() -> tuple[dict, dict]:
    cfg = json.loads((ROOT / "config" / "universe.json").read_text("utf-8"))
    groups = {"index": INDEXES[:], "fut": list(FUT), "main": [e["ticker"] for e in cfg["main"]],
              "sub": [e["ticker"] for e in cfg["sub"]]}
    names = {**INDEX_NAMES, **FUT_NAMES}
    for e in cfg["main"] + cfg["sub"]:
        names[e["ticker"]] = e["name"]
    return groups, names


def all_tickers(groups: dict) -> list[str]:
    seen, out = set(), []
    for g in ("index", "fut", "main", "sub"):
        for t in groups[g]:
            if t not in seen:
                seen.add(t)
                out.append(t)
    return out


def slot_of(ts: int) -> tuple[str, int]:
    dt = datetime.fromtimestamp(ts, NY)
    return dt.date().isoformat(), (dt.hour * 60 + dt.minute) - (START.hour * 60 + START.minute)


def session_state(now: datetime, day: str) -> str:
    if now.date().isoformat() != day:
        return "closed"
    m = now.hour * 60 + now.minute
    if m < 9 * 60 + 30:
        return "pre"
    return "regular" if m < 16 * 60 else "closed"


def rnd(x):
    return None if x is None else round(float(x), 3)


def ysym(t: str) -> str:
    return FUT.get(t, t)


def last_close_before(days: dict, d: str):
    """Futures "previous close": last 1-minute close at or before 15:59 ET of the latest day before d."""
    prev = sorted(x for x in days if x < d)
    for x in reversed(prev):
        for c in reversed(days[x]["c"]):
            if c is not None:
                return c
    return None


# ---------------------------------------------------------------- fetch (live)
class Fetch(LiveFetcher):
    def minutes(self, sym: str, params: dict) -> tuple[dict, dict]:
        """→ ({date: {"c": [...], "v": [...], "o": open930}}, meta)"""
        res = self._yahoo(sym, {"interval": "1m", "includePrePost": "true", **params})
        ts = res.get("timestamp") or []
        q = (res.get("indicators", {}).get("quote") or [{}])[0]
        cl, vo, op = q.get("close") or [], q.get("volume") or [], q.get("open") or []
        days: dict[str, dict] = {}
        for i, t in enumerate(ts):
            c = cl[i] if i < len(cl) else None
            if c is None:
                continue
            d, k = slot_of(int(t))
            if not 0 <= k < N_SLOTS:
                continue
            day = days.setdefault(d, {"c": [None] * N_SLOTS, "v": [0] * N_SLOTS, "o": None})
            day["c"][k] = rnd(c)
            day["v"][k] = int((vo[i] if i < len(vo) else 0) or 0)
            if k >= OPEN_IDX and day["o"] is None:
                day["o"] = rnd((op[i] if i < len(op) else None) or c)
        return days, res.get("meta") or {}

    def closes(self, sym: str) -> dict[str, float]:
        res = self._yahoo(sym, {"range": "3mo", "interval": "1d", "includePrePost": "false"})
        ts = res.get("timestamp") or []
        cl = ((res.get("indicators", {}).get("quote") or [{}])[0]).get("close") or []
        return {datetime.fromtimestamp(t, NY).date().isoformat(): cl[i]
                for i, t in enumerate(ts) if i < len(cl) and cl[i] is not None}


# ---------------------------------------------------------------- mock
class MockFetch:
    """Correlated random walks with a morning → afternoon rotation, deterministic per date."""

    def __init__(self, now: datetime, groups: dict):
        self.now, self.groups = now, groups

    def _day(self, sym: str, d: str) -> dict:
        rng = random.Random(f"{d}:{sym}")
        mk = random.Random(f"{d}:mkt")
        drift_am = rng.gauss(0, 0.004)
        drift_pm = -drift_am * rng.uniform(0.3, 1.6) + rng.gauss(0, 0.002)
        beta = 0.6 + rng.random() * 0.9
        vol = 0.00045 + rng.random() * 0.0006
        sparse = 0.0 if sym in FUT else 0.15 if sym in INDEXES or sym in self.groups["main"] else 0.6
        pc = 30 + rng.random() * 400
        px = pc * (1 + rng.gauss(0, 0.004))
        c, v, o = [None] * N_SLOTS, [0] * N_SLOTS, None
        last = self.now.hour * 60 + self.now.minute - 240 if self.now.date().isoformat() == d else N_SLOTS
        for k in range(min(N_SLOTS, last + 1)):
            m = mk.gauss(0, 0.0005)
            if k < OPEN_IDX:
                px *= 1 + beta * m * 0.4 + rng.gauss(0, vol * 0.4)
                if rng.random() < sparse:
                    continue
            else:
                if k == OPEN_IDX:
                    px *= 1 + rng.gauss(0, 0.002)
                    o = rnd(px)
                drift = (drift_am if k < 510 else drift_pm) / 180
                px *= 1 + beta * m + drift + rng.gauss(0, vol)
            c[k] = rnd(px)
            v[k] = int(rng.lognormvariate(8 if k >= OPEN_IDX else 5, 1))
        return {"c": c, "v": v, "o": o, "pc": rnd(pc)}

    def day(self, sym: str, d: str) -> dict:
        return self._day(sym, d)


# ---------------------------------------------------------------- assemble
def day_doc(d: str, rows: dict, groups: dict, names: dict, now: datetime) -> dict:
    last = -1
    for r in rows.values():
        for k in range(N_SLOTS - 1, -1, -1):
            if r["c"][k] is not None:
                last = max(last, k)
                break
    return {"date": d, "updated": now.isoformat(timespec="seconds"), "session": session_state(now, d),
            "start": "04:00", "step": 1, "n": N_SLOTS, "open_idx": OPEN_IDX, "last_idx": last,
            "names": names, "groups": groups, "tickers": rows}


def write(path: Path, doc: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, separators=(",", ":")), "utf-8")
    tmp.replace(path)


def run_live(out: Path, mock: bool, now: datetime) -> None:
    groups, names = universe()
    tickers, today = all_tickers(groups), now.date().isoformat()
    rows, errors = {}, []
    if mock:
        f = MockFetch(now, groups)
        rows = {t: f.day(t, today) for t in tickers}
    else:
        f = Fetch()

        def one(t):
            try:
                if t in FUT:
                    days, meta = f.minutes(ysym(t), {"range": "5d"})
                    d = days.get(today)
                    if not d:
                        return t, None
                    d["pc"] = rnd(last_close_before(days, today) or meta.get("chartPreviousClose"))
                    return t, d
                days, meta = f.minutes(t, {"range": "1d"})
                d = days.get(today)
                if not d:
                    return t, None
                d["pc"] = rnd(meta.get("chartPreviousClose") or meta.get("previousClose"))
                return t, d
            except Exception as e:  # noqa: BLE001
                errors.append(f"{t}: {e}")
                return t, None

        with ThreadPoolExecutor(8) as ex:
            for t, d in ex.map(one, tickers):
                if d:
                    rows[t] = d
    if not rows:
        raise SystemExit(f"no intraday data for {today} ({len(errors)} errors)")
    doc = day_doc(today, rows, groups, names, now)
    doc["errors"] = errors[:20]
    write(out, doc)
    log(f"wrote {out} {today} tickers={len(rows)} last_idx={doc['last_idx']} errors={len(errors)}")


def trading_days(now: datetime, days: int) -> list[str]:
    out, d = [], now.date()
    complete_today = now.hour * 60 + now.minute >= 16 * 60 + 5
    if not complete_today:
        d -= timedelta(days=1)
    while len(out) < 40 and (now.date() - d).days <= days:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d -= timedelta(days=1)
    return out


def run_archive(folder: Path, days: int, mock: bool, now: datetime, force: bool) -> None:
    groups, names = universe()
    tickers = all_tickers(groups)
    days = max(1, min(days, 29))
    wanted = [d for d in trading_days(now, days) if force or not (folder / f"{d}.json").exists()]
    if not wanted:
        log("archive up to date")
    else:
        per_day: dict[str, dict] = {d: {} for d in wanted}
        if mock:
            for d in wanted:
                f = MockFetch(now, groups)
                per_day[d] = {t: f.day(t, d) for t in tickers}
        else:
            f = Fetch()
            first = datetime.combine(date.fromisoformat(min(wanted)), dtime(0, 0), NY)
            end = now
            chunks = []
            a = first
            while a < end:
                b = min(a + timedelta(days=7), end)
                chunks.append((int(a.timestamp()), int(b.timestamp())))
                a = b

            def one(t):
                got: dict[str, dict] = {}
                try:
                    ch = chunks
                    if t in FUT:   # one extra week so the first wanted day has a previous session
                        p0 = int((first - timedelta(days=6)).timestamp())
                        ch = [(p0, chunks[0][0])] + chunks
                    for p1, p2 in ch:
                        days_, _ = f.minutes(ysym(t), {"period1": p1, "period2": p2})
                        got.update(days_)
                    if t in FUT:
                        for d, row in got.items():
                            row["pc"] = rnd(last_close_before(got, d))
                        return t, got
                    closes = f.closes(t)
                except Exception as e:  # noqa: BLE001
                    log(f"  ! {t}: {e}")
                    return t, {}
                prev_dates = sorted(closes)
                for d, row in got.items():
                    before = [x for x in prev_dates if x < d]
                    row["pc"] = rnd(closes[before[-1]]) if before else None
                return t, got

            with ThreadPoolExecutor(6) as ex:
                for t, got in ex.map(one, tickers):
                    for d in wanted:
                        if d in got:
                            per_day[d][t] = got[d]
        for d, rows in per_day.items():
            if len(rows) < len(tickers) * 0.5:   # holiday or failed fetch
                log(f"skip {d}: {len(rows)} tickers")
                continue
            write(folder / f"{d}.json", day_doc(d, rows, groups, names, now))
            log(f"wrote {folder / (d + '.json')} tickers={len(rows)}")
    # retention + index
    cutoff = (now.date() - timedelta(days=KEEP_DAYS)).isoformat()
    dates = []
    for p in folder.glob("????-??-??.json"):
        if p.stem < cutoff:
            p.unlink()
        else:
            dates.append(p.stem)
    write(folder / "index.json", {"updated": now.isoformat(timespec="seconds"), "dates": sorted(dates, reverse=True)})
    log(f"index: {len(dates)} sessions")
    write_summary(folder, sorted(dates, reverse=True), now)


SUM_STEP = 15                # summary.json: one close per 15 minutes of the regular session
SUM_N = (N_SLOTS - OPEN_IDX) // SUM_STEP


def summarize(doc: dict) -> dict:
    """{ticker: [prev close, 09:30 open, last pre-market close, 26 closes at the end of each 15-min bucket]}"""
    out = {}
    for t, r in doc["tickers"].items():
        f, p = [], None
        for c in r["c"]:
            p = c if c is not None else p
            f.append(p)
        out[t] = [r.get("pc"), r.get("o"), f[OPEN_IDX - 1]] + \
                 [f[OPEN_IDX + SUM_STEP * j + SUM_STEP - 1] for j in range(SUM_N)]
    return out


def write_summary(folder: Path, dates: list[str], now: datetime) -> None:
    """Compact multi-session file for the "Lịch sử nhiều phiên" panel (avoids loading every day file)."""
    days = {}
    for d in dates:
        try:
            days[d] = {"t": summarize(json.loads((folder / f"{d}.json").read_text("utf-8")))}
        except Exception as e:  # noqa: BLE001
            log(f"  ! summary {d}: {e}")
    write(folder / "summary.json", {"updated": now.isoformat(timespec="seconds"), "step": SUM_STEP,
                                    "n": SUM_N, "dates": list(days), "days": days})
    log(f"summary: {len(days)} sessions")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", help="write today's session to this file")
    ap.add_argument("--archive", help="write completed sessions into this folder")
    ap.add_argument("--days", type=int, default=7, help="archive look-back in calendar days (max 29)")
    ap.add_argument("--force", action="store_true", help="rebuild archive days that already exist")
    ap.add_argument("--mock", action="store_true", help="synthetic data, no network")
    ap.add_argument("--now", help="override New York time, e.g. 2026-12-01T11:20")
    a = ap.parse_args()
    now = datetime.fromisoformat(a.now).replace(tzinfo=NY) if a.now else datetime.now(NY)
    if not (a.live or a.archive):
        ap.error("use --live OUT.json and/or --archive DIR")
    if a.archive:
        run_archive(Path(a.archive), a.days, a.mock, now, a.force)
    if a.live:
        run_live(Path(a.live), a.mock, now)


if __name__ == "__main__":
    main()
