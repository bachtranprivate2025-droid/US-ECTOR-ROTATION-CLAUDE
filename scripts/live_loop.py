#!/usr/bin/env python3
"""Keep data/rotation.json fresh during US trading hours.

GitHub's cron is best-effort (runs are often delayed 30–60+ minutes or dropped), so instead of
relying on a 5-minute schedule this job stays alive for up to ~5h40m, rebuilds the data every
INTERVAL seconds and force-pushes it as a single commit to the `live-data` branch. The page reads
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
INTERVAL = 120                 # seconds between builds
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
    builds = fails = 0
    archived = False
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
        try:
            # intraday bars build in parallel; a failed intraday build keeps the previous file
            ip = subprocess.Popen([sys.executable, "scripts/build_intraday.py", "--live", intra],
                                  text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            r = run([sys.executable, "scripts/build_data.py", "--out", out], timeout=600)
            try:
                iout, _ = ip.communicate(timeout=300)
                if ip.returncode:
                    print("intraday build failed:", (iout or "")[-300:], flush=True)
            except subprocess.TimeoutExpired:
                ip.kill()
                print("intraday build timed out", flush=True)
            if r.returncode:
                raise RuntimeError(r.stderr[-500:])
            files = {"rotation.json": out}
            if os.path.exists(intra):
                files["intraday-live.json"] = intra
            publish(files)
            builds += 1
            print(f"{datetime.now(NY):%H:%M:%S} ET build #{builds} ok in {time.time() - t0:.0f}s", flush=True)
        except Exception as ex:  # noqa: BLE001  keep looping; the previous file stays online
            fails += 1
            print(f"{datetime.now(NY):%H:%M:%S} ET build failed ({fails}): {ex}", flush=True)
        time.sleep(max(5, INTERVAL - (time.time() - t0)))
    relay()
    return 0


if __name__ == "__main__":
    sys.exit(main())
