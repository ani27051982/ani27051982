#!/usr/bin/env python3
"""Refresh the self-updating parts of the profile README.

Runs in GitHub Actions on a schedule. Standard library only.

Writes:
  assets/auto/skyline.svg        3D contribution skyline (last 12 months)
  assets/auto/yearly.svg         yearly highlights
  assets/auto/now-building.svg   current focus, worked out from recent commits
  assets/auto/pagespeed.svg      live PageSpeed scores of the portfolio
and fills the README blocks between AUTO markers for recent activity and
latest releases.

Set FIXTURE=path.json to render from saved data without calling GitHub.
"""
import datetime as dt
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from html import escape

USER = os.environ.get("PROFILE_USER", "ani27051982")
PORTFOLIO = os.environ.get(
    "PORTFOLIO_URL", "https://ani27051982.github.io/animesh-kumar-dubey-portfolio/"
)
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
AUTO = os.path.join(ROOT, "assets", "auto")
README = os.path.join(ROOT, "README.md")
STATE = os.path.join(AUTO, "state.json")
TOKEN = os.environ.get("GITHUB_TOKEN", "")
PSI_KEY = os.environ.get("PAGESPEED_API_KEY", "")

BG, PANEL, LINE = "#0B1324", "#0F1B2E", "#1E3350"
TEAL, SKY, TEXT, MUTED = "#22D3C5", "#38BDF8", "#D4DFEA", "#8BA3BF"
AMBER, RED = "#FBBF24", "#F87171"
SANS = "'Segoe UI', -apple-system, BlinkMacSystemFont, 'Helvetica Neue', Helvetica, Arial, sans-serif"
MONO = "'SFMono-Regular', Consolas, 'Liberation Mono', Menlo, monospace"
CSS = f"""
.sans{{font-family:{SANS}}}.mono{{font-family:{MONO}}}
.fade{{opacity:0;animation:fade .8s ease-out forwards}}
.rise{{opacity:0;animation:rise .9s cubic-bezier(.2,.7,.2,1) forwards}}
.grow{{transform-box:fill-box;transform-origin:50% 100%;transform:scaleY(0);animation:grow 1s cubic-bezier(.2,.7,.2,1) forwards}}
.growx{{transform-box:fill-box;transform-origin:0 50%;transform:scaleX(0);animation:growx 1.1s cubic-bezier(.2,.7,.2,1) forwards}}
.pulse{{animation:pulse 2.4s ease-in-out infinite}}
.glow{{stroke-dasharray:120 3200;animation:glow 7s linear infinite}}
@keyframes fade{{to{{opacity:1}}}}
@keyframes rise{{from{{opacity:0;transform:translateY(12px)}}to{{opacity:1;transform:none}}}}
@keyframes grow{{to{{transform:scaleY(1)}}}}
@keyframes growx{{to{{transform:scaleX(1)}}}}
@keyframes pulse{{0%,100%{{opacity:.35}}50%{{opacity:1}}}}
@keyframes glow{{to{{stroke-dashoffset:-3320}}}}
"""
NOW = dt.datetime.now(dt.timezone.utc)
STAMP = NOW.strftime("%b %d, %Y").replace(" 0", " ")


def log(*a):
    print(*a, file=sys.stderr, flush=True)


