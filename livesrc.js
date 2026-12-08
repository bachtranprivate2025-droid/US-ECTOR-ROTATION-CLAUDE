/* Shared live-data source for index.html and intraday.html.
 *
 * The live loop force-pushes rotation.json + intraday-live.json to the `live-data` branch every minute.
 * raw.githubusercontent.com caches the branch → commit lookup for ~5 minutes (a ?t= query does not help),
 * but a URL pinned to a commit SHA is always fresh. So: ask the GitHub API for the branch head SHA (one tiny
 * request), then read the files from raw by SHA. The unauthenticated API allows 60 requests/hour per IP, so
 * the SHA is shared between all open tabs of the site (localStorage) and calls are paced to stay inside the
 * quota. When the quota is spent the branch URL is used (may lag up to 5 minutes) until it resets.
 */
(function () {
  "use strict";
  const m = location.hostname.match(/^([^.]+)\.github\.io$/), repo = location.pathname.split("/").filter(Boolean)[0];
  const OWNER = m && m[1], REPO = repo, ON = !!(OWNER && REPO);
  const KEY = "rot.liveSha", QKEY = "rot.ghQuota", FRESH_MS = 40000;
  const ls = {
    get(k) { try { return JSON.parse(localStorage.getItem(k) || "null"); } catch (e) { return null; } },
    set(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch (e) { /* private mode */ } },
  };
  const quota = () => {
    const q = ls.get(QKEY) || { left: 60, reset: 0 };
    if (q.reset && Date.now() > q.reset) return { left: 60, reset: 0 };
    return q;
  };
  let last = { src: "", sha: "" };

  async function headSha(force) {
    const c = ls.get(KEY);
    if (!force && c && Date.now() - c.at < FRESH_MS) return c.sha;   // another tab fetched it just now
    const q = quota();
    if (q.left <= (force ? 0 : 2)) return null;
    const r = await fetch(`https://api.github.com/repos/${OWNER}/${REPO}/commits/live-data`, {
      cache: "no-store", headers: { Accept: "application/vnd.github.sha" } });
    const left = parseInt(r.headers.get("x-ratelimit-remaining"), 10), reset = parseInt(r.headers.get("x-ratelimit-reset"), 10);
    if (!isNaN(left)) ls.set(QKEY, { left, reset: isNaN(reset) ? 0 : reset * 1000 });
    if (!r.ok) { if (r.status === 403 || r.status === 429) ls.set(QKEY, { left: 0, reset: isNaN(reset) ? Date.now() + 3600e3 : reset * 1000 }); return null; }
    const sha = (await r.text()).trim();
    if (!/^[0-9a-f]{40}$/.test(sha)) return null;
    ls.set(KEY, { sha, at: Date.now() });
    return sha;
  }

  async function getJson(url, bust) {
    const r = await fetch(bust ? url + (url.includes("?") ? "&" : "?") + "t=" + Date.now() : url, { cache: bust ? "no-store" : "default" });
    if (!r.ok) throw new Error("HTTP " + r.status);
    return r.json();
  }

  /** Latest copy of a live-data file. force = user pressed "update now". */
  async function file(name, force) {
    if (!ON) throw new Error("not on github.io");
    let sha = null;
    try { sha = await headSha(force); } catch (e) { /* network / CORS: fall back */ }
    if (sha) {
      try { const j = await getJson(`https://raw.githubusercontent.com/${OWNER}/${REPO}/${sha}/${name}`, false); last = { src: "sha", sha }; return j; }
      catch (e) { /* fall back */ }
    }
    last = { src: "cdn", sha: "" };
    return getJson(`https://raw.githubusercontent.com/${OWNER}/${REPO}/live-data/${name}`, true);
  }

  /** ms to wait before the next automatic poll: ~:readySec past the next minute, slowed down if the quota is short. */
  function nextDelay(readySec) {
    const now = Date.now(), t = new Date(now); t.setSeconds(readySec, 0);
    let at = t.getTime() <= now + 5000 ? t.getTime() + 60000 : t.getTime();
    const q = quota();
    if (q.reset > now && q.left > 0) {
      const pace = (q.reset - now) / Math.max(1, q.left - 2);   // spread what is left until the reset
      if (pace > 60000) at = Math.max(at, now + pace);
    }
    return at - now + Math.random() * 1500;   // jitter so two tabs don't both call the API
  }

  window.LiveSrc = {
    on: ON, file, nextDelay, quota,
    get source() { return last.src; },
    resetLabel() { const q = quota(); return q.reset ? new Date(q.reset).toLocaleTimeString("vi-VN", { hour: "2-digit", minute: "2-digit" }) : ""; },
  };
})();
