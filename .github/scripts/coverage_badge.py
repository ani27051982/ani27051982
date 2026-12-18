#!/usr/bin/env python3
"""Read a coverage report, enforce a minimum, and write a coverage badge.

Usage:
  python3 .github/scripts/coverage_badge.py --report coverage.xml --name dsa-python
  python3 .github/scripts/coverage_badge.py --report target/site/jacoco/jacoco.xml --name api
  python3 .github/scripts/coverage_badge.py --percent 93.4 --name r-tutorials
  python3 .github/scripts/coverage_badge.py --group java --name java --label "java coverage (lowest)" --out DIR

Reads line coverage from Cobertura XML (pytest-cov, coverage.py, cargo-llvm-cov,
cargo-tarpaulin), JaCoCo XML, LCOV (c8, nyc, jest, covr), Istanbul
json-summary, or a Go cover profile. Several --report files are merged.
With --group, the figure is the lowest of the <group>--*.json badges in --out.
Writes <out>/<name>.json (a shields.io endpoint file) and <out>/<name>.svg,
adds a line to the GitHub job summary, and exits 1 when coverage is below
--fail-under (default 90).

Author: Animesh Kumar Dubey
"""
import argparse
import json
import os
import re
import sys
import xml.etree.ElementTree as ET


def _cobertura(root):
    # Count each source line once. Some tools (cargo-llvm-cov) list a line
    # under both <class><lines> and <methods><method><lines>, so read the
    # class-level lines and key them by file and line number.
    lines = {}
    classes = list(root.iter("class"))
    if classes:
        for cls in classes:
            fname = cls.get("filename", cls.get("name", ""))
            for line in cls.findall("lines/line"):
                key = (fname, line.get("number"))
                hit = int(float(line.get("hits", "0"))) > 0
                lines[key] = lines.get(key, False) or hit
    else:
        for i, line in enumerate(root.iter("line")):
            lines[i] = int(float(line.get("hits", "0"))) > 0
    covered, total = sum(lines.values()), len(lines)
    if total == 0 and root.get("lines-valid"):
        return int(root.get("lines-covered", 0)), int(root.get("lines-valid", 0))
    return covered, total


def _jacoco(root):
    for counter in root.findall("counter"):
        if counter.get("type") == "LINE":
            missed, covered = int(counter.get("missed")), int(counter.get("covered"))
            return covered, covered + missed
    return 0, 0


def _lcov(text):
    found = hit = 0
    for line in text.splitlines():
        if line.startswith("LF:"):
            found += int(line[3:])
        elif line.startswith("LH:"):
            hit += int(line[3:])
    return hit, found


def _go(text):
    blocks = {}
    for line in text.splitlines()[1:]:
        m = re.match(r"^(.+:\d+\.\d+,\d+\.\d+) (\d+) (\d+)$", line.strip())
        if m:
            key, stmts, count = m.group(1), int(m.group(2)), int(m.group(3))
            prev = blocks.get(key, (stmts, 0))
            blocks[key] = (stmts, max(prev[1], count))
    total = sum(s for s, _ in blocks.values())
    covered = sum(s for s, c in blocks.values() if c > 0)
    return covered, total


def read_report(path):
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    stripped = text.lstrip()
    if stripped.startswith("mode:"):
        return _go(text)
    if stripped.startswith("{"):
        data = json.loads(text)
        lines = data["total"]["lines"]
        return int(lines["covered"]), int(lines["total"])
    if stripped.startswith("<") :
        root = ET.fromstring(re.sub(r"<!DOCTYPE[^>]*>", "", text, count=1))
        if root.tag == "report":
            return _jacoco(root)
        if root.tag == "coverage":
            return _cobertura(root)
        raise SystemExit(f"{path}: unknown XML coverage format <{root.tag}>")
    if "LF:" in text or "SF:" in text:
        return _lcov(text)
    raise SystemExit(f"{path}: unknown coverage format")


