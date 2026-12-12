"""Offline tests: mock each board API and check parsing, filters, dedupe and state."""
import datetime as dt
import json

import pytest

import scraper as sc

T = sc.TODAY
iso = lambda d: f"{(T - dt.timedelta(days=d)).isoformat()}T10:00:00-05:00"


@pytest.mark.parametrize("title,ok", [
    ("Data Engineer II", True),
    ("Senior Data Engineer", True),
    ("Software Engineer, Data Platform", True),
    ("Senior Software Engineer II - Data Infrastructure, Data Governance and Foundations Team", True),
    ("Senior Software Engineer, Backend (Batch Infra)", True),
    ("Software Development Engineer, Measurement, Ad Tech, and Data Science", True),
    ("Staff Data Engineer", False),
    ("Lead Data Engineer", False),
    ("Data Scientist", False),
    ("Business Intel Engineer III", False),
    ("System Development Engineer, Data Center Availability Team", False),
    ("Data Engineer Intern", False),
    ("Product Manager, Data Platform", False),
    ("Frontend Engineer", False),
])
def test_title(title, ok):
    assert sc.title_ok(title) is ok


@pytest.mark.parametrize("loc,tag", [
    ("San Francisco, CA", "core"), ("Remote - US", "core"), ("United States - Remote", "core"),
    ("Bellevue, WA", "core"), ("New York, NY", "core"), ("Austin, TX", "core"),
    ("Chicago, IL", "extended"), ("Plano, TX", "extended"),
    ("Remote - Canada", None), ("London, UK", None), ("Denver, CO", None), ("Bengaluru, India", None),
])
def test_location(loc, tag):
    assert sc.location_tag(loc) == tag


def test_workday_posted():
    assert sc.workday_posted("Posted Today") == T
    assert sc.workday_posted("Posted Yesterday") == T - dt.timedelta(days=1)
    assert sc.workday_posted("Posted 3 Days Ago") == T - dt.timedelta(days=3)
    assert (T - sc.workday_posted("Posted 30+ Days Ago")).days == 31


class FakeResp:
    def __init__(self, data, status=200):
        self._d, self.status_code = data, status
    def json(self):
        return self._d
    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


GH = {"jobs": [
    {"id": 1, "title": "Data Engineer", "first_published": iso(1), "updated_at": iso(1),
     "location": {"name": "Remote - US"}, "absolute_url": "https://x/1", "company_name": "Acme"},
    {"id": 2, "title": "Data Engineer", "first_published": iso(1), "updated_at": iso(1),
     "location": {"name": "Remote - Canada"}, "absolute_url": "https://x/2", "company_name": "Acme"},
    {"id": 3, "title": "Senior Data Engineer", "first_published": iso(40), "updated_at": iso(0),
     "location": {"name": "New York, NY"}, "absolute_url": "https://x/3", "company_name": "Acme"},
    {"id": 4, "title": "Account Executive", "first_published": iso(0), "updated_at": iso(0),
     "location": {"name": "New York, NY"}, "absolute_url": "https://x/4", "company_name": "Acme"},
]}
ASHBY = {"jobs": [
    {"id": "abc", "title": "Software Engineer, Data", "location": "San Francisco", "isRemote": False,
     "publishedAt": iso(0), "jobUrl": "https://jobs.ashbyhq.com/acme/abc", "employmentType": "FullTime"},
]}
LEVER = [{"id": "lv1", "text": "Data Platform Engineer", "createdAt": int(
    dt.datetime.combine(T, dt.time()).timestamp() * 1000), "hostedUrl": "https://jobs.lever.co/x/lv1",
    "categories": {"location": "New York, NY", "commitment": "Full-time"}}]
AMZ = {"jobs": [
    {"title": "Data Engineer II", "id_icims": "10621166", "job_path": "/en/jobs/10621166/data-engineer-ii",
     "posted_date": (T - dt.timedelta(days=1)).strftime("%B %-d, %Y"), "normalized_location": "Bellevue, WA, USA"},
    {"title": "Data Engineer II", "id_icims": "10621167", "job_path": "/en/jobs/10621167/data-engineer-ii",
     "posted_date": (T - dt.timedelta(days=1)).strftime("%B %-d, %Y"), "normalized_location": "Austin, TX, USA"},
]}
WD = {"total": 1, "jobPostings": [
    {"title": "Data Platform Engineer", "externalPath": "/job/US-CA-Santa-Clara/Data-Platform-Engineer_JR123",
     "locationsText": "US, CA, Santa Clara", "postedOn": "Posted 2 Days Ago", "bulletFields": ["JR123"]}]}

CFG = """
greenhouse: [acme, broken]
ashby: [acme]
lever: [acme]
amazon: {queries: [data engineer]}
workday: {queries: [data engineer], sites: [{company: NVIDIA, host: nvidia.wd5.myworkdayjobs.com, tenant: nvidia, site: Ext}]}
"""


@pytest.fixture
def env(tmp_path, monkeypatch):
    (tmp_path / "boards.yaml").write_text(CFG)
    monkeypatch.setattr(sc, "ROOT", tmp_path)

    def fake_get(url, **kw):
        if "boards/broken" in url:
            return FakeResp({}, 404)
        if "greenhouse" in url:
            return FakeResp(GH)
        if "ashbyhq" in url:
            return FakeResp(ASHBY)
        if "lever" in url:
            return FakeResp(LEVER)
        if "amazon" in url:
            return FakeResp(AMZ)
        raise AssertionError(url)

    monkeypatch.setattr(sc.S, "get", fake_get)
    monkeypatch.setattr(sc.S, "post", lambda url, **kw: FakeResp(WD))
    return tmp_path


def run(env, *a):
    sc.main(["--config", str(env / "boards.yaml"), *a])
    return (json.loads((env / "data/new_jobs.json").read_text()),
            json.loads((env / "data/run_report.json").read_text()))


def test_end_to_end(env):
    out, rep = run(env)
    ids = {j["id"] for j in out["jobs"]}
    # GH: only id 1 (2 is Canada, 3 is old by first_published, 4 is not a data title)
    assert ids == {"gh-acme-1", "ashby-acme-abc", "lever-acme-lv1", "amazon-10621166", "workday-nvidia-jr123"}
    amz = next(j for j in out["jobs"] if j["id"] == "amazon-10621166")
    assert amz["key"] == "amazon com|data engineer ii" and amz["also_ids"] == ["amazon-10621167"]
    assert "gh:broken" in rep["failed"]
    # second run: nothing new, state persisted
    out2, _ = run(env)
    assert out2["new_this_run"] == 0
    # rolling window: the same five postings are still listed, flagged with first_seen
    assert out2["count"] == 5 and all("first_seen" in j for j in out2["jobs"])


def test_rolling_window_expires(env):
    run(env)
    p = env / "state/recent.json"
    old = json.loads(p.read_text())
    old[0]["first_seen"] = "2020-01-01T00:00:00+00:00"
    p.write_text(json.dumps(old))
    out, _ = run(env)
    assert out["count"] == 4


def test_skip_workday(env):
    out, _ = run(env, "--skip-workday")
    assert "workday-nvidia-jr123" not in {j["id"] for j in out["jobs"]}


def test_bootstrap_marks_all(env):
    out, _ = run(env, "--bootstrap")
    seen = json.loads((env / "state/seen.json").read_text())
    assert "gh-acme-3" in seen["ids"]  # old one marked so it never shows later
    assert out["count"] == 5
