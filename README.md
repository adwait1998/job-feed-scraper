# job-feed-scraper

Reads ~75 company job boards in full twice a day and commits the postings that are new since the last run to `data/new_jobs.json`. The scheduled Claude job scan reads that file, then scores the postings, tailors resumes and writes the Job Feed tracker.

Sources (all public JSON APIs, no browser): Greenhouse, Ashby, Lever, amazon.jobs, and Workday sites (NVIDIA, Salesforce, Adobe, Intel and others). Indeed, Hacker News, Google and Apple stay in the Claude run.

## Setup (about 2 minutes)

1. On GitHub, create a **public** repo named `job-feed-scraper` (no README).
2. Push these files:
   ```
   cd job-feed-scraper
   git init -b main && git add . && git commit -m "scraper"
   git remote add origin https://github.com/<you>/job-feed-scraper.git
   git push -u origin main
   ```
3. Go to **Actions → scrape-job-boards → Run workflow**, tick **bootstrap**, and run it. This marks everything already listed as seen. Only the last 3 days come out as new.
4. Open `data/run_report.json`. Any board under `failed` has a wrong slug or Workday URL. Fix it in `boards.yaml` and push.

After that it runs on its own at 05:17 and 16:17 Arizona time.

## Files

- `boards.yaml`: the boards to read. Add or remove slugs here.
- `data/new_jobs.json`: new postings from the latest run (id, key, company, title, location, url, posted, location_scope).
- `data/run_report.json`: counts per board and failures.
- `state/seen.json`: every id and company|title key already emitted.

## Filters (scraper.py)

- **Titles:** data engineer / data platform / data infrastructure / ingestion / lakehouse / ETL, plus software engineer roles with "data" in the title. Staff, principal, lead, manager, intern, analyst, scientist, BI and data-center roles are dropped.
- **Locations:** California, NYC metro, Seattle metro, Austin, US-remote (`location_scope: core`). Chicago and Texas are tagged `extended`.
- **Freshness:** posted within `--days` (default 3). Postings with no date are kept once.
