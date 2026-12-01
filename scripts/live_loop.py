#!/usr/bin/env python3
"""Keep data/rotation.json fresh during US trading hours.

GitHub's cron is best-effort (runs are often delayed 30–60+ minutes or dropped), so instead of
relying on a 5-minute schedule this job stays alive for up to ~5h40m, rebuilds the data every
INTERVAL seconds and force-pushes it as a single commit to the `live-data` branch. The page reads
that file from raw.githubusercontent.com. Before its time budget runs out the job re-dispatches
itself if the session is still open, so one start covers the whole day.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, time as dtime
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


def publish(path: str) -> None:
    repo, token = os.environ["GITHUB_REPOSITORY"], os.environ["GH_TOKEN"]
    d = tempfile.mkdtemp()
    try:
        shutil.copy(path, os.path.join(d, "rotation.json"))
        url = f"https://x-access-token:{token}@github.com/{repo}.git"
        for cmd in (["git", "init", "-q", "-b", BRANCH],
                    ["git", "add", "rotation.json"],
                    ["git", "-c", "user.name=github-actions", "-c", "user.email=actions@github.com",
                     "commit", "-qm", f"live data {datetime.now(NY):%Y-%m-%d %H:%M} ET"],
                    ["git", "push", "-q", "--force", url, f"HEAD:{BRANCH}"]):
            r = run(cmd, cwd=d, timeout=120)
            if r.returncode:
                raise RuntimeError(f"{cmd[1]} failed: {r.stderr.replace(token, '***')[-300:]}")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def main() -> int:
    start = time.time()
    out = os.path.join(tempfile.gettempdir(), "live", "rotation.json")
    builds = fails = 0
    while time.time() - start < BUDGET:
        now = datetime.now(NY)
        if not in_session(now):
            # GitHub often fires the schedule early/late: if today's session has not started yet,
            # wait for it instead of exiting (otherwise nothing runs until the next cron fires).
            open_at = now.replace(hour=OPEN.hour, minute=OPEN.minute, second=0, microsecond=0)
            wait = (open_at - now).total_seconds()
            if now.weekday() < 5 and 0 < wait < BUDGET - (time.time() - start) - 600:
                print(f"waiting {wait / 60:.0f} min for the session to open", flush=True)
                time.sleep(wait + 5)
                continue
            print("outside session, stopping", flush=True)
            return 0
        t0 = time.time()
        try:
            r = run([sys.executable, "scripts/build_data.py", "--out", out], timeout=600)
            if r.returncode:
                raise RuntimeError(r.stderr[-500:])
            publish(out)
            builds += 1
            print(f"{datetime.now(NY):%H:%M:%S} ET build #{builds} ok in {time.time() - t0:.0f}s", flush=True)
        except Exception as ex:  # noqa: BLE001  keep looping; the previous file stays online
            fails += 1
            print(f"{datetime.now(NY):%H:%M:%S} ET build failed ({fails}): {ex}", flush=True)
        time.sleep(max(5, INTERVAL - (time.time() - t0)))
    if in_session(datetime.now(NY)):
        r = run(["gh", "workflow", "run", "live.yml", "--ref", os.environ.get("GITHUB_REF_NAME", "main")], timeout=60)
        print("re-dispatched live loop:", r.returncode, r.stderr.strip()[-200:], flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
