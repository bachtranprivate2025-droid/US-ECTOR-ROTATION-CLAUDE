#!/usr/bin/env python3
"""Keep data/rotation.json fresh during US trading hours.

GitHub's cron is best-effort (runs are often delayed 30–60+ minutes or dropped), so instead of
relying on a 5-minute schedule this job stays alive for up to ~5h40m and force-pushes the data as a
single commit to the `live-data` branch: intraday-live.json every minute (INTRA_EVERY, aligned a few
seconds after each 1-minute bar closes) and rotation.json every FULL_EVERY seconds (built in parallel;
a build still running after FULL_WAIT seconds is picked up at the next tick, so it never delays the
minute bars). The page reads
that file from raw.githubusercontent.com. The same commit carries intraday-live.json (1-minute bars of
today's session for intraday.html, scripts/build_intraday.py). When the session ends the job triggers
the "Intraday archive" workflow, which stores the finished day on the `intraday-data` branch. Before its time budget runs out the job re-dispatches
itself if the session is still open, so one start covers the whole day.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
INTRA_EVERY = 60               # intraday-live.json cadence (seconds)
FULL_EVERY = 60                # rotation.json cadence (seconds); a slower build simply skips ticks
FULL_WAIT = 45                 # seconds into a tick to wait for the daily build before publishing
TICK_OFFSET = 6                # seconds after the minute: Yahoo has closed the previous 1-minute bar
BIAS_EVERY = 55                # bias.json cadence (seconds): started every tick, slow history is cached
XA_EVERY = 120                 # cross_asset.json cadence (seconds), built in the background
BUDGET = 5 * 3600 + 40 * 60    # stay below the 6 h job limit
OPEN, CLOSE = dtime(4, 0), dtime(16, 15)   # pre-market start → shortly after the close
BRANCH = "live-data"


def in_session(now: datetime) -> bool:
    return now.weekday() < 5 and OPEN <= now.time() <= CLOSE


def run(cmd: list[str], cwd: str | None = None, timeout: int = 600) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=cwd, timeout=timeout, text=True, capture_output=True)


def publish(files: dict[str, str]) -> None:
    repo, token = os.environ["GITHUB_REPOSITORY"], os.environ["GH_TOKEN"]
    d = tempfile.mkdtemp()
    try:
        for name, path in files.items():
            shutil.copy(path, os.path.join(d, name))
        url = f"https://x-access-token:{token}@github.com/{repo}.git"
        for cmd in (["git", "init", "-q", "-b", BRANCH],
                    ["git", "add", *files],
                    ["git", "-c", "user.name=github-actions", "-c", "user.email=actions@github.com",
                     "commit", "-qm", f"live data {datetime.now(NY):%Y-%m-%d %H:%M} ET"],
                    ["git", "push", "-q", "--force", url, f"HEAD:{BRANCH}"]):
            r = run(cmd, cwd=d, timeout=120)
            if r.returncode:
                raise RuntimeError(f"{cmd[1]} failed: {r.stderr.replace(token, '***')[-300:]}")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def next_open(now: datetime) -> datetime:
    d = now.replace(hour=OPEN.hour, minute=OPEN.minute, second=0, microsecond=0)
    if d <= now:
        d += timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d


def relay() -> None:
    r = run(["gh", "workflow", "run", "live.yml", "--ref", os.environ.get("GITHUB_REF_NAME", "main")], timeout=60)
    print("re-dispatched live loop:", r.returncode, r.stderr.strip()[-200:], flush=True)


def main() -> int:
    start = time.time()
    out = os.path.join(tempfile.gettempdir(), "live", "rotation.json")
    intra = os.path.join(tempfile.gettempdir(), "live", "intraday-live.json")
    xa = os.path.join(tempfile.gettempdir(), "live", "cross_asset.json")
    xa_proc, xa_t0 = None, 0.0
    bias = os.path.join(tempfile.gettempdir(), "live", "bias.json")
    bias_proc, bias_t0 = None, 0.0
    builds = fails = 0
    archived = False
    full, full_t0, last_full, full_log, last_dur = None, 0.0, 0.0, None, 0.0
    os.makedirs(os.path.dirname(out), exist_ok=True)
    while time.time() - start < BUDGET:
        now = datetime.now(NY)
        if not in_session(now):
            # GitHub's cron is unreliable (runs fire hours late or not at all), so the loop relays
            # itself: wait for the next session if it opens within this job's budget, otherwise sleep
            # out the budget and dispatch a fresh run that keeps waiting. One runner is always ready.
            if builds and not archived and now.weekday() < 5 and now.time() > CLOSE:
                r = run(["gh", "workflow", "run", "intraday-archive.yml", "--ref",
                         os.environ.get("GITHUB_REF_NAME", "main")], timeout=60)
                print("dispatched intraday archive:", r.returncode, r.stderr.strip()[-200:], flush=True)
                archived = True
            wait = (next_open(now) - now).total_seconds()
            remaining = BUDGET - (time.time() - start)
            if wait < remaining - 600:
                print(f"waiting {wait / 60:.0f} min for the session to open", flush=True)
                time.sleep(wait + 5)
                continue
            print(f"next session in {wait / 3600:.1f} h, relaying after {remaining / 3600:.1f} h", flush=True)
            time.sleep(max(0, remaining - 300))
            relay()
            return 0
        t0 = time.time()
        # full daily build runs in the background on its own cadence
        if full is None and t0 - last_full >= FULL_EVERY - 20:
            full_log = open(out + ".log", "w")  # a file, not a pipe: a full pipe would block the build
            full = subprocess.Popen([sys.executable, "scripts/build_data.py", "--out", out + ".tmp"],
                                    text=True, stdout=subprocess.DEVNULL, stderr=full_log)
            full_t0 = last_full = t0
        # cross-asset tracker (commodity / crypto / world ETFs): own cadence, never blocks the tick
        if xa_proc is not None and xa_proc.poll() is not None:
            if xa_proc.returncode == 0 and os.path.exists(xa + ".tmp"):
                os.replace(xa + ".tmp", xa)
            else:
                print("cross-asset build failed", flush=True)
            xa_proc = None
        elif xa_proc is not None and t0 - xa_t0 > 600:
            xa_proc.kill(); xa_proc = None
            print("cross-asset build timed out", flush=True)
        if xa_proc is None and t0 - xa_t0 >= XA_EVERY:
            xa_proc = subprocess.Popen([sys.executable, "scripts/build_cross_asset.py", "--out", xa + ".tmp"],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            xa_t0 = t0
        # daily bias (daily-bias.html): started here, picked up below or at the next tick, never blocks
        def collect_bias(wait: float = 0.0) -> bool:
            nonlocal bias_proc
            if bias_proc is None:
                return False
            try:
                if wait:
                    bias_proc.wait(timeout=wait)
            except subprocess.TimeoutExpired:
                pass
            if bias_proc.poll() is None:
                if time.time() - bias_t0 > 300:
                    bias_proc.kill(); bias_proc = None
                    print("bias build timed out", flush=True)
                return False
            ok = bias_proc.returncode == 0 and os.path.exists(bias + ".tmp")
            if ok:
                os.replace(bias + ".tmp", bias)
            else:
                print("bias build failed", flush=True)
            bias_proc = None
            return ok

        collect_bias()
        if bias_proc is None and t0 - bias_t0 >= BIAS_EVERY:
            bias_proc = subprocess.Popen([sys.executable, "scripts/build_bias.py", "--out", bias + ".tmp",
                                          "--cache", bias + ".cache"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            bias_t0 = t0
        fresh = False
        # intraday bars every minute; a failed build keeps the previous file
        try:
            r = run([sys.executable, "scripts/build_intraday.py", "--live", intra + ".tmp"], timeout=50)
            if r.returncode == 0 and os.path.exists(intra + ".tmp"):
                os.replace(intra + ".tmp", intra)
                fresh = True
            else:
                print("intraday build failed:", (r.stdout + r.stderr)[-300:], flush=True)
        except subprocess.TimeoutExpired:
            print("intraday build timed out", flush=True)
        def collect() -> bool:
            """Pick up a finished daily build; True if a new rotation.json is ready."""
            nonlocal full, fails
            if full is None:
                return False
            if full.poll() is None:
                if time.time() - full_t0 > 600:
                    full.kill(); full_log.close(); full = None
                    print("daily build timed out", flush=True)
                return False
            full_log.close()
            ok = full.returncode == 0 and os.path.exists(out + ".tmp")
            if ok:
                os.replace(out + ".tmp", out)
            else:
                fails += 1
                print(f"{datetime.now(NY):%H:%M:%S} ET daily build failed ({fails}): {open(out + '.log').read()[-400:]}", flush=True)
            full = None
            return ok

        def push() -> None:
            nonlocal builds, fails
            if not os.path.exists(out):   # never publish a commit without rotation.json
                return
            files = {k: v for k, v in (("rotation.json", out), ("intraday-live.json", intra), ("cross_asset.json", xa), ("bias.json", bias)) if os.path.exists(v)}
            try:
                publish(files)
                builds += 1
                if builds % 20 == 1:
                    print(f"{datetime.now(NY):%H:%M:%S} ET publish #{builds} ok ({time.time() - t0:.0f}s into tick, "
                          f"last daily build {last_dur:.0f}s)", flush=True)
            except Exception as ex:  # noqa: BLE001  keep looping; the previous files stay online
                fails += 1
                print(f"{datetime.now(NY):%H:%M:%S} ET publish failed ({fails}): {ex}", flush=True)

        if collect():
            last_dur = time.time() - full_t0; fresh = True
        collect_bias(4)                 # usually done while the minute bars were loading
        if fresh:
            push()                      # minute bars go out right away
        if full is not None:            # then wait (until FULL_WAIT s into the tick) for the daily build
            try:
                full.wait(timeout=max(0.0, FULL_WAIT - (time.time() - t0)))
            except subprocess.TimeoutExpired:
                pass
            if collect():
                last_dur = time.time() - full_t0
                push()
        # sleep to TICK_OFFSET seconds past the next minute
        now = datetime.now(NY)
        nxt = (now.replace(second=0, microsecond=0) + timedelta(minutes=1, seconds=TICK_OFFSET))
        time.sleep(max(5, (nxt - now).total_seconds()))
    relay()
    return 0


if __name__ == "__main__":
    sys.exit(main())