def color(pct):
    if pct >= 95:
        return "brightgreen", "#4c1"
    if pct >= 90:
        return "green", "#97ca00"
    if pct >= 80:
        return "yellowgreen", "#a4a61d"
    if pct >= 70:
        return "yellow", "#dfb317"
    if pct >= 60:
        return "orange", "#fe7d37"
    return "red", "#e05d44"


def _width(text):
    return int(len(text) * 6.5 + 10)


def svg(label, message, hex_color):
    lw, mw = _width(label), _width(message)
    w = lw + mw
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="20" role="img" '
        f'aria-label="{label}: {message}"><title>{label}: {message}</title>'
        '<linearGradient id="s" x2="0" y2="100%"><stop offset="0" stop-color="#bbb" stop-opacity=".1"/>'
        '<stop offset="1" stop-opacity=".1"/></linearGradient>'
        f'<clipPath id="r"><rect width="{w}" height="20" rx="3" fill="#fff"/></clipPath>'
        f'<g clip-path="url(#r)"><rect width="{lw}" height="20" fill="#555"/>'
        f'<rect x="{lw}" width="{mw}" height="20" fill="{hex_color}"/>'
        f'<rect width="{w}" height="20" fill="url(#s)"/></g>'
        '<g fill="#fff" text-anchor="middle" font-family="Verdana,Geneva,DejaVu Sans,sans-serif" font-size="11">'
        f'<text x="{lw / 2}" y="15" fill="#010101" fill-opacity=".3">{label}</text>'
        f'<text x="{lw / 2}" y="14">{label}</text>'
        f'<text x="{lw + mw / 2}" y="15" fill="#010101" fill-opacity=".3">{message}</text>'
        f'<text x="{lw + mw / 2}" y="14">{message}</text></g></svg>\n'
    )


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--report", action="append", default=[], help="coverage report (repeatable)")
    p.add_argument("--percent", type=float, help="use this percentage instead of a report")
    p.add_argument("--name", required=True, help="badge file name, e.g. dsa-python")
    p.add_argument("--label", default="coverage")
    p.add_argument("--fail-under", type=float, default=90.0)
    p.add_argument("--out", default=".coverage-badges")
    p.add_argument("--group", help="write <out>/<name>.* with the lowest figure among <out>/<group>--*.json")
    args = p.parse_args(argv)

    if args.group:
        figures = []
        prefix = f"{args.group}--"
        for fname in sorted(os.listdir(args.out)):
            if fname.startswith(prefix) and fname.endswith(".json"):
                with open(os.path.join(args.out, fname), encoding="utf-8") as fh:
                    figures.append(float(json.load(fh)["message"].rstrip("%")))
        if not figures:
            print(f"No badges for group {args.group}.", file=sys.stderr)
            return 1
        args.percent = min(figures)

    if args.percent is not None:
        pct = args.percent
    else:
        if not args.report:
            p.error("give --report or --percent")
        covered = total = 0
        for path in args.report:
            c, t = read_report(path)
            covered, total = covered + c, total + t
        if total == 0:
            print("No measurable lines in the coverage report(s).", file=sys.stderr)
            return 1
        pct = 100.0 * covered / total

    pct = int(pct * 10) / 10  # round down, so 89.99 never shows as 90.0
    message = f"{pct:g}%"
    name_color, hex_color = color(pct)
    os.makedirs(args.out, exist_ok=True)
    with open(os.path.join(args.out, f"{args.name}.json"), "w", encoding="utf-8") as fh:
        json.dump({"schemaVersion": 1, "label": args.label, "message": message, "color": name_color}, fh)
        fh.write("\n")
    with open(os.path.join(args.out, f"{args.name}.svg"), "w", encoding="utf-8") as fh:
        fh.write(svg(args.label, message, hex_color))

    ok = pct >= args.fail_under
    verdict = "meets" if ok else "is below"
    line = f"{args.name}: line coverage {message} {verdict} the {args.fail_under:g}% minimum"
    print(line)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(f"- {'✅' if ok else '❌'} {line}\n")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
