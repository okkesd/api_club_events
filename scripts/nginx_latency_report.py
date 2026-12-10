#!/usr/bin/env python3
"""Daily latency summary from the production nginx access log.

Reads the last 24h of nginx logs (on the server with --local, or from elsewhere
over SSH) and writes a Markdown report (plus the raw log, gzipped) to
reports/nginx-latency/. On the server, scripts/nginx-report-job.sh runs it daily
and stores the report for the admin panel (ops_reports.py).

Needs the `timed` log_format from the frontend repo's nginx.conf, which appends
`rt=$request_time urt=$upstream_response_time` to each line. Older lines
without timings are counted but left out of the latency figures.

The nginx container is recreated on every frontend deploy and its logs go with
it, so on deploy days the report only covers the time since the deploy; the
report says so when that happens.

Vulnerability scanners are left out of the latency figures and listed in their
own section: any request for a path the site never serves (SCANNER_PATH), any
444 (nginx dropped it), and every request from an IP that made such a probe.

The report also has a "Database" section built from the backend container's
`slow_query` / `db_heavy_request` log lines (query_timing.py in the backend).
Those lines are saved next to the report as <date>.backend-db.log.gz.

Usage:
    python3 scripts/nginx_latency_report.py --local      # on the server itself
    NGINX_REPORT_HOST=user@host python3 scripts/nginx_latency_report.py   # over SSH
    python3 scripts/nginx_latency_report.py --input FILE [--db-input FILE]
                                                         # summarize saved logs
"""

from __future__ import annotations

import argparse
import gzip
import os
import re
import subprocess
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_HOST = os.environ.get("NGINX_REPORT_HOST")
DEFAULT_KEY = os.environ.get("NGINX_REPORT_KEY", str(Path.home() / "ssh-key-2026-09-29.key"))
DEFAULT_OUT = REPO_ROOT / "reports" / "nginx-latency"
LOCAL_TZ = ZoneInfo("Europe/Istanbul")

SLOW_SECONDS = (1.0, 2.0)

LINE_RE = re.compile(
    r'^(?P<ip>\S+) \S+ \S+ \[(?P<time>[^\]]+)\] '
    r'"(?P<method>[A-Z]+) (?P<target>\S+) [^"]*" '
    r'(?P<status>\d{3}) (?P<bytes>\d+|-) "[^"]*" "[^"]*"'
    r'(?: "[^"]*")?'  # nginx:alpine's default format adds X-Forwarded-For
    r'(?: rt=(?P<rt>[\d.]+) urt=(?P<urt>\S+(?:, \S+)*))?\s*$'
)
STATIC_EXT = re.compile(r"\.(?:js|css|png|jpe?g|gif|webp|avif|svg|ico|woff2?|ttf|map|txt|xml|json|webmanifest)$")
# Paths the site never serves. Keep in step with the 444 locations in the
# frontend repo's nginx.conf.
SCANNER_PATH = re.compile(
    r"/\.(?!well-known/)"
    r"|\.(?:php\d?|phtml|aspx?|ashx|jsp|jspa|do|action|cgi|pl|env|ini|conf|cfg|bak|old|orig"
    r"|swp|sql|db|sqlite|zip|tar|t?gz|rar|7z|html?)$"
    r"|^/(?:wp-[^/]*|wordpress|phpmyadmin|pma|cgi-bin|vendor|boaform|mifs|hnap1|actuator|solr"
    r"|owa|ecp|autodiscover|ws|raw|socket\.io)(?:/|$)",
    re.I,
)
ID_SEGMENT = re.compile(r"^(?:\d+|[0-9a-f]{8}-[0-9a-f-]{27,}|[0-9a-f]{24,})$", re.I)


def fetch_logs(host: str | None, key: str, since: str) -> tuple[str, str, datetime | None]:
    """Return (access log text, backend DB log lines, nginx container start time)."""
    cmd = (
        f"docker inspect --format '{{{{.State.StartedAt}}}}' nginx; "
        f"echo ---DB---; docker logs --timestamps --since {since} backend 2>&1 "
        f"| grep -E 'slow_query|db_heavy_request' || true; "
        f"echo ---LOG---; docker logs --since {since} nginx 2>/dev/null"
    )
    # Without a host the docker commands run here, on the server.
    command = ["bash", "-c", cmd] if host is None else [
        "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20", "-i", key, host, cmd]
    result = subprocess.run(command, capture_output=True, text=True, timeout=300)
    if result.returncode != 0:
        sys.exit(f"{command[0]} failed ({result.returncode}): {result.stderr.strip()}")
    head, _, log = result.stdout.partition("---LOG---\n")
    head, _, db_log = head.partition("---DB---\n")
    started = None
    try:
        # Docker gives nanoseconds; Python wants at most microseconds.
        stamp = re.sub(r"(\.\d{6})\d*", r"\1", head.strip()).replace("Z", "+00:00")
        started = datetime.fromisoformat(stamp)
    except ValueError:
        pass
    return log, db_log, started


