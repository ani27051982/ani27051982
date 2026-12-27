"""Tests for .github/scripts/refresh_profile.py.

Every network call is replaced by a fake, and every file the script writes goes
into a temporary directory, so these tests never touch GitHub, PageSpeed or the
real README.
"""
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

import pytest

from conftest import README_TEMPLATE, SCRIPTS


# ------------------------------------------------------------------ helpers
class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def read(self):
        return json.dumps(self.payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def http_error(code=404):
    return urllib.error.HTTPError("https://api.github.com/x", code, "boom", hdrs=None, fp=None)


def iso(rp, days_ago):
    return (rp.NOW - dt.timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def well_formed(svg_text):
    root = ET.fromstring(svg_text)
    assert root.tag == "{http://www.w3.org/2000/svg}svg"
    return root


def calendar(counts, start=dt.date(2025, 12, 1), total=None):
    """Weeks of seven days each; weekday is the index within the week."""
    weeks = []
    for w in range(0, len(counts), 7):
        days = []
        for i, c in enumerate(counts[w : w + 7]):
            day = start + dt.timedelta(days=w + i)
            days.append({"date": day.isoformat(), "contributionCount": c, "weekday": i})
        weeks.append({"contributionDays": days})
    return {"totalContributions": sum(counts) if total is None else total, "weeks": weeks}


def pagespeed_result(perf, acc, bp, seo):
    return {
        "lighthouseResult": {
            "categories": {
                "performance": {"score": perf},
                "accessibility": {"score": acc},
                "best-practices": {"score": bp},
                "seo": {"score": seo},
            },
            "audits": {
                "first-contentful-paint": {"displayValue": "1.2\u00a0s"},
                "largest-contentful-paint": {"displayValue": "2.5\u00a0s"},
                "cumulative-layout-shift": {"displayValue": "0.01"},
                "total-blocking-time": {"displayValue": "40\u00a0ms"},
            },
        }
    }


def scores(perf, acc, bp, seo):
    return {
        "performance": perf, "accessibility": acc, "best-practices": bp, "seo": seo,
        "fcp": "1.2\u00a0s", "lcp": "2.5\u00a0s", "cls": "0.01", "tbt": "40\u00a0ms",
    }


def one_repo_rest(rp, path):
    """GitHub's answers for a user with one repository, one commit and no release."""
    if path == f"users/{rp.USER}":
        return {"created_at": f"{rp.NOW.year}-01-01T00:00:00Z", "name": "x"}
    if path.startswith(f"users/{rp.USER}/repos?"):
        return [{"name": "alpha", "fork": False, "pushed_at": iso(rp, 1), "created_at": iso(rp, 9)}]
    if "/commits" in path:
        return [{"commit": {"message": "m", "author": {"date": iso(rp, 1)}}}]
    return {} if "/languages" in path else []


def empty_graphql(rp):
    nothing = {
        "contributionCalendar": {"totalContributions": 0}, "totalCommitContributions": 0,
        "totalPullRequestContributions": 0, "totalIssueContributions": 0, "totalRepositoryContributions": 0,
    }
    return lambda query, variables: {
        "user": {"contributionsCollection": nothing} if "weeks{" in query else {f"y{rp.NOW.year}": nothing}
    }


# ----------------------------------------------------------------- fetching
def test_req_sends_token_only_to_github_and_parses_json(rp, monkeypatch):
    seen = []

    def fake_urlopen(request, timeout):
        seen.append((request, timeout))
        return FakeResponse({"ok": True})

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(rp, "TOKEN", "secret-token")

    assert rp._req("https://api.github.com/users/someone") == {"ok": True}
    github_req, github_timeout = seen[0]
    assert github_req.get_header("Authorization") == "Bearer secret-token"
    assert github_req.get_header("User-agent") == "profile-refresh"
    assert github_req.get_header("Accept") == "application/vnd.github+json"
    assert github_req.data is None
    assert github_timeout == 60

    rp._req("https://www.googleapis.com/pagespeed", timeout=5)
    other_req, other_timeout = seen[1]
    assert other_req.get_header("Authorization") is None
    assert other_timeout == 5


def test_req_posts_json_body_with_extra_headers(rp, monkeypatch):
    seen = []
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda request, timeout: seen.append(request) or FakeResponse([1, 2])
    )

    assert rp._req("https://api.github.com/graphql", {"query": "q"}, headers={"X-Extra": "yes"}) == [1, 2]
    request = seen[0]
    assert json.loads(request.data) == {"query": "q"}
    assert request.get_header("Content-type") == "application/json"
    assert request.get_header("X-extra") == "yes"
    assert request.get_header("Authorization") is None  # no token configured


def test_rest_builds_the_api_url(rp, monkeypatch):
    calls = []
    monkeypatch.setattr(rp, "_req", lambda url, *a, **k: calls.append(url) or {"url": url})
    assert rp.rest("/users/someone") == {"url": "https://api.github.com/users/someone"}
    assert rp.rest("repos/a/b") == {"url": "https://api.github.com/repos/a/b"}


def test_graphql_returns_data_and_raises_on_errors(rp, monkeypatch):
    calls = []

    def fake_req(url, data):
        calls.append((url, data))
        return {"data": {"user": 1}} if data["query"] == "good" else {"errors": [{"message": "bad"}]}

    monkeypatch.setattr(rp, "_req", fake_req)
    assert rp.graphql("good", {"u": "x"}) == {"user": 1}
    assert calls[0] == ("https://api.github.com/graphql", {"query": "good", "variables": {"u": "x"}})

    rp.graphql("good")
    assert calls[1][1]["variables"] == {}

    with pytest.raises(RuntimeError, match="bad"):
        rp.graphql("broken")


def test_fetch_all_collects_every_section(rp, monkeypatch, capsys):
    user = rp.USER
    first_year = rp.NOW.year - 2
    recent, old = iso(rp, 2), iso(rp, 90)

    def repo(name, pushed=recent, fork=False, private=False, language="Python"):
        return {
            "name": name, "fork": fork, "private": private, "language": language,
            "created_at": f"{first_year}-05-01T00:00:00Z", "pushed_at": pushed,
            "html_url": f"https://github.com/{user}/{name}", "description": None,
            "stargazers_count": 3, "extra_field": "dropped",
        }

    page1 = [repo(f"fork{i}", pushed=old, fork=True) for i in range(100)]
    page2 = [
        repo(user),
        repo("secret", private=True),
        repo("alpha"),
        repo("beta"),
        repo("gamma"),
        repo("delta"),
        repo("epsilon", pushed=None),
        repo("stale", pushed=old),
    ]
    commit = lambda msg, date: {"commit": {"message": msg, "author": {"date": date}}}  # noqa: E731
    table = {
        ("alpha", "commits"): [commit("Add feature\n\nlong body", recent), commit("Older", old)],
        ("alpha", "languages"): {"Python": 900, "Shell": 100},
        ("alpha", "releases"): [
            {"draft": True, "tag_name": "draft"},
            {"tag_name": "v1", "name": None, "html_url": "u1", "published_at": None,
             "created_at": "2026-01-01T00:00:00Z", "prerelease": True},
            {"tag_name": "v2", "name": "Two", "html_url": "u2", "published_at": "2026-06-01T00:00:00Z",
             "created_at": "2026-05-01T00:00:00Z"},
        ],
        ("beta", "commits"): http_error(409),
        ("beta", "releases"): http_error(404),
        ("gamma", "commits"): [],
        ("delta", "commits"): [commit("Fix bug", recent)],
        ("delta", "languages"): http_error(404),
        ("stale", "releases"): [
            {"tag_name": "v0", "html_url": "u0", "published_at": "2026-03-01T00:00:00Z", "created_at": "x"}
        ],
    }
    calls = []

    def fake_rest(path):
        calls.append(path)
        if path == f"users/{user}":
            return {"created_at": f"{first_year}-03-01T00:00:00Z", "name": None}
        if path.startswith(f"users/{user}/repos?"):
            return page1 if path.endswith("page=1") else page2
        if path.startswith(f"users/{user}/events/public"):
            return [{"type": "WatchEvent"}]
        name, kind = re.match(rf"repos/{user}/([^/]+)/(commits|languages|releases)", path).groups()
        value = table.get((name, kind), [])
        if isinstance(value, Exception):
            raise value
        return value

    queries = []

    def fake_graphql(query, variables):
        queries.append(query)
        assert variables == {"u": user}
        if "weeks{contributionDays" in query:
            return {"user": {"contributionsCollection": {"contributionCalendar": {"totalContributions": 5}}}}
        years = re.findall(r"y(\d{4}): contributionsCollection", query)
        return {
            "user": {
                f"y{y}": {
                    "contributionCalendar": {"totalContributions": int(y) - 2000},
                    "totalCommitContributions": 1, "totalPullRequestContributions": 2,
                    "totalIssueContributions": 3, "totalRepositoryContributions": 4,
                    "restrictedContributionsCount": 0,
                }
                for y in years
            }
        }

    monkeypatch.setattr(rp, "rest", fake_rest)
    monkeypatch.setattr(rp, "graphql", fake_graphql)

    data = rp.fetch_all()

    assert data["fetched_at"] == rp.NOW.isoformat()
    assert data["user"] == {"created_at": f"{first_year}-03-01T00:00:00Z", "name": user}
    names = [r["name"] for r in data["repos"]]
    assert len(names) == 107 and "secret" not in names
    assert "extra_field" not in data["repos"][0]
    assert f"users/{user}/repos?per_page=100&type=owner&sort=pushed&page=2" in calls
    assert not any("page=3" in c for c in calls)

    assert data["calendar"] == {"totalContributions": 5}
    assert sorted(data["years"]) == [str(y) for y in range(first_year, rp.NOW.year + 1)]
    assert data["years"][str(first_year)] == {
        "total": first_year - 2000, "commits": 1, "prs": 2, "issues": 3, "repos": 4
    }
    assert f'to:"{first_year}-12-31T23:59:59Z"' in queries[1]
    assert f'to:"{rp.NOW.strftime("%Y-%m-%dT%H:%M:%SZ")}"' in queries[1]
    assert data["events"] == [{"type": "WatchEvent"}]

    assert data["recent"] == [
        {"name": "alpha", "count": 2, "last_message": "Add feature", "last_date": recent,
         "languages": {"Python": 900, "Shell": 100}},
        {"name": "delta", "count": 1, "last_message": "Fix bug", "last_date": recent, "languages": {}},
    ]
    assert not any(c.startswith(f"repos/{user}/{user}/commits") for c in calls)
    assert not any("/stale/commits" in c or "/epsilon/commits" in c for c in calls)
    assert not any("/fork0/" in c for c in calls)

    assert data["releases"] == [
        {"repo": "alpha", "tag": "v2", "name": "Two", "url": "u2", "date": "2026-06-01T00:00:00Z", "pre": False},
        {"repo": "stale", "tag": "v0", "name": "v0", "url": "u0", "date": "2026-03-01T00:00:00Z", "pre": False},
        {"repo": "alpha", "tag": "v1", "name": "v1", "url": "u1", "date": "2026-01-01T00:00:00Z", "pre": True},
    ]
    err = capsys.readouterr().err
    assert "commits beta" in err and "releases beta" in err


def test_fetch_all_counts_every_page_of_commits(rp, monkeypatch):
    def fake_rest(path):
        if "/commits" in path:
            page = re.search(r"&page=(\d+)$", path)
            size = 100 if not page or int(page.group(1)) < 3 else 3
            return [{"commit": {"message": "m", "author": {"date": iso(rp, 1)}}}] * size
        return one_repo_rest(rp, path)

    monkeypatch.setattr(rp, "rest", fake_rest)
    monkeypatch.setattr(rp, "graphql", empty_graphql(rp))
    assert rp.fetch_all()["recent"][0]["count"] == 203


@pytest.mark.parametrize("failing", ["commits", "languages", "releases"])
def test_fetch_all_stops_when_github_fails(rp, monkeypatch, failing):
    """A repository that GitHub could not answer for must not vanish from the published pictures."""

    def fake_rest(path):
        if f"/{failing}" in path:
            raise http_error(502)
        return one_repo_rest(rp, path)

    monkeypatch.setattr(rp, "rest", fake_rest)
    monkeypatch.setattr(rp, "graphql", empty_graphql(rp))
    with pytest.raises(urllib.error.HTTPError):
        rp.fetch_all()


def test_fetch_pagespeed_skips_a_recent_check(rp, monkeypatch, capsys):
    monkeypatch.setattr(rp, "_req", lambda *a, **k: pytest.fail("should not call PageSpeed"))
    state = {"pagespeed_at": (rp.NOW - dt.timedelta(hours=2)).isoformat()}
    assert rp.fetch_pagespeed(state) == "skip"
    assert "skipping" in capsys.readouterr().err


def test_fetch_pagespeed_forced_run_uses_the_key(rp, monkeypatch):
    urls = []

    def fake_req(url, timeout):
        urls.append(url)
        assert timeout == 150
        return pagespeed_result(0.876, 1.0, 0.5, 0.92) if "mobile" in url else pagespeed_result(1, 1, 1, 1)

    monkeypatch.setattr(rp, "_req", fake_req)
    monkeypatch.setattr(rp, "PSI_KEY", "psi-key")
    monkeypatch.setenv("FORCE_PAGESPEED", "1")
    state = {"pagespeed_at": (rp.NOW - dt.timedelta(hours=1)).isoformat()}

    out = rp.fetch_pagespeed(state)

    assert out["mobile"] == scores(88, 100, 50, 92)
    assert out["desktop"]["performance"] == 100
    assert len(urls) == 2
    assert all("key=psi-key" in u and "category=best-practices" in u for u in urls)
    assert "strategy=mobile" in urls[0] and "strategy=desktop" in urls[1]
    assert urls[0].startswith("https://www.googleapis.com/pagespeedonline/v5/runPagespeed?")


def test_fetch_pagespeed_old_check_runs_without_key(rp, monkeypatch):
    urls = []
    monkeypatch.setattr(rp, "_req", lambda url, timeout: urls.append(url) or pagespeed_result(1, 1, 1, 1))
    state = {"pagespeed_at": (rp.NOW - dt.timedelta(hours=30)).isoformat()}
    assert set(rp.fetch_pagespeed(state)) == {"mobile", "desktop"}
    assert urls and not any("key=" in u for u in urls)


def test_fetch_pagespeed_returns_none_when_the_api_fails(rp, monkeypatch, capsys):
    def boom(url, timeout):
        raise http_error(429)

    monkeypatch.setattr(rp, "_req", boom)
    assert rp.fetch_pagespeed({}) is None
    assert "pagespeed mobile failed" in capsys.readouterr().err


def test_fetch_pagespeed_returns_none_when_a_score_is_empty(rp, monkeypatch, capsys):
    monkeypatch.setattr(rp, "_req", lambda url, timeout: pagespeed_result(None, 1, 1, 1))
    assert rp.fetch_pagespeed({}) is None
    assert "pagespeed mobile failed" in capsys.readouterr().err


# ------------------------------------------------------------------ drawing
def test_small_helpers(rp):
    assert rp.trunc("abc", 3) == "abc"
    assert rp.trunc("abcdef", 4) == "abc…"
    assert rp.d(0.5) == 'style="animation-delay:0.50s"'
    assert ">a &lt;b&gt;<" in rp.t(1, 2, "a <b>")
    page = rp.svg(10, 20, "<g/>", 'Tom & "Jerry"')
    root = well_formed(page)
    assert root.get("aria-label") == 'Tom & "Jerry"'
    assert root.get("width") == "10" and root.get("height") == "20"


def test_level_color_buckets(rp):
    q = (1, 2, 3)
    assert rp.level_color(0, q) == ("#16253C", "#122036", "#0E1A2D")
    assert rp.level_color(1, q)[0] == "#1C6B72"
    assert rp.level_color(2, q)[0] == "#1E9A98"
    assert rp.level_color(3, q)[0] == "#22C2B8"
    assert rp.level_color(50, q)[0] == "#5EEAD4"


def test_streaks_ignore_an_empty_today(rp):
    days = [{"contributionCount": c} for c in (1, 1, 1, 0, 2, 3, 0)]
    assert rp.streaks(days) == (3, 2)
    days = [{"contributionCount": c} for c in (1, 0, 1)]
    assert rp.streaks(days) == (1, 1)
    assert rp.streaks([]) == (0, 0)


def test_draw_skyline_keeps_the_last_53_weeks(rp):
    counts = [999] * 7 + [0] * 371  # the first week falls outside the window
    for k, c in zip(range(10, 15), (1, 2, 3, 4, 5)):
        counts[7 + k] = c
    counts[7 + 367], counts[7 + 368], counts[7 + 369] = 2, 2, 7
    cal = calendar(counts, total=26)

    out = rp.draw_skyline(cal)
    well_formed(out)

    assert "26 contributions in the last 12 months" in out
    assert out.count('class="grow"') == 8
    assert "999" not in out
    assert ">8<" in out and ">of 371<" in out  # active days
    assert ">5 days<" in out and ">current: 3 days<" in out
    assert ">7 on Dec 12<" in out and ">busiest on Fridays<" in out
    assert "Dec 2025 to Dec 2026, one tower per day" in out
    assert "<title>2026-12-12: 7</title>" in out


def test_draw_skyline_singular_streak(rp):
    out = rp.draw_skyline(calendar([1, 0, 1]))
    assert ">current: 1 day<" in out


def test_draw_skyline_with_no_contributions(rp):
    out = rp.draw_skyline({"weeks": [], "totalContributions": 0})
    well_formed(out)
    assert "0 contributions in the last 12 months" in out
    assert ">busiest on -<" in out
    assert ">0 days<" in out
    assert 'class="grow"' not in out


def test_draw_yearly_shows_the_last_six_active_years(rp):
    this_year = rp.NOW.year
    years = {
        str(y): {"total": 10 * (i + 1), "commits": i, "prs": 1000 + i, "issues": 0, "repos": 0}
        for i, y in enumerate(range(this_year - 7, this_year + 1))
    }
    years[str(this_year)]["total"] = 12345
    repos = [
        {"fork": False, "created_at": f"{this_year}-01-01", "language": "Python"},
        {"fork": False, "created_at": f"{this_year}-02-01", "language": "Python"},
        {"fork": False, "created_at": f"{this_year}-03-01", "language": "Go"},
        {"fork": False, "created_at": f"{this_year - 1}-03-01", "language": None},
        {"fork": True, "created_at": f"{this_year - 1}-03-01", "language": "Rust"},
    ]

    out = rp.draw_yearly(years, repos)
    well_formed(out)

    assert out.count('class="rise"') == 6
    assert f">{this_year - 7}<" not in out and f">{this_year - 6}<" not in out
    assert f'fill="{rp.TEAL}" font-weight="700" text-anchor="start" >{this_year}<' in out
    assert 'text-anchor="end" >12,345<' in out  # long bar: label inside, right aligned
    assert 'text-anchor="start" >70<' in out  # short bar: label after the bar
    assert ">Python<" in out and "Rust" not in out
    assert ">3<" in out  # three new non-fork repos this year
    assert ">1,007<" in out


def test_draw_yearly_falls_back_to_the_latest_year(rp):
    years = {"2024": {"total": 0, "commits": 0, "prs": 0, "issues": 0, "repos": 0},
             "2025": {"total": 0, "commits": 0, "prs": 0, "issues": 0, "repos": 0}}
    out = rp.draw_yearly(years, [])
    well_formed(out)
    assert out.count('class="rise"') == 1
    assert ">2025<" in out and ">2024<" not in out


def test_draw_now_lists_the_busiest_repos(rp):
    recent = [
        {"name": "small", "count": 1, "last_message": "one", "last_date": "2026-12-01T00:00:00Z",
         "languages": {}},
        {"name": "big", "count": 9, "last_message": "x" * 100, "last_date": "2026-12-05T00:00:00Z",
         "languages": {"Python": 300, "Shell": 100}},
        {"name": "mid", "count": 4, "last_message": "mid work", "last_date": "2026-12-03T00:00:00Z",
         "languages": {"TypeScript": 400}},
        {"name": "tie-old", "count": 1, "last_message": "a", "last_date": "2026-11-20T00:00:00Z",
         "languages": {}},
        {"name": "tie-new", "count": 1, "last_message": "b", "last_date": "2026-12-02T00:00:00Z",
         "languages": {}},
    ]
    out = rp.draw_now(recent, [])
    well_formed(out)

    assert "from my commits in the last 30 days: big, mid, tie-new, small" in out
    assert "tie-old" not in out
    assert "“" + "x" * 69 + "…”" in out
    assert ">last commit Dec 5<" in out
    assert ">commit<" in out and ">commits<" in out
    assert ">Python 38%<" in out and ">TypeScript 50%<" in out and ">Shell 12%<" in out
    assert ">-<" in out  # repos without language data


def test_draw_now_quiet_month(rp):
    repos = [{"name": rp.USER, "pushed_at": "2026-12-10T00:00:00Z"},
             {"name": "other", "pushed_at": "2026-11-02T00:00:00Z"}]
    out = rp.draw_now([], repos)
    well_formed(out)
    assert "Quiet month on public repos. Last push: other on Nov 2, 2026." in out

    out = rp.draw_now([], [{"name": rp.USER, "pushed_at": "2026-12-10T00:00:00Z"}])
    assert "Now building: Quiet month on public repos.<" in out.replace('"', "<")


def test_draw_pagespeed_colours_each_score(rp):
    ps = {"mobile": scores(95, 60, 30, 100), "desktop": scores(90, 49, 50, 89)}
    out = rp.draw_pagespeed(ps, "Dec 1, 2026")
    well_formed(out)
    assert ">checked Dec 1, 2026<" in out
    assert f'stroke="{rp.RED}"' in out and f'stroke="{rp.AMBER}"' in out
    assert out.count(f'stroke="{rp.TEAL}" stroke-width="7"') == 3
    assert ">1.2 s<" in out and "\u00a0" not in out
    assert ">MOBILE<" in out and ">DESKTOP<" in out
    assert out.count("<animate ") == 8


def test_draw_pagespeed_waiting(rp):
    out = rp.draw_pagespeed_waiting()
    well_formed(out)
    assert "no scores yet" in out


# ----------------------------------------------------------- README blocks
def test_when_and_repo_link(rp):
    assert rp.when("2026-12-07T10:00:00Z") == "Dec 7, 2026"
    assert rp.repo_link(f"{rp.USER}/tool") == f"[tool](https://github.com/{rp.USER}/tool)"
    assert rp.repo_link("someone/else") == "[someone/else](https://github.com/someone/else)"


def test_activity_md_describes_pushes_and_creates(rp):
    u = rp.USER
    day = "2026-12-17T10:00:00Z"
    events = [
        {"type": "PushEvent", "repo": {"name": f"{u}/{u}"}, "created_at": day, "payload": {"size": 1}},
        {"type": "PushEvent", "repo": {"name": f"{u}/a"}, "created_at": day, "payload": {"size": 3}},
        {"type": "PushEvent", "repo": {"name": f"{u}/a"}, "created_at": day, "payload": {"size": 1}},
        {"type": "PushEvent", "repo": {"name": "other/x"}, "created_at": "2026-12-16T00:00:00Z",
         "payload": {"commits": [{}]}},
        {"type": "PushEvent", "repo": {"name": f"{u}/b"}, "created_at": day, "payload": {}},
        {"type": "CreateEvent", "repo": {"name": f"{u}/c"}, "created_at": day,
         "payload": {"ref_type": "repository"}},
        {"type": "CreateEvent", "repo": {"name": f"{u}/c"}, "created_at": day,
         "payload": {"ref_type": "branch", "ref": "feat"}},
        {"type": "ReleaseEvent", "repo": {"name": f"{u}/c"}, "created_at": day,
         "payload": {"release": {"tag_name": "v1.0", "html_url": "https://r/v1"}}},
        {"type": "GollumEvent", "repo": {"name": f"{u}/c"}, "created_at": day, "payload": {}},
    ]
    lines = rp.activity_md(events).splitlines()
    assert lines[:2] == ["| When | What |", "|---|---|"]
    assert lines[2:] == [
        f"| Dec 17, 2026 | Pushed 3 commits to [a](https://github.com/{u}/a) |",
        f"| Dec 17, 2026 | Pushed to [b](https://github.com/{u}/b) |",
        f"| Dec 17, 2026 | Created repository [c](https://github.com/{u}/c) |",
        f"| Dec 17, 2026 | Created branch `feat` in [c](https://github.com/{u}/c) |",
        f"| Dec 17, 2026 | Released [v1.0](https://r/v1) of [c](https://github.com/{u}/c) |",
        "| Dec 16, 2026 | Pushed 1 commit to [other/x](https://github.com/other/x) |",
    ]


def test_activity_md_sorts_the_feed_and_shows_a_repository_once_a_day(rp):
    u = rp.USER
    push = lambda name, at: {"type": "PushEvent", "repo": {"name": f"{u}/{name}"}, "created_at": at, "payload": {}}  # noqa: E731
    events = [
        push("a", "2026-12-23T09:00:00Z"),
        push("b", "2026-12-24T10:00:00Z"),
        push("a", "2026-12-23T08:00:00Z"),
        push("c", "2026-12-23T07:00:00Z"),
        push("a", "2026-12-23T06:00:00Z"),
        push("a", "2026-12-24T09:00:00Z"),
    ]
    assert rp.activity_md(events).splitlines()[2:] == [
        f"| Dec 24, 2026 | Pushed to [b](https://github.com/{u}/b) |",
        f"| Dec 24, 2026 | Pushed to [a](https://github.com/{u}/a) |",
        f"| Dec 23, 2026 | Pushed to [a](https://github.com/{u}/a) |",
        f"| Dec 23, 2026 | Pushed to [c](https://github.com/{u}/c) |",
    ]


def test_activity_md_describes_pull_requests_issues_and_social_events(rp):
    u = rp.USER
    day = "2026-12-01T00:00:00Z"
    repo = {"name": f"{u}/p"}
    link = f"[p](https://github.com/{u}/p)"
    events = [
        {"type": "PullRequestEvent", "repo": repo, "created_at": day,
         "payload": {"action": "closed", "pull_request": {"number": 5, "html_url": "https://pr/5", "merged": True}}},
        {"type": "PullRequestEvent", "repo": repo, "created_at": day,
         "payload": {"action": "opened", "pull_request": {"number": 6, "html_url": "https://pr/6"}}},
        {"type": "IssuesEvent", "repo": repo, "created_at": day,
         "payload": {"action": "opened", "issue": {"number": 7, "html_url": "https://is/7"}}},
        {"type": "PublicEvent", "repo": repo, "created_at": day},
        {"type": "WatchEvent", "repo": {"name": "someone/star"}, "created_at": day},
        {"type": "ForkEvent", "repo": {"name": "someone/fork"}, "created_at": day},
    ]
    rows = rp.activity_md(events).splitlines()[2:]
    assert rows == [
        f"| Dec 1, 2026 | Merged pull request [#5](https://pr/5) in {link} |",
        f"| Dec 1, 2026 | Opened pull request [#6](https://pr/6) in {link} |",
        f"| Dec 1, 2026 | Opened issue [#7](https://is/7) in {link} |",
        f"| Dec 1, 2026 | Made {link} public |",
        "| Dec 1, 2026 | Starred [someone/star](https://github.com/someone/star) |",
        "| Dec 1, 2026 | Forked [someone/fork](https://github.com/someone/fork) |",
    ]


def test_activity_md_stops_at_eight_rows_and_handles_nothing(rp):
    events = [{"type": "WatchEvent", "repo": {"name": f"o/r{i}"}, "created_at": "2026-12-01T00:00:00Z"}
              for i in range(12)]
    md = rp.activity_md(events)
    assert len(md.splitlines()) == 2 + 8
    assert "o/r7" in md and "o/r8" not in md

    empty = "_No public activity in the last 90 days._"
    assert rp.activity_md([]) == empty
    own_push = {"type": "PushEvent", "repo": {"name": f"{rp.USER}/{rp.USER}"},
                "created_at": "2026-12-01T00:00:00Z", "payload": {"size": 2}}
    assert rp.activity_md([own_push]) == empty


def test_releases_md(rp):
    assert rp.releases_md([]).startswith("_No releases yet.")
    rel = [{"repo": f"r{i}", "tag": f"v{i}", "url": f"https://u/{i}", "date": f"2026-0{i + 1}-02T00:00:00Z",
            "pre": i == 0} for i in range(7)]
    lines = rp.releases_md(rel).splitlines()
    assert lines[:2] == ["| Repository | Release | Date |", "|---|---|---|"]
    assert len(lines) == 7
    assert lines[2] == (
        f"| [r0](https://github.com/{rp.USER}/r0) | [v0 (pre-release)](https://u/0) | Jan 2, 2026 |"
    )
    assert "r5" not in "\n".join(lines)


def test_fill_replaces_only_the_named_block(rp, capsys):
    md = README_TEMPLATE
    out = rp.fill(md, "ACTIVITY", "| new |")
    assert "<!-- AUTO:ACTIVITY:START -->\n| new |\n<!-- AUTO:ACTIVITY:END -->" in out
    assert "old activity" not in out and "old releases" in out
    assert out.startswith("# Profile")

    assert rp.fill(md, "MISSING", "x") == md
    assert "marker missing: MISSING" in capsys.readouterr().err


def test_write_only_touches_changed_files(rp, capsys):
    os.makedirs(rp.AUTO)
    rp.write("a.svg", "one")
    path = os.path.join(rp.AUTO, "a.svg")
    assert open(path, encoding="utf-8").read() == "one"
    assert "wrote a.svg" in capsys.readouterr().err

    rp.write("a.svg", "one")
    assert capsys.readouterr().err == ""

    rp.write("a.svg", "two")
    assert open(path, encoding="utf-8").read() == "two"
    assert "wrote a.svg" in capsys.readouterr().err


# --------------------------------------------------------------------- main
def sample_data(rp):
    return {
        "calendar": calendar([0, 2, 3, 0, 1, 0, 0]),
        "years": {"2026": {"total": 6, "commits": 4, "prs": 1, "issues": 0, "repos": 1}},
        "repos": [{"name": "tool", "fork": False, "language": "Python", "created_at": "2026-01-01T00:00:00Z",
                   "pushed_at": "2026-12-01T00:00:00Z"}],
        "recent": [{"name": "tool", "count": 2, "last_message": "Ship it", "last_date": "2026-12-01T00:00:00Z",
                    "languages": {"Python": 10}}],
        "events": [{"type": "WatchEvent", "repo": {"name": "o/starred"}, "created_at": "2026-12-01T00:00:00Z"}],
        "releases": [{"repo": "tool", "tag": "v1", "url": "https://u/1", "date": "2026-11-30T00:00:00Z",
                      "pre": False}],
    }


def auto_file(rp, name):
    return os.path.join(rp.AUTO, name)


def test_main_renders_from_a_fixture_without_saving_state(rp, tmp_path, monkeypatch, capsys):
    data = sample_data(rp)
    data["pagespeed"] = {"mobile": scores(99, 98, 97, 96), "desktop": scores(100, 100, 100, 100)}
    fixture = tmp_path / "fixture.json"
    fixture.write_text(json.dumps(data))
    monkeypatch.setenv("FIXTURE", str(fixture))
    monkeypatch.setattr(rp, "fetch_all", lambda: pytest.fail("fixture mode must not fetch"))

    rp.main()

    for name in ("skyline.svg", "yearly.svg", "now-building.svg", "pagespeed.svg"):
        well_formed(open(auto_file(rp, name), encoding="utf-8").read())
    assert "LIVE PERFORMANCE" in open(auto_file(rp, "pagespeed.svg")).read()
    assert not os.path.exists(rp.STATE)
    readme = open(rp.README, encoding="utf-8").read()
    assert "Starred [o/starred](https://github.com/o/starred)" in readme
    assert f"[v1](https://u/1) | Nov 30, 2026" in readme
    assert "old activity" not in readme and "old releases" not in readme
    assert "README updated" in capsys.readouterr().err


def test_main_live_run_records_a_pagespeed_failure(rp, tmp_path, monkeypatch, capsys):
    os.makedirs(rp.AUTO)
    with open(rp.STATE, "w") as fh:
        json.dump({"pagespeed_at": "2026-01-01T00:00:00+00:00"}, fh)
    seen_state = []
    monkeypatch.setattr(rp, "fetch_all", lambda: sample_data(rp))
    monkeypatch.setattr(rp, "fetch_pagespeed", lambda state: seen_state.append(dict(state)))
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))

    rp.main()

    assert seen_state == [{"pagespeed_at": "2026-01-01T00:00:00+00:00"}]
    state = json.load(open(rp.STATE))
    assert state["pagespeed_at"] == "2026-01-01T00:00:00+00:00"
    assert state["pagespeed_error_at"] == rp.NOW.isoformat()
    assert "no scores yet" in open(auto_file(rp, "pagespeed.svg")).read()
    assert "PageSpeed check failed" in summary.read_text()

    capsys.readouterr()
    rp.main()  # same data again: nothing new to write
    err = capsys.readouterr().err
    assert "README updated" not in err and "wrote" not in err