# ----------------------------------------------------------------- fetching
def _req(url, data=None, headers=None, timeout=60):
    h = {"User-Agent": "profile-refresh", "Accept": "application/vnd.github+json"}
    if TOKEN and "api.github.com" in url:
        h["Authorization"] = f"Bearer {TOKEN}"
    h.update(headers or {})
    body = json.dumps(data).encode() if data is not None else None
    if body:
        h["Content-Type"] = "application/json"
    r = urllib.request.Request(url, data=body, headers=h)
    with urllib.request.urlopen(r, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def rest(path):
    return _req("https://api.github.com/" + path.lstrip("/"))


def graphql(query, variables=None):
    out = _req("https://api.github.com/graphql", {"query": query, "variables": variables or {}})
    if out.get("errors"):
        raise RuntimeError(out["errors"])
    return out["data"]


def missing(e):
    """True when GitHub says there is nothing there (an empty or removed repository).

    Any other error stops the run, so the last good pictures stay in place
    instead of new ones with a repository or its releases left out.
    """
    return e.code in (404, 409, 451)


def user_commits(repo, since):
    """Every commit of the user since then. GitHub hands out 100 a page."""
    commits, page = [], 1
    while True:
        batch = rest(f"repos/{USER}/{repo}/commits?author={USER}&since={since}&per_page=100&page={page}")
        commits += batch
        if len(batch) < 100:
            return commits
        page += 1


def fetch_all():
    data = {"fetched_at": NOW.isoformat()}
    user = rest(f"users/{USER}")
    data["user"] = {"created_at": user["created_at"], "name": user.get("name") or USER}

    repos, page = [], 1
    while True:
        batch = rest(f"users/{USER}/repos?per_page=100&type=owner&sort=pushed&page={page}")
        repos += batch
        if len(batch) < 100:
            break
        page += 1
    keep = ("name", "fork", "language", "created_at", "pushed_at", "html_url", "description", "stargazers_count")
    data["repos"] = [{k: r.get(k) for k in keep} for r in repos if not r.get("private")]

    # last 12 months calendar
    cal = graphql(
        """query($u:String!){user(login:$u){contributionsCollection{
           contributionCalendar{totalContributions weeks{contributionDays{date contributionCount weekday}}}}}}""",
        {"u": USER},
    )
    data["calendar"] = cal["user"]["contributionsCollection"]["contributionCalendar"]

    # per year totals, one aliased query
    first = int(user["created_at"][:4])
    parts = []
    for y in range(first, NOW.year + 1):
        end = f"{y}-12-31T23:59:59Z" if y < NOW.year else NOW.strftime("%Y-%m-%dT%H:%M:%SZ")
        parts.append(
            f'y{y}: contributionsCollection(from:"{y}-01-01T00:00:00Z", to:"{end}"){{'
            "totalCommitContributions totalPullRequestContributions totalIssueContributions "
            "totalRepositoryContributions restrictedContributionsCount "
            "contributionCalendar{totalContributions}}"
        )
    yr = graphql("query($u:String!){user(login:$u){" + " ".join(parts) + "}}", {"u": USER})["user"]
    data["years"] = {
        k[1:]: {
            "total": v["contributionCalendar"]["totalContributions"],
            "commits": v["totalCommitContributions"],
            "prs": v["totalPullRequestContributions"],
            "issues": v["totalIssueContributions"],
            "repos": v["totalRepositoryContributions"],
        }
        for k, v in yr.items()
    }

    data["events"] = rest(f"users/{USER}/events/public?per_page=100")

    # recent work per repo: commits by the user in the last 30 days
    since = (NOW - dt.timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    recent = []
    for r in data["repos"]:
        if r["pushed_at"] and r["pushed_at"] >= since and r["name"] != USER:
            try:
                commits = user_commits(r["name"], since)
            except urllib.error.HTTPError as e:
                if not missing(e):
                    raise
                log("commits", r["name"], e)
                continue
            if not commits:
                continue
            try:
                langs = rest(f"repos/{USER}/{r['name']}/languages")
            except urllib.error.HTTPError as e:
                if not missing(e):
                    raise
                langs = {}
            recent.append(
                {
                    "name": r["name"],
                    "count": len(commits),
                    "last_message": commits[0]["commit"]["message"].splitlines()[0],
                    "last_date": commits[0]["commit"]["author"]["date"],
                    "languages": langs,
                }
            )
    data["recent"] = recent

    rel = []
    for r in data["repos"]:
        if r["fork"]:
            continue
        try:
            for x in rest(f"repos/{USER}/{r['name']}/releases?per_page=5"):
                if x.get("draft"):
                    continue
                rel.append(
                    {
                        "repo": r["name"],
                        "tag": x["tag_name"],
                        "name": x.get("name") or x["tag_name"],
                        "url": x["html_url"],
                        "date": x.get("published_at") or x["created_at"],
                        "pre": x.get("prerelease", False),
                    }
                )
        except urllib.error.HTTPError as e:
            if not missing(e):
                raise
            log("releases", r["name"], e)
    rel.sort(key=lambda x: x["date"], reverse=True)
    data["releases"] = rel
    return data


def fetch_pagespeed(state):
    """Scores for mobile and desktop. Returns None if the API refuses."""
    last = state.get("pagespeed_at")
    force = os.environ.get("FORCE_PAGESPEED") == "1"
    if last and not force:
        age = NOW - dt.datetime.fromisoformat(last)
        if age < dt.timedelta(hours=20):
            log("pagespeed: checked", age, "ago, skipping")
            return "skip"
    out = {}
    for strategy in ("mobile", "desktop"):
        q = [("url", PORTFOLIO), ("strategy", strategy)]
        q += [("category", c) for c in ("performance", "accessibility", "best-practices", "seo")]
        if PSI_KEY:
            q.append(("key", PSI_KEY))
        url = "https://www.googleapis.com/pagespeedonline/v5/runPagespeed?" + urllib.parse.urlencode(q)
        try:
            lh = _req(url, timeout=150)["lighthouseResult"]
            cats = lh["categories"]
            audits = lh["audits"]
            # A test that could not finish answers with empty scores; that counts as a failure too.
            out[strategy] = {
                "performance": round(cats["performance"]["score"] * 100),
                "accessibility": round(cats["accessibility"]["score"] * 100),
                "best-practices": round(cats["best-practices"]["score"] * 100),
                "seo": round(cats["seo"]["score"] * 100),
                "fcp": audits["first-contentful-paint"]["displayValue"],
                "lcp": audits["largest-contentful-paint"]["displayValue"],
                "cls": audits["cumulative-layout-shift"]["displayValue"],
                "tbt": audits["total-blocking-time"]["displayValue"],
            }
        except Exception as e:  # noqa: BLE001
            log("pagespeed", strategy, "failed:", e)
            return None
    return out


# ------------------------------------------------------------------ drawing
def svg(w, h, body, title):
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 {w} {h}" '
        f'role="img" aria-label="{escape(title)}">\n<title>{escape(title)}</title>\n'
        f"<style>{CSS}</style>\n{body}\n</svg>\n"
    )


def t(x, y, s, size=14, fill=TEXT, weight=400, cls="sans", anchor="start", extra=""):
    return (
        f'<text x="{x}" y="{y}" class="{cls}" font-size="{size}" fill="{fill}" '
        f'font-weight="{weight}" text-anchor="{anchor}" {extra}>{escape(str(s))}</text>'
    )


def frame(w, h, label, sub):
    return (
        f'<rect x="1" y="1" width="{w-2}" height="{h-2}" rx="18" fill="{PANEL}" stroke="{LINE}" stroke-width="1.5"/>'
        f'<rect x="1" y="1" width="{w-2}" height="{h-2}" rx="18" fill="none" stroke="{TEAL}" stroke-width="2" class="glow"/>'
        + t(32, 46, label, 12, TEAL, 700, "mono", extra='letter-spacing="2"')
        + t(w - 32, 46, sub, 12, MUTED, 400, "mono", "end")
        + f'<circle cx="{w-32-len(sub)*7.3-14}" cy="42" r="4" fill="{TEAL}" class="pulse"/>'
    )


def trunc(s, n):
    return s if len(s) <= n else s[: n - 1] + "…"


def d(sec):
    return f'style="animation-delay:{sec:.2f}s"'


def level_color(c, q):
    if c == 0:
        return ("#16253C", "#122036", "#0E1A2D")
    shades = [
        ("#1C6B72", "#16565C", "#114449"),
        ("#1E9A98", "#187C7A", "#136260"),
        ("#22C2B8", "#1B9C94", "#157B75"),
        ("#5EEAD4", "#38BDB0", "#2A968B"),
    ]
    lvl = 0
    for i, cut in enumerate(q):
        if c > cut:
            lvl = i + 1
    return shades[min(lvl, 3)]


def streaks(days):
    longest = cur = run = 0
    for dd in days:
        run = run + 1 if dd["contributionCount"] else 0
        longest = max(longest, run)
    for dd in reversed(days):
        if dd["contributionCount"]:
            cur += 1
        elif dd is days[-1]:
            continue  # today may still be empty
        else:
            break
    return longest, cur


def draw_skyline(cal):
    weeks = cal["weeks"][-53:]
    days = [dd for w in weeks for dd in w["contributionDays"]]
    counts = sorted(dd["contributionCount"] for dd in days if dd["contributionCount"])
    q = [counts[int(len(counts) * f)] if counts else 0 for f in (0.25, 0.5, 0.75)] if counts else [0, 0, 0]
    peak = max(counts) if counts else 1
    W, H = 1000, 560
    a = 10.0  # half tile width
    ox, oy = 112, 205
    polys = []
    order = sorted(
        ((wi, dd["weekday"], dd) for wi, w in enumerate(weeks) for dd in w["contributionDays"]),
        key=lambda x: (x[0] + x[1], x[0]),
    )
    for wi, wd, dd in order:
        c = dd["contributionCount"]
        x = ox + (wi - wd) * a
        y = oy + (wi + wd) * a / 2
        hgt = 2.5 if c == 0 else 6 + 104 * (c / peak) ** 0.6
        top, left, right = level_color(c, q)
        f = lambda pts: " ".join(f"{px:.1f},{py:.1f}" for px, py in pts)  # noqa: E731
        lf = f([(x - a, y - hgt), (x, y + a / 2 - hgt), (x, y + a / 2), (x - a, y)])
        rt = f([(x, y + a / 2 - hgt), (x + a, y - hgt), (x + a, y), (x, y + a / 2)])
        tp = f([(x, y - a / 2 - hgt), (x + a, y - hgt), (x, y + a / 2 - hgt), (x - a, y - hgt)])
        shapes = (
            f'<polygon points="{lf}" fill="{left}"/><polygon points="{rt}" fill="{right}"/>'
            f'<polygon points="{tp}" fill="{top}"/>'
        )
        if c:
            polys.append(f'<g class="grow" {d(0.3 + wi * 0.035)}><title>{dd["date"]}: {c}</title>{shapes}</g>')
        else:
            polys.append(f"<g>{shapes}</g>")

    total = cal["totalContributions"]
    longest, cur = streaks(days)
    best = max(days, key=lambda x: x["contributionCount"]) if days else None
    wk = Counter()
    for dd in days:
        wk[dd["weekday"]] += dd["contributionCount"]
    names = ["Sundays", "Mondays", "Tuesdays", "Wednesdays", "Thursdays", "Fridays", "Saturdays"]
    busiest = names[wk.most_common(1)[0][0]] if total else "-"
    active = sum(1 for dd in days if dd["contributionCount"])
    best_txt = (
        f'{best["contributionCount"]} on {dt.date.fromisoformat(best["date"]).strftime("%b %d").replace(" 0", " ")}'
        if best and best["contributionCount"]
        else "-"
    )
    stats = [
        ("CONTRIBUTIONS", f"{total:,}", "in the last 12 months"),
        ("ACTIVE DAYS", f"{active}", f"of {len(days)}"),
        ("LONGEST STREAK", f"{longest} days", f"current: {cur} day{'s' if cur != 1 else ''}"),
        ("BEST DAY", best_txt, f"busiest on {busiest}"),
    ]
    side = ""
    for i, (lab, val, sub) in enumerate(stats):
        y0 = 112 + i * 100
        side += (
            f'<g class="rise" {d(0.4 + i * 0.15)}>'
            f'<rect x="740" y="{y0}" width="228" height="84" rx="12" fill="{BG}" stroke="{LINE}"/>'
            f'<rect x="740" y="{y0+14}" width="3" height="56" fill="{TEAL}"/>'
            + t(758, y0 + 28, lab, 11, MUTED, 700, "mono", extra='letter-spacing="1.5"')
            + t(758, y0 + 56, val, 22, TEXT, 700)
            + t(758, y0 + 74, sub, 12, MUTED)
            + "</g>"
        )
    first = dt.date.fromisoformat(days[0]["date"]).strftime("%b %Y") if days else ""
    last = dt.date.fromisoformat(days[-1]["date"]).strftime("%b %Y") if days else ""
    body = (
        frame(W, H, "3D CONTRIBUTION SKYLINE", f"updated {STAMP}")
        + t(32, 78, f"{first} to {last}, one tower per day", 13, MUTED)
        + "".join(polys)
        + side
        + t(32, H - 26, "Height and colour grow with the number of contributions that day.", 12, MUTED)
    )
    return svg(W, H, body, f"3D contribution skyline: {total} contributions in the last 12 months")


def draw_yearly(years, repos):
    ys = sorted(years)
    by_year_lang = defaultdict(Counter)
    made = Counter()
    for r in repos:
        if r["fork"]:
            continue
        y = r["created_at"][:4]
        made[y] += 1
        if r["language"]:
            by_year_lang[y][r["language"]] += 1
    rows = [y for y in ys if years[y]["total"] or made[y]] or ys[-1:]
    rows = rows[-6:]
    W = 1000
    H = 120 + len(rows) * 64 + 30
    peak = max((years[y]["total"] for y in rows), default=1) or 1
    body = frame(W, H, "YEARLY HIGHLIGHTS", f"updated {STAMP}")
    body += t(32, 78, "My public GitHub work, year by year", 13, MUTED)
    heads = ["YEAR", "CONTRIBUTIONS", "COMMITS", "PULL REQS", "NEW REPOS", "TOP LANGUAGE"]
    hx = [32, 128, 520, 620, 720, 820]
    for x, hname in zip(hx, heads):
        body += t(x, 108, hname, 11, MUTED, 700, "mono", extra='letter-spacing="1.5"')
    for i, y in enumerate(rows):
        v = years[y]
        y0 = 130 + i * 64
        lang = by_year_lang[y].most_common(1)[0][0] if by_year_lang[y] else "-"
        bw = 360 * v["total"] / peak
        body += (
            f'<g class="rise" {d(0.3 + i * 0.12)}>'
            f'<rect x="20" y="{y0}" width="{W-40}" height="52" rx="10" fill="{BG}" stroke="{LINE}"/>'
            + t(32, y0 + 33, y, 18, TEXT if y != str(NOW.year) else TEAL, 700, "mono")
            + f'<rect x="128" y="{y0+20}" width="360" height="12" rx="6" fill="{LINE}"/>'
            + f'<rect class="growx" {d(0.5 + i * 0.12)} x="128" y="{y0+20}" width="{max(bw, 4):.1f}" height="12" rx="6" fill="{TEAL}"/>'
            + t(128 + max(bw, 4) + 10 if bw < 300 else 128 + bw - 10, y0 + 31, f"{v['total']:,}", 13,
                TEXT if bw < 300 else BG, 700, anchor="start" if bw < 300 else "end")
            + t(520, y0 + 33, f"{v['commits']:,}", 16, TEXT, 600)
            + t(620, y0 + 33, f"{v['prs']:,}", 16, TEXT, 600)
            + t(720, y0 + 33, f"{made[y]}", 16, TEXT, 600)
            + t(820, y0 + 33, trunc(lang, 18), 15, SKY, 600)
            + "</g>"
        )
    return svg(W, H, body, "Yearly highlights of my public GitHub work")


def draw_now(recent, repos):
    W = 1000
    recent = sorted(recent, key=lambda r: (r["count"], r["last_date"]), reverse=True)[:4]
    H = (104 + len(recent) * 78 + 62) if recent else 170
    body = frame(W, H, "NOW BUILDING", f"last 30 days · updated {STAMP}")
    body += t(32, 78, "Worked out from my own commits, refreshed on its own", 13, MUTED)
    if not recent:
        last = next((r for r in repos if r["name"] != USER), None)
        msg = "Quiet month on public repos."
        if last:
            when = dt.date.fromisoformat(last["pushed_at"][:10]).strftime("%b %d, %Y").replace(" 0", " ")
            msg += f" Last push: {last['name']} on {when}."
        body += f'<g class="rise" {d(0.3)}>' + t(32, 140, msg, 16, TEXT) + "</g>"
        return svg(W, H, body, "Now building: " + msg)
    total = sum(r["count"] for r in recent)
    for i, r in enumerate(recent):
        y0 = 104 + i * 78
        lang = max(r["languages"], key=r["languages"].get) if r["languages"] else "-"
        when = dt.date.fromisoformat(r["last_date"][:10]).strftime("%b %d").replace(" 0", " ")
        share = r["count"] / total
        body += (
            f'<g class="rise" {d(0.3 + i * 0.14)}>'
            f'<rect x="20" y="{y0}" width="{W-40}" height="66" rx="12" fill="{BG}" stroke="{LINE}"/>'
            f'<rect x="20" y="{y0+12}" width="3" height="42" fill="{TEAL if i == 0 else SKY}"/>'
            + t(40, y0 + 28, trunc(r["name"], 44), 16, TEXT, 700)
            + t(40, y0 + 50, "“" + trunc(r["last_message"], 70) + "”", 13, MUTED, 400, "mono")
            + t(640, y0 + 28, lang, 13, SKY, 600)
            + t(640, y0 + 50, f"last commit {when}", 12, MUTED)
            + t(W - 40, y0 + 30, f"{r['count']}", 22, TEAL, 700, anchor="end")
            + t(W - 40, y0 + 50, "commits" if r["count"] != 1 else "commit", 12, MUTED, anchor="end")
            + f'<rect x="40" y="{y0+58}" width="{(W-80)*share:.1f}" height="3" rx="1.5" fill="{TEAL}" class="growx" {d(0.6+i*0.14)}/>'
            + "</g>"
        )
    # language mix across the active repos
    mix = Counter()
    for r in recent:
        for k, v in r["languages"].items():
            mix[k] += v
    y0 = 104 + len(recent) * 78 + 18
    tot = sum(mix.values()) or 1
    palette = [TEAL, SKY, "#818CF8", AMBER, "#F472B6", MUTED]
    x = 20
    body += t(32, y0, "LANGUAGE MIX", 11, MUTED, 700, "mono", extra='letter-spacing="1.5"')
    lx = 160
    for j, (k, v) in enumerate(mix.most_common(5)):
        wpx = (W - 40) * v / tot
        body += f'<rect class="growx" {d(0.8+j*0.1)} x="{x:.1f}" y="{y0+12}" width="{wpx:.1f}" height="10" fill="{palette[j]}"/>'
        x += wpx
        body += f'<circle cx="{lx}" cy="{y0-4}" r="5" fill="{palette[j]}"/>' + t(lx + 10, y0, f"{k} {100*v/tot:.0f}%", 12, TEXT)
        lx += 26 + len(f"{k} {100*v/tot:.0f}%") * 7.2
    names = ", ".join(r["name"] for r in recent)
    return svg(W, H, body, f"Now building, from my commits in the last 30 days: {names}")


def gauge(cx, cy, score, label, delay):
    r = 34
    circ = 2 * 3.14159 * r
    col = TEAL if score >= 90 else AMBER if score >= 50 else RED
    off = circ * (1 - score / 100)
    return (
        f'<g class="rise" {d(delay)}>'
        f'<circle cx="{cx}" cy="{cy}" r="{r}" fill="none" stroke="{LINE}" stroke-width="7"/>'
        f'<circle cx="{cx}" cy="{cy}" r="{r}" fill="none" stroke="{col}" stroke-width="7" stroke-linecap="round" '
        f'stroke-dasharray="{circ:.1f}" stroke-dashoffset="{circ:.1f}" transform="rotate(-90 {cx} {cy})">'
        f'<animate attributeName="stroke-dashoffset" from="{circ:.1f}" to="{off:.1f}" dur="1.4s" begin="{delay+0.2:.2f}s" fill="freeze"/></circle>'
        + t(cx, cy + 8, score, 22, TEXT, 700, anchor="middle")
        + t(cx, cy + 60, label, 12, MUTED, 600, anchor="middle")
        + "</g>"
    )


def draw_pagespeed(ps, checked):
    W, H = 1000, 430
    body = frame(W, H, "LIVE PERFORMANCE", f"checked {checked}")
    body += t(32, 78, "Google PageSpeed Insights for my portfolio, checked once a day", 13, MUTED)
    labels = [("performance", "Performance"), ("accessibility", "Accessibility"),
              ("best-practices", "Best practices"), ("seo", "SEO")]
    for col, strat in enumerate(("mobile", "desktop")):
        x0 = 20 + col * 490
        s = ps[strat]
        body += (
            f'<rect x="{x0}" y="100" width="470" height="306" rx="14" fill="{BG}" stroke="{LINE}"/>'
            + t(x0 + 20, 130, strat.upper(), 12, TEAL, 700, "mono", extra='letter-spacing="2"')
        )
        for i, (k, lab) in enumerate(labels):
            body += gauge(x0 + 70 + i * 110, 190, s[k], lab, 0.3 + col * 0.2 + i * 0.1)
        metrics = [("First paint", s["fcp"]), ("Largest paint", s["lcp"]),
                   ("Layout shift", s["cls"]), ("Blocking time", s["tbt"])]
        for i, (lab, val) in enumerate(metrics):
            mx = x0 + 20 + (i % 2) * 225
            my = 300 + (i // 2) * 48
            body += (
                f'<rect x="{mx}" y="{my}" width="210" height="38" rx="8" fill="{PANEL}" stroke="{LINE}"/>'
                + t(mx + 12, my + 24, lab, 12, MUTED)
                + t(mx + 198, my + 24, val.replace("\u00a0", " "), 14, TEXT, 700, anchor="end")
            )
    return svg(W, H, body, "Live PageSpeed scores of my portfolio, mobile and desktop")


def draw_pagespeed_waiting():
    W, H = 1000, 150
    body = frame(W, H, "PORTFOLIO PERFORMANCE", "no scores yet")
    body += t(32, 96, "Google PageSpeed has not accepted a check of my portfolio yet. The scores appear here when it does.", 15, TEXT)
    return svg(W, H, body, "Portfolio performance: no PageSpeed scores yet")


# ----------------------------------------------------------- README blocks
def when(iso):
    return dt.date.fromisoformat(iso[:10]).strftime("%b %d, %Y").replace(" 0", " ")


def repo_link(full):
    name = full.split("/", 1)[1] if full.startswith(USER + "/") else full
    return f"[{name}](https://github.com/{full})"


def activity_md(events):
    rows, pushed = [], set()
    # GitHub's feed is not always in order, so sort it: newest first.
    for e in sorted(events, key=lambda e: e["created_at"], reverse=True):
        typ, repo, p = e["type"], e["repo"]["name"], e.get("payload", {})
        if repo == f"{USER}/{USER}" and typ == "PushEvent":
            continue
        day = e["created_at"][:10]
        text = None
        if typ == "PushEvent":
            n = p.get("size") or p.get("distinct_size") or len(p.get("commits") or [])
            text = (f"Pushed {n} commit{'s' if n != 1 else ''} to " if n else "Pushed to ") + repo_link(repo)
            key = ("push", repo, day)
        elif typ == "CreateEvent":
            kind = p.get("ref_type")
            text = f"Created repository {repo_link(repo)}" if kind == "repository" else f"Created {kind} `{p.get('ref')}` in {repo_link(repo)}"
            key = ("create", repo, day, p.get("ref"))
        elif typ == "ReleaseEvent":
            rel = p.get("release", {})
            text = f"Released [{rel.get('tag_name')}]({rel.get('html_url')}) of {repo_link(repo)}"
            key = ("rel", repo, rel.get("tag_name"))
        elif typ == "PullRequestEvent":
            pr = p.get("pull_request", {})
            act = "Merged" if p.get("action") == "closed" and pr.get("merged") else p.get("action", "").capitalize()
            text = f"{act} pull request [#{pr.get('number')}]({pr.get('html_url')}) in {repo_link(repo)}"
            key = ("pr", repo, pr.get("number"), act)
        elif typ == "IssuesEvent":
            iss = p.get("issue", {})
            text = f"{p.get('action', '').capitalize()} issue [#{iss.get('number')}]({iss.get('html_url')}) in {repo_link(repo)}"
            key = ("iss", repo, iss.get("number"), p.get("action"))
        elif typ == "PublicEvent":
            text, key = f"Made {repo_link(repo)} public", ("pub", repo)
        elif typ == "WatchEvent":
            text, key = f"Starred {repo_link(repo)}", ("star", repo)
        elif typ == "ForkEvent":
            text, key = f"Forked {repo_link(repo)}", ("fork", repo)
        if not text:
            continue
        if key[0] == "push":  # one row for each repository and day
            if key in pushed:
                continue
            pushed.add(key)
        rows.append({"text": text, "day": day})
        if len(rows) >= 8:
            break
    if not rows:
        return "_No public activity in the last 90 days._"
    out = ["| When | What |", "|---|---|"]
    out += [f"| {when(r['day'])} | {r['text']} |" for r in rows]
    return "\n".join(out)


def releases_md(rel):
    if not rel:
        return "_No releases yet. New releases from my repositories show up here on their own._"
    out = ["| Repository | Release | Date |", "|---|---|---|"]
    for r in rel[:5]:
        tag = r["tag"] + (" (pre-release)" if r["pre"] else "")
        out.append(f"| [{r['repo']}](https://github.com/{USER}/{r['repo']}) | [{tag}]({r['url']}) | {when(r['date'])} |")
    return "\n".join(out)


def fill(md, name, content):
    pat = re.compile(rf"(<!-- AUTO:{name}:START -->\n).*?(\n<!-- AUTO:{name}:END -->)", re.S)
    if not pat.search(md):
        log("marker missing:", name)
        return md
    return pat.sub(lambda m: m.group(1) + content + m.group(2), md)


# --------------------------------------------------------------------- main
def write(name, text):
    path = os.path.join(AUTO, name)
    old = open(path, encoding="utf-8").read() if os.path.exists(path) else None
    if old != text:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        log("wrote", name)


def main():
    os.makedirs(AUTO, exist_ok=True)
    state = json.load(open(STATE)) if os.path.exists(STATE) else {}
    fixture = os.environ.get("FIXTURE")
    if fixture:
        data = json.load(open(fixture))
        ps = data.get("pagespeed")
    else:
        data = fetch_all()
        ps = fetch_pagespeed(state)

    write("skyline.svg", draw_skyline(data["calendar"]))
    write("yearly.svg", draw_yearly(data["years"], data["repos"]))
    write("now-building.svg", draw_now(data["recent"], data["repos"]))

    if isinstance(ps, dict):
        write("pagespeed.svg", draw_pagespeed(ps, STAMP))
        state["pagespeed_at"] = NOW.isoformat()
        state["pagespeed"] = ps
        state.pop("pagespeed_error_at", None)
    elif ps is None:
        # When it began to fail. A new time on every run would make a commit every six hours.
        state.setdefault("pagespeed_error_at", NOW.isoformat())
        if not os.path.exists(os.path.join(AUTO, "pagespeed.svg")):
            write("pagespeed.svg", draw_pagespeed_waiting())
    if not fixture:
        with open(STATE, "w") as fh:
            json.dump(state, fh, indent=1, sort_keys=True)

    md = open(README, encoding="utf-8").read()
    new = fill(md, "ACTIVITY", activity_md(data["events"]))
    new = fill(new, "RELEASES", releases_md(data["releases"]))
    if new != md:
        open(README, "w", encoding="utf-8").write(new)
        log("README updated")
    if ps is None and os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as fh:
            fh.write("PageSpeed check failed this run; the last saved scores stay in place.\n")


if __name__ == "__main__":
    main()