def category(path: str) -> str:
    if path.startswith("/_next/static/") or path.startswith("/_next/image") or STATIC_EXT.search(path):
        return "static"
    if path.startswith("/api/"):
        return "api"
    return "page"


def normalize(path: str) -> str:
    parts = [(":id" if ID_SEGMENT.match(p) else p) for p in path.split("/")]
    return "/".join(parts) or "/"


def upstream_seconds(urt: str | None) -> float | None:
    if not urt or urt == "-":
        return None
    nums = [float(x) for x in re.findall(r"[\d.]+", urt)]
    return sum(nums) if nums else None


def pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(1, round(p / 100 * len(ordered)))
    return ordered[min(rank, len(ordered)) - 1]


def ms(seconds: float | None) -> str:
    return "-" if seconds is None else f"{seconds * 1000:.0f}"


def is_probe(path: str, status: int) -> bool:
    return status == 444 or bool(SCANNER_PATH.search(path))


def parse(text: str):
    """Return (rows, untimed, unparsed, scanner IPs).

    Scanner IPs come from every parsed line, timed or not: most probes arrive on
    port 80 first, where the log has no timings.
    """
    rows, untimed, unparsed, scanners = [], 0, 0, set()
    for line in text.splitlines():
        m = LINE_RE.match(line)
        if not m:
            if line.strip():
                unparsed += 1
            continue
        path = m["target"].split("?", 1)[0]
        if is_probe(path, int(m["status"])):
            scanners.add(m["ip"])
        if m["rt"] is None:
            untimed += 1
            continue
        rows.append({
            "ip": m["ip"],
            "time": datetime.strptime(m["time"], "%d/%b/%Y:%H:%M:%S %z").astimezone(LOCAL_TZ),
            "method": m["method"],
            "target": m["target"],
            "path": path,
            "cat": category(path),
            "status": int(m["status"]),
            "rt": float(m["rt"]),
            "urt": upstream_seconds(m["urt"]),
        })
    for r in rows:
        r["scanner"] = r["ip"] in scanners
    return rows, untimed, unparsed, scanners


def stats_row(label: str, rows: list[dict]) -> str:
    rts = [r["rt"] for r in rows]
    slow = [sum(1 for v in rts if v >= s) for s in SLOW_SECONDS]
    errors = sum(1 for r in rows if r["status"] >= 500)
    return (
        f"| {label} | {len(rows)} | {ms(pct(rts, 50))} | {ms(pct(rts, 95))} | {ms(pct(rts, 99))} "
        f"| {ms(max(rts) if rts else 0)} | {slow[0]} | {slow[1]} | {errors} |"
    )


STATS_HEADER = (
    "| | Requests | p50 ms | p95 ms | p99 ms | Max ms | ≥1 s | ≥2 s | 5xx |\n"
    "|---|---:|---:|---:|---:|---:|---:|---:|---:|"
)


# `docker logs --timestamps` prefix, then the backend's own logging format:
# 2026-12-09T09:00:00.123456789Z 2026-12-09 09:00:00,123 - query_timing - WARNING - slow_query 312ms: SELECT ...
DB_STAMP = re.compile(r"^(?P<ts>\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)\S*\s")
SLOW_QUERY_RE = re.compile(r"slow_query (?P<ms>[\d.]+)ms: (?P<sql>.*)$")
HEAVY_RE = re.compile(
    r"db_heavy_request (?P<method>\S+) (?P<path>\S+) (?P<status>\d+) "
    r"queries=(?P<queries>\d+) db_ms=(?P<db_ms>[\d.]+) total_ms=(?P<total_ms>[\d.]+)"
)


def parse_db(text: str, since: datetime | None = None):
    """Return (slow queries, heavy requests) from backend log lines."""
    slow, heavy = [], []
    for line in text.splitlines():
        stamp = DB_STAMP.match(line)
        if since and stamp:
            at = datetime.fromisoformat(stamp["ts"]).replace(tzinfo=timezone.utc)
            if at < since:
                continue
        if m := SLOW_QUERY_RE.search(line):
            slow.append({"ms": float(m["ms"]), "sql": m["sql"].strip()})
        elif m := HEAVY_RE.search(line):
            heavy.append({
                "endpoint": f"{m['method']} {normalize(m['path'])}",
                "queries": int(m["queries"]),
                "db_ms": float(m["db_ms"]),
                "total_ms": float(m["total_ms"]),
            })
    return slow, heavy