def test_main_keeps_old_scores_when_pagespeed_fails(rp, monkeypatch):
    os.makedirs(rp.AUTO)
    with open(auto_file(rp, "pagespeed.svg"), "w") as fh:
        fh.write("<svg>previous scores</svg>")
    monkeypatch.setattr(rp, "fetch_all", lambda: sample_data(rp))
    monkeypatch.setattr(rp, "fetch_pagespeed", lambda state: None)

    rp.main()

    assert open(auto_file(rp, "pagespeed.svg")).read() == "<svg>previous scores</svg>"
    assert "pagespeed_error_at" in json.load(open(rp.STATE))


def test_main_does_not_change_the_state_on_every_failed_check(rp, monkeypatch):
    """A new time on each run made a commit every six hours with nothing in it to see."""
    monkeypatch.setattr(rp, "fetch_all", lambda: sample_data(rp))
    monkeypatch.setattr(rp, "fetch_pagespeed", lambda state: None)
    rp.main()
    before = open(rp.STATE).read()

    monkeypatch.setattr(rp, "NOW", rp.NOW + dt.timedelta(hours=6))
    rp.main()
    assert open(rp.STATE).read() == before

    ps = {"mobile": scores(91, 92, 93, 94), "desktop": scores(81, 82, 83, 84)}
    monkeypatch.setattr(rp, "fetch_pagespeed", lambda state: ps)
    rp.main()
    assert "pagespeed_error_at" not in json.load(open(rp.STATE))


