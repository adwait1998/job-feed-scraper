#!/usr/bin/env python3
"""Daily job-board scraper for the Job Feed.

Reads every board in boards.yaml in full (public JSON APIs, no browser), keeps
data-engineering titles in allowed US locations posted in the last N days,
drops anything already in state/seen.json, and writes:

  data/new_jobs.json      postings first seen in the last 24 hours (rolling window; what Claude scores).
                          'new_this_run' says how many were new in this run. Each job has first_seen.
  data/run_report.json    per-board counts and failures
  state/seen.json         every posting id ever emitted (so nothing repeats)

Usage:
  python scraper.py                 # normal run
  python scraper.py --bootstrap     # first run: mark everything seen, emit only fresh ones
  python scraper.py --days 3        # freshness window (default 3)
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
import json
import re
import sys
import time
from pathlib import Path

import requests
import yaml

ROOT = Path(__file__).resolve().parent
UA = {"User-Agent": "job-feed-scraper/1.0 (personal job search; contact via repo)"}
TIMEOUT = 30
TODAY = dt.datetime.now(dt.timezone.utc).date()
RECENT_HOURS = 24

# ---------------------------------------------------------------- filters ----

TITLE_INCLUDE = re.compile(
    r"data engineer|data platform|data infrastructure|data infra\b|data ingestion|"
    r"lakehouse|etl|data pipeline|analytics engineer|"
    r"software (development )?engineer.*\bdata\b|\bdata\b.*software (development )?engineer|"
    r"\bsde\b.*\bdata\b|engineer.*\b(batch|streaming) infra",
    re.I,
)
TITLE_EXCLUDE = re.compile(
    r"\b(staff|principal|lead|manager|director|head|vp|vice president|distinguished|"
    r"intern|internship|new grad|graduate|apprentice|co-op|"
    r"analyst|scientist|business intel\w*|bi engineer|data center|datacenter|"
    r"sales|solutions engineer|support engineer|recruit\w*)\b",
    re.I,
)
# Allowed locations. "core" = every source; "extended" = only target-company boards
# (the Claude prompt applies that rule; we just tag it).
LOC_CORE = re.compile(
    r"california|\bca\b|san francisco|bay area|sunnyvale|mountain view|palo alto|cupertino|"
    r"san jose|santa clara|menlo park|redwood city|san mateo|foster city|oakland|berkeley|"
    r"los angeles|santa monica|culver city|irvine|san diego|glendale|burbank|hawthorne|"
    r"new york|nyc|brooklyn|jersey city|hoboken|"
    r"seattle|bellevue|redmond|kirkland|"
    r"austin|round rock|"
    r"remote|anywhere|united states$|^us$|^usa$",
    re.I,
)
LOC_EXTENDED = re.compile(
    r"chicago|illinois|\bil\b|dallas|fort worth|plano|irving|frisco|houston|san antonio|texas|\btx\b",
    re.I,
)
NON_US = re.compile(
    r"canada|toronto|vancouver|london|united kingdom|\buk\b|ireland|dublin|germany|berlin|"
    r"india|bangalore|bengaluru|hyderabad|poland|spain|brazil|mexico|singapore|japan|"
    r"australia|netherlands|amsterdam|france|paris|israel|emea|apac|latam",
    re.I,
)


def title_ok(title: str) -> bool:
    return bool(TITLE_INCLUDE.search(title)) and not TITLE_EXCLUDE.search(title)


def location_tag(loc: str) -> str | None:
    """'core', 'extended', or None (drop)."""
    loc = (loc or "").strip()
    if not loc:
        return "core"  # unknown: let Claude decide
    us_remote = re.search(r"remote", loc, re.I) and re.search(r"\b(us|usa|united states|america)\b", loc, re.I)
    if NON_US.search(loc) and not us_remote and not LOC_CORE.search(loc.replace("Remote", "")):
        return None
    if LOC_CORE.search(loc):
        return "core"
    if LOC_EXTENDED.search(loc):
        return "extended"
    return None


def slug(s: str, n: int = 120) -> str:
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", s.lower())).strip("-")[:n]


def norm_key(company: str, title: str) -> str:
    f = lambda s: re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", s.lower())).strip()
    return f"{f(company)}|{f(title)}"


def parse_date(v) -> dt.date | None:
    if v in (None, ""):
        return None
    if isinstance(v, (int, float)):  # epoch ms
        return dt.datetime.fromtimestamp(v / 1000, dt.timezone.utc).date()
    s = str(v).strip()
    for fmt in ("%B %d, %Y", "%b %d, %Y"):
        try:
            return dt.datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    try:
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).date()
    except ValueError:
        return None


def workday_posted(s: str) -> dt.date | None:
    """'Posted Today' / 'Posted Yesterday' / 'Posted 3 Days Ago' / 'Posted 30+ Days Ago'."""
    s = (s or "").lower()
    if "today" in s:
        return TODAY
    if "yesterday" in s:
        return TODAY - dt.timedelta(days=1)
    m = re.search(r"(\d+)\+?\s*days?", s)
    if m:
        return TODAY - dt.timedelta(days=int(m.group(1)) + (1 if "+" in s else 0))
    return None


def job(id_, company, title, location, url, source, posted: dt.date | None, board, **extra):
    key_company = extra.pop("key_company", company)
    return {
        "id": id_, "key": norm_key(key_company, title), "company": company, "title": title,
        "location": location, "url": url, "source": source,
        "posted": posted.isoformat() if posted else "", "board": board, **extra,
    }

# ---------------------------------------------------------------- fetchers ---

S = requests.Session()
S.headers.update(UA)


def get_json(url, **kw):
    for attempt in range(3):
        r = S.get(url, timeout=TIMEOUT, **kw)
        if r.status_code == 429 or r.status_code >= 500:
            time.sleep(2 * (attempt + 1))
            continue
        r.raise_for_status()
        return r.json()
    r.raise_for_status()


def fetch_greenhouse(slug_: str):
    data = get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug_}/jobs")
    company = data.get("meta", {}).get("name") if isinstance(data.get("meta"), dict) else None
    out = []
    for j in data.get("jobs", []):
        posted = parse_date(j.get("first_published") or j.get("updated_at"))
        out.append(job(f"gh-{slug_}-{j['id']}", j.get("company_name") or company or slug_, j["title"],
                       (j.get("location") or {}).get("name", ""), j.get("absolute_url", ""),
                       "Greenhouse", posted, f"gh:{slug_}",
                       date_is_first_published=bool(j.get("first_published"))))
    return out


def fetch_ashby(org: str):
    data = get_json(f"https://api.ashbyhq.com/posting-api/job-board/{org}")
    out = []
    for j in data.get("jobs", []):
        if j.get("isListed") is False:
            continue
        loc = j.get("location", "")
        if j.get("isRemote") and "remote" not in loc.lower():
            loc = f"{loc} (Remote)".strip()
        out.append(job(f"ashby-{org}-{j['id']}", org, j["title"], loc,
                       j.get("jobUrl", ""), "Ashby", parse_date(j.get("publishedAt")), f"ashby:{org}",
                       employment=j.get("employmentType", "")))
    return out


def fetch_lever(org: str):
    out, skip = [], 0
    while True:
        page = get_json(f"https://api.lever.co/v0/postings/{org}", params={"mode": "json", "limit": 100, "skip": skip})
        for j in page:
            cat = j.get("categories") or {}
            out.append(job(f"lever-{org}-{j['id']}", org, j["text"], cat.get("location", ""),
                           j.get("hostedUrl", ""), "Lever", parse_date(j.get("createdAt")), f"lever:{org}",
                           employment=cat.get("commitment", "")))
        if len(page) < 100:
            return out
        skip += 100


def fetch_amazon(query: str, days: int):
    out, offset = [], 0
    while offset < 500:
        data = get_json("https://www.amazon.jobs/en/search.json", params={
            "base_query": query, "country": "USA", "sort": "recent",
            "result_limit": 100, "offset": offset})
        jobs = data.get("jobs", [])
        oldest = None
        for j in jobs:
            posted = parse_date(j.get("posted_date"))
            oldest = posted if oldest is None or (posted and posted < oldest) else oldest
            loc = j.get("normalized_location") or ", ".join(x for x in (j.get("city"), j.get("state")) if x)
            out.append(job(f"amazon-{j['id_icims']}", "Amazon", j["title"], loc,
                           "https://www.amazon.jobs" + j.get("job_path", ""), "Web", posted, f"amazon:{query}",
                           key_company="amazon com"))
        if len(jobs) < 100 or (oldest and (TODAY - oldest).days > days):
            return out
        offset += 100
    return out


def fetch_workday(site: dict, query: str, days: int):
    host, tenant, name = site["host"], site["tenant"], site["site"]
    url = f"https://{host}/wday/cxs/{tenant}/{name}/jobs"
    out, offset = [], 0
    while offset < 200:
        r = S.post(url, json={"appliedFacets": {}, "limit": 20, "offset": offset, "searchText": query},
                   headers={"Accept": "application/json", "Content-Type": "application/json"}, timeout=TIMEOUT)
        r.raise_for_status()
        posts = r.json().get("jobPostings", [])
        stale = 0
        for p in posts:
            posted = workday_posted(p.get("postedOn", ""))
            if posted and (TODAY - posted).days > days:
                stale += 1
            req = (p.get("bulletFields") or [""])[0]
            out.append(job(f"workday-{tenant}-{slug(req or p['externalPath'])}", site["company"], p["title"],
                           p.get("locationsText", ""), f"https://{host}/{name}{p['externalPath']}",
                           "Web", posted, f"workday:{tenant}"))
        # Workday sorts by relevance, not date, so read a few pages; stop when a page is all stale
        if len(posts) < 20 or stale == len(posts):
            return out
        offset += 20
    return out

# ---------------------------------------------------------------- main -------


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=3)
    ap.add_argument("--bootstrap", action="store_true")
    ap.add_argument("--skip-workday", action="store_true",
                    help="skip the Workday sites this run (they rate-limit hard when polled every 30 min)")
    ap.add_argument("--config", default=str(ROOT / "boards.yaml"))
    args = ap.parse_args(argv)

    cfg = yaml.safe_load(open(args.config))
    tasks = []
    for s in cfg.get("greenhouse", []):
        tasks.append((f"gh:{s}", fetch_greenhouse, (s,)))
    for o in cfg.get("ashby", []):
        tasks.append((f"ashby:{o}", fetch_ashby, (o,)))
    for o in cfg.get("lever", []):
        tasks.append((f"lever:{o}", fetch_lever, (o,)))
    for q in (cfg.get("amazon") or {}).get("queries", []):
        tasks.append((f"amazon:{q}", fetch_amazon, (q, args.days)))
    wd = {} if args.skip_workday else (cfg.get("workday") or {})
    for site in wd.get("sites", []):
        for q in wd.get("queries", []):
            tasks.append((f"workday:{site['tenant']}:{q}", fetch_workday, (site, q, args.days)))

    report = {"ran_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "boards": {}, "failed": {}}
    raw = []
    with cf.ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(fn, *a): name for name, fn, a in tasks}
        for f in cf.as_completed(futs):
            name = futs[f]
            try:
                rows = f.result()
                raw.extend(rows)
                report["boards"][name] = len(rows)
            except Exception as e:  # one bad board never kills the run
                report["failed"][name] = f"{type(e).__name__}: {str(e)[:160]}"

    seen_path = ROOT / "state" / "seen.json"
    seen = json.loads(seen_path.read_text()) if seen_path.exists() else {"ids": [], "keys": []}
    seen_ids, seen_keys = set(seen["ids"]), set(seen["keys"])

    new, by_key = [], {}
    counts = {"total": len(raw), "title_ok": 0, "location_ok": 0, "fresh": 0, "new": 0}
    for j in raw:
        if not title_ok(j["title"]):
            continue
        counts["title_ok"] += 1
        tag = location_tag(j["location"])
        if not tag:
            continue
        counts["location_ok"] += 1
        j["location_scope"] = tag
        posted = parse_date(j["posted"]) if j["posted"] else None
        fresh = posted is None or (TODAY - posted).days <= args.days
        if not fresh:
            continue
        counts["fresh"] += 1
        key = j["key"]
        if j["id"] in seen_ids or key in seen_keys:
            continue
        if key in by_key:  # same role listed in several cities: keep one, remember the others
            by_key[key].setdefault("also_ids", []).append(j["id"])
            continue
        by_key[key] = j
        new.append(j)
    counts["new"] = len(new)

    # Mark as seen. On bootstrap, mark *everything* that passed title+location so day 2 is clean.
    for j in raw if args.bootstrap else new:
        seen_ids.add(j["id"])
        for x in j.get("also_ids", []):
            seen_ids.add(x)
        if args.bootstrap and title_ok(j["title"]):
            seen_keys.add(j["key"])
    for j in new:
        seen_keys.add(j["key"])

    new.sort(key=lambda j: (j["posted"] or "9999"), reverse=True)
    report["counts"] = counts
    (ROOT / "data").mkdir(exist_ok=True)
    (ROOT / "state").mkdir(exist_ok=True)
    # Rolling window: keep every posting first seen in the last RECENT_HOURS so a consumer that
    # only looks every few hours still sees them. Consumers dedupe on id/key.
    for j in new:
        j["first_seen"] = report["ran_at"]
    recent_path = ROOT / "state" / "recent.json"
    try:
        prev = json.loads(recent_path.read_text()) if recent_path.exists() else []
    except ValueError:
        prev = []
    now = dt.datetime.fromisoformat(report["ran_at"])
    cutoff = now - dt.timedelta(hours=RECENT_HOURS)
    new_ids = {j["id"] for j in new}
    keep = []
    for j in prev:
        try:
            if j["id"] not in new_ids and dt.datetime.fromisoformat(j["first_seen"]) >= cutoff:
                keep.append(j)
        except (KeyError, ValueError):
            continue
    recent = new + keep
    recent_path.write_text(json.dumps(recent))
    (ROOT / "data" / "new_jobs.json").write_text(json.dumps(
        {"generated_at": report["ran_at"], "days": args.days, "count": len(recent),
         "new_this_run": len(new), "jobs": recent}, indent=1))
    (ROOT / "data" / "run_report.json").write_text(json.dumps(report, indent=1, sort_keys=True))
    seen_path.write_text(json.dumps({"ids": sorted(seen_ids), "keys": sorted(seen_keys)}))
    print(json.dumps({"counts": counts, "failed": list(report["failed"])}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