def db_section(slow: list[dict], heavy: list[dict]) -> list[str]:
    out = ["", "## Database (backend query_timing)", ""]
    if not slow and not heavy:
        out.append("No slow queries or DB-heavy requests logged in this window "
                   "(also the case if the backend predates query_timing).")
        return out

    if slow:
        ms_values = [q["ms"] / 1000 for q in slow]
        out += [f"**Slow queries:** {len(slow)} · p50 {ms(pct(ms_values, 50))} ms "
                f"· p95 {ms(pct(ms_values, 95))} ms · max {ms(max(ms_values))} ms",
                "", "| Count | Avg ms | Max ms | SQL |", "|---:|---:|---:|---|"]
        by_sql = defaultdict(list)
        for q in slow:
            by_sql[q["sql"]].append(q["ms"])
        ranked = sorted(by_sql.items(), key=lambda item: (len(item[1]), max(item[1])), reverse=True)
        for sql, values in ranked[:10]:
            shown = sql if len(sql) <= 140 else sql[:137] + "..."
            shown = shown.replace("|", "\\|").replace("`", "'")
            out.append(f"| {len(values)} | {sum(values) / len(values):.0f} | {max(values):.0f} | `{shown}` |")

    if heavy:
        out += ["", f"**DB-heavy requests:** {len(heavy)}", "",
                "| Endpoint | Count | Avg queries | Max queries | Avg DB ms | Max DB ms | Avg total ms |",
                "|---|---:|---:|---:|---:|---:|---:|"]
        by_ep = defaultdict(list)
        for r in heavy:
            by_ep[r["endpoint"]].append(r)
        ranked = sorted(by_ep.items(), key=lambda item: sum(r["db_ms"] for r in item[1]), reverse=True)
        for ep, rs in ranked[:10]:
            n = len(rs)
            out.append(
                f"| `{ep}` | {n} | {sum(r['queries'] for r in rs) / n:.1f} | {max(r['queries'] for r in rs)} "
                f"| {sum(r['db_ms'] for r in rs) / n:.0f} | {max(r['db_ms'] for r in rs):.0f} "
                f"| {sum(r['total_ms'] for r in rs) / n:.0f} |"
            )
    return out


def build_report(all_rows, untimed, unparsed, window_start, window_end, started,
                 slow=(), heavy=()) -> str:
    fmt = "%Y-%m-%d %H:%M"
    rows = [r for r in all_rows if not r["scanner"]]
    probes = [r for r in all_rows if r["scanner"]]
    out = [
        f"# nginx latency report: {window_end.strftime('%Y-%m-%d')}",
        "",
        f"Window: {window_start.strftime(fmt)} → {window_end.strftime(fmt)} (Europe/Istanbul)",
        f"Timed requests: {len(rows)} · scanner requests (excluded): {len(probes)} "
        f"· lines without timings: {untimed} · unparsed lines: {unparsed}",
    ]
    if started and started.astimezone(LOCAL_TZ) > window_start:
        out.append(
            f"\n> **Partial day:** nginx was (re)started at "
            f"{started.astimezone(LOCAL_TZ).strftime(fmt)}; earlier logs were lost with the old container."
        )
    if not rows:
        out.append("\nNo timed requests in this window.")
        return "\n".join(out + db_section(list(slow), list(heavy)) + scanner_section(probes)) + "\n"

    out += ["", "## Overall", "", STATS_HEADER, stats_row("All", rows)]
    for cat in ("page", "api", "static"):
        subset = [r for r in rows if r["cat"] == cat]
        if subset:
            out.append(stats_row(cat, subset))

    dynamic = [r for r in rows if r["cat"] != "static"]
    out += ["", "## By hour (pages + API, static excluded)", "",
            STATS_HEADER.replace("| |", "| Hour |", 1)]
    by_hour = defaultdict(list)
    for r in dynamic:
        by_hour[r["time"].strftime("%m-%d %H:00")].append(r)
    for hour in sorted(by_hour):
        out.append(stats_row(hour, by_hour[hour]))

    out += ["", "## Slowest endpoints by p95 (pages + API, ≥3 requests)", "",
            "| Endpoint | Requests | p50 ms | p95 ms | Max ms | Avg upstream ms | 5xx |",
            "|---|---:|---:|---:|---:|---:|---:|"]
    by_ep = defaultdict(list)
    for r in dynamic:
        by_ep[f"{r['method']} {normalize(r['path'])}"].append(r)
    ranked = sorted(
        ((ep, rs) for ep, rs in by_ep.items() if len(rs) >= 3),
        key=lambda item: pct([r["rt"] for r in item[1]], 95), reverse=True,
    )
    for ep, rs in ranked[:15]:
        rts = [r["rt"] for r in rs]
        ups = [r["urt"] for r in rs if r["urt"] is not None]
        out.append(
            f"| `{ep}` | {len(rs)} | {ms(pct(rts, 50))} | {ms(pct(rts, 95))} | {ms(max(rts))} "
            f"| {ms(sum(ups) / len(ups) if ups else None)} | {sum(1 for r in rs if r['status'] >= 500)} |"
        )

    out += ["", "## 10 slowest requests", "",
            "| Time | Request | Status | Total ms | Upstream ms |",
            "|---|---|---:|---:|---:|"]
    for r in sorted(rows, key=lambda r: r["rt"], reverse=True)[:10]:
        target = r["target"] if len(r["target"]) <= 90 else r["target"][:87] + "..."
        out.append(
            f"| {r['time'].strftime('%H:%M:%S')} | `{r['method']} {target}` | {r['status']} "
            f"| {ms(r['rt'])} | {ms(r['urt'])} |"
        )

    errors = Counter(f"{r['status']} {r['method']} {normalize(r['path'])}" for r in rows if r["status"] >= 500)
    if errors:
        out += ["", "## 5xx responses", "", "| Response | Count |", "|---|---:|"]
        out += [f"| `{k}` | {v} |" for k, v in errors.most_common(15)]

    out += db_section(list(slow), list(heavy))
    out += scanner_section(probes)
    out += ["", "_Total = nginx `$request_time` (includes the client's network); "
            "upstream = time frontend/backend took to answer._"]
    return "\n".join(out) + "\n"