def test_main_saves_fresh_scores(rp, monkeypatch):
    ps = {"mobile": scores(91, 92, 93, 94), "desktop": scores(81, 82, 83, 84)}
    monkeypatch.setattr(rp, "fetch_all", lambda: sample_data(rp))
    monkeypatch.setattr(rp, "fetch_pagespeed", lambda state: ps)

    rp.main()

    state = json.load(open(rp.STATE))
    assert state == {"pagespeed": ps, "pagespeed_at": rp.NOW.isoformat()}
    assert ">91<" in open(auto_file(rp, "pagespeed.svg")).read()


def test_main_skipped_pagespeed_leaves_state_alone(rp, monkeypatch):
    monkeypatch.setattr(rp, "fetch_all", lambda: sample_data(rp))
    monkeypatch.setattr(rp, "fetch_pagespeed", lambda state: "skip")

    rp.main()

    assert json.load(open(rp.STATE)) == {}
    assert not os.path.exists(auto_file(rp, "pagespeed.svg"))
    assert os.path.exists(auto_file(rp, "skyline.svg"))


def test_script_runs_end_to_end_from_a_fixture(rp, tmp_path):
    """Run the real script file as a program against a scratch copy of the repo."""
    repo = tmp_path / "repo"
    scripts = repo / ".github" / "scripts"
    scripts.mkdir(parents=True)
    shutil.copy(os.path.join(SCRIPTS, "refresh_profile.py"), scripts)
    (repo / "README.md").write_text(README_TEMPLATE, encoding="utf-8")
    fixture = tmp_path / "fixture.json"
    fixture.write_text(json.dumps(sample_data(rp)))
    env = {k: v for k, v in os.environ.items() if k not in ("GITHUB_TOKEN", "GITHUB_STEP_SUMMARY")}
    env["FIXTURE"] = str(fixture)

    result = subprocess.run(
        [sys.executable, str(scripts / "refresh_profile.py")], env=env, capture_output=True, text=True, timeout=60
    )

    assert result.returncode == 0, result.stderr
    assert "README updated" in result.stderr
    auto = repo / "assets" / "auto"
    names = sorted(p.name for p in auto.iterdir())
    assert names == ["now-building.svg", "pagespeed.svg", "skyline.svg", "yearly.svg"]
    assert "no scores yet" in (auto / "pagespeed.svg").read_text()  # fixture has no scores
    assert "Starred [o/starred]" in (repo / "README.md").read_text()