def scanner_section(probes: list[dict]) -> list[str]:
    if not probes:
        return []
    by_ip = defaultdict(list)
    for r in probes:
        by_ip[r["ip"]].append(r)
    rts = [r["rt"] for r in probes]
    out = ["", "## Scanners (excluded above)", "",
           f"{len(probes)} timed requests from {len(by_ip)} IPs · "
           f"p95 {ms(pct(rts, 95))} ms · dropped by nginx (444): {sum(1 for r in probes if r['status'] == 444)} "
           f"· client gave up (499): {sum(1 for r in probes if r['status'] == 499)}",
           "", "| IP | Requests | Max ms | Example |", "|---|---:|---:|---|"]
    for ip, rs in sorted(by_ip.items(), key=lambda item: len(item[1]), reverse=True)[:10]:
        example = next((r for r in rs if is_probe(r["path"], r["status"])), rs[0])["target"]
        example = example if len(example) <= 60 else example[:57] + "..."
        out.append(f"| {ip} | {len(rs)} | {ms(max(r['rt'] for r in rs))} | `{example}` |")
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--input", type=Path, help="summarize this saved log instead of fetching")
    ap.add_argument("--db-input", type=Path, help="with --input: saved backend DB log lines")
    ap.add_argument("--since", default="24h", help="docker logs --since window (default 24h)")
    ap.add_argument("--local", action="store_true", help="read the docker logs on this machine")
    ap.add_argument("--host", default=DEFAULT_HOST, help="SSH target (or NGINX_REPORT_HOST)")
    ap.add_argument("--key", default=DEFAULT_KEY)
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = ap.parse_args()

    window_end = datetime.now(timezone.utc).astimezone(LOCAL_TZ)
    def read(path: Path) -> str:
        opener = gzip.open if path.suffix == ".gz" else open
        with opener(path, "rt") as f:
            return f.read()

    if args.input:
        text, started = read(args.input), None
        db_text = read(args.db_input) if args.db_input else ""
    else:
        if not args.local and not args.host:
            ap.error("give --local, --host or NGINX_REPORT_HOST")
        text, db_text, started = fetch_logs(None if args.local else args.host, args.key, args.since)

    rows, untimed, unparsed, _ = parse(text)
    if args.input and rows:
        window_start, window_end = rows[0]["time"], rows[-1]["time"]
    else:
        hours = int(args.since[:-1]) if args.since.endswith("h") else 24
        window_start = window_end - timedelta(hours=hours)

    slow, heavy = parse_db(db_text, window_start.astimezone(timezone.utc))

    args.out.mkdir(parents=True, exist_ok=True)
    stem = window_end.strftime("%Y-%m-%d")
    report = args.out / f"{stem}.md"
    report.write_text(build_report(rows, untimed, unparsed, window_start, window_end, started,
                                   slow, heavy))
    if not args.input:
        with gzip.open(args.out / f"{stem}.access.log.gz", "wt") as f:
            f.write(text)
        with gzip.open(args.out / f"{stem}.backend-db.log.gz", "wt") as f:
            f.write(db_text)
    print(report)


if __name__ == "__main__":
    main()
