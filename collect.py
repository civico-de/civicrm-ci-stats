#!/usr/bin/env python3
"""Append finished Duderino test jobs and merged civicrm-core PRs to data/."""
import argparse
import csv
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path

BASE = "https://test.civicrm.org/duderino"
PULLS = "https://api.github.com/repos/civicrm/civicrm-core/pulls"
USER_AGENT = "civicrm-ci-stats"
PAUSE_SECONDS = 1.0
OPEN_BATCH_MAX_AGE = timedelta(days=3)
MAX_PULL_PAGES = 400
MAX_BACK_GAP = 300  # missing ids in a row that end a walk into the past
PARAMS = ("_job", "CIVIVER", "BLDTYPE", "BKPROF", "SUITE", "PATCH", "ORNERY")

JOB_FIELDS = [
    "batch_type", "batch_id", "task_id", "civiver", "pr", "bldtype", "bkprof", "suite", "ornery",
    "jenkins_job", "build_id", "outcome", "node", "image", "queued", "started", "completed",
    "duration", "wall", "passed", "failed", "skipped",
]
MERGE_FIELDS = ["number", "merged_at", "title"]
RUN_FIELDS = ["at", "mode", "first_id", "last_id", "batches", "jobs", "merges", "stopped_at_open", "abandoned", "error"]


class ParseError(Exception):
    """A Duderino page no longer has the structure this collector relies on."""


def text_of(page):
    page = re.sub(r"<(script|style)\b.*?</\1>", " ", page, flags=re.DOTALL | re.IGNORECASE)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", page))).strip()


def parse_all_jobs(page):
    """Return the newest batch id and the batch types listed on the all-jobs page."""
    found = re.findall(r"/duderino/batch/([\w.-]+)/(\d+)/\d+[\"']", page)
    if not found:
        raise ParseError("all-jobs: no batch links found")
    return max(int(batch) for _, batch in found), sorted({kind for kind, _ in found})


def parse_batch(page, kind, batch):
    """Return task ids, pending count, latest timestamp and PR of a batch page."""
    pattern = rf"/duderino/batch/{re.escape(kind)}/{batch}/(\d+)[\"']"
    tasks = sorted({int(task) for task in re.findall(pattern, page)})
    pending = re.search(r"Pending Jobs \((\d+)\)", text_of(page))
    stamps = re.findall(r"<ui-timestamp[^>]*\bvalue=[\"']([^\"']+)", page)
    if pending is None or not stamps or not tasks:
        raise ParseError(f"batch {kind}/{batch}: pending count, timestamp or task links not found")
    pr = re.search(r"civicrm-core/pull/(\d+)", page)
    latest = max(datetime.fromisoformat(stamp) for stamp in stamps)
    return {"tasks": tasks, "pending": int(pending.group(1)), "latest": latest, "pr": pr.group(1) if pr else ""}


class ParameterTable(HTMLParser):
    def __init__(self):
        super().__init__()
        self.params = None
        self.active = False
        self.row = []
        self.cell = None

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.row = []
        elif tag in ("td", "th"):
            self.cell = []

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self.cell is not None:
            self.row.append(" ".join("".join(self.cell).split()))
            self.cell = None
        elif tag == "tr":
            if self.row == ["Parameter", "Value"] and self.params is None:
                self.params = {}
                self.active = True
            elif self.active and len(self.row) == 2 and self.row[0] in PARAMS:
                self.params[self.row[0]] = self.row[1]
        elif tag == "table":
            self.active = False


def parse_params(page):
    table = ParameterTable()
    table.feed(page)
    table.close()
    if table.params is None:
        raise ParseError("task: parameter table not found")
    return table.params


def parse_task(page):
    """Return the task's parameters and the Jenkins detail record."""
    match = re.search(r'\{\s*"jenkinsJob".*?\}', html.unescape(page), flags=re.DOTALL)
    if match is None:
        # A task Jenkins never picked up shows only its queue entry, no build record.
        if re.search(r"Jenkins Queue ID : \d+", text_of(page)):
            return parse_params(page), {"status": "QUEUED"}
        raise ParseError("task: Jenkins detail record not found")
    try:
        details = json.loads(match.group(0))
    except json.JSONDecodeError as error:
        raise ParseError(f"task: Jenkins detail record is not JSON: {error}") from error
    if "status" not in details:
        raise ParseError("task: Jenkins detail record has no status")
    return parse_params(page), details


def parse_time(value):
    return datetime.fromisoformat(value.replace(" ", "T")).replace(tzinfo=UTC)


def job_row(kind, batch, task, pr, params, details):
    if not details.get("queued"):
        raise ParseError(f"batch {kind}/{batch}/{task}: no queued time")
    get = lambda key: "" if details.get(key) is None else details[key]
    wall = ""
    if details.get("started") and details.get("completed"):
        wall = int((parse_time(details["completed"]) - parse_time(details["started"])).total_seconds())
    return {
        "batch_type": kind, "batch_id": batch, "task_id": task, "civiver": params.get("CIVIVER", ""), "pr": pr,
        "bldtype": params.get("BLDTYPE", ""), "bkprof": params.get("BKPROF", ""), "suite": params.get("SUITE", ""),
        "ornery": params.get("ORNERY", ""), "jenkins_job": get("jenkinsJob"), "build_id": get("jenkinsBuildId"),
        "outcome": get("outcome"), "node": get("node"), "image": get("image"), "queued": get("queued"),
        "started": get("started"), "completed": get("completed"), "duration": get("duration"), "wall": wall,
        "passed": get("passCount"), "failed": get("failCount"), "skipped": get("skipCount"),
    }


def http_get(url, headers=None):
    """Return (status, body); a 404 is an answer, other HTTP errors raise."""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return 404, ""
        raise


def fetch_batch(fetch, kind, batch, pause):
    status, page = fetch(f"{BASE}/batch/{kind}/{batch}")
    pause()
    return None if status == 404 else parse_batch(page, kind, batch)


def find_batch(fetch, batch, kinds, pause):
    """Return (kind, batch info) for the first type that has this id, or None."""
    for kind in kinds:
        found = fetch_batch(fetch, kind, batch, pause)
        if found is not None:
            return kind, found
    return None


def list_kinds(fetch, seen_kinds, pause):
    """Return the newest batch id and the batch types to try, pull requests first."""
    status, page = fetch(f"{BASE}/all-jobs")
    pause()
    if status != 200:
        raise ParseError(f"all-jobs: HTTP {status}")
    head, listed = parse_all_jobs(page)
    return head, ["CiviCRM-PR"] + sorted((set(listed) | seen_kinds) - {"CiviCRM-PR"})


def collect_batch(fetch, kind, batch, info, pause, workers):
    def load(task):
        status, page = fetch(f"{BASE}/batch/{kind}/{batch}/{task}")
        pause()
        return task, status, page

    with ThreadPoolExecutor(workers) as pool:
        pages = list(pool.map(load, info["tasks"]))
    rows, unfinished = [], 0
    for task, status, page in pages:
        if status == 404:
            raise ParseError(f"batch {kind}/{batch}: listed task {task} returns 404")
        try:
            params, details = parse_task(page)
        except ParseError as error:
            raise ParseError(f"batch {kind}/{batch}/{task}: {error}") from error
        if details["status"] != "FINALIZED":
            print(f"note: {kind}/{batch}/{task} is {details['status']}", file=sys.stderr)
            unfinished += 1
            continue
        rows.append(job_row(kind, batch, task, info["pr"], params, details))
    return rows, unfinished


def walk(fetch, cursor, known, seen_kinds, max_batches, now, pause, workers):
    """Collect batches after the cursor; stop at the first batch that is still running."""
    head, kinds = list_kinds(fetch, seen_kinds, pause)
    result = {"rows": [], "batches": 0, "cursor": cursor, "stopped_at_open": "", "abandoned": 0, "error": ""}
    for batch in range(cursor + 1, head + 1):
        if batch in known:
            result["cursor"] = batch
            continue
        if result["batches"] >= max_batches:
            break
        hit = find_batch(fetch, batch, kinds, pause)
        if hit is not None:
            kind, found = hit
            fresh = now - found["latest"] < OPEN_BATCH_MAX_AGE
            if found["pending"] and fresh:
                result["stopped_at_open"] = batch
                break
            rows, unfinished = collect_batch(fetch, kind, batch, found, pause, workers)
            if unfinished and fresh:
                result["stopped_at_open"] = batch
                break
            result["abandoned"] += 1 if found["pending"] or unfinished else 0
            result["rows"] += rows
            result["batches"] += 1
            print(f"batch {batch}: {len(rows)} jobs, {result['batches']} batches so far", file=sys.stderr, flush=True)
        result["cursor"] = batch
    return result


def walk_back(fetch, start, known, seen_kinds, max_batches, max_gap, pause, workers):
    """Collect batches from start downwards; an error ends the walk and keeps what was collected."""
    _, kinds = list_kinds(fetch, seen_kinds, pause)
    result = {"rows": [], "batches": 0, "cursor": None, "stopped_at_open": "", "abandoned": 0, "error": ""}
    batch, gap = start, 0
    while batch > 0 and result["batches"] < max_batches and gap < max_gap:
        try:
            hit = None if batch in known else find_batch(fetch, batch, kinds, pause)
            gap = 0 if hit is not None or batch in known else gap + 1
            if hit is not None:
                kind, found = hit
                rows, unfinished = collect_batch(fetch, kind, batch, found, pause, workers)
                result["abandoned"] += 1 if found["pending"] or unfinished else 0
                result["rows"] += rows
                result["batches"] += 1 if rows else 0
                print(f"batch {batch}: {len(rows)} jobs, {result['batches']} batches so far", file=sys.stderr, flush=True)
        except (ParseError, OSError) as error:
            if not result["rows"]:
                raise
            result["error"] = f"{batch}: {error}"
            print(f"note: stopped at batch {result['error']}", file=sys.stderr)
            break
        batch -= 1
    if gap >= max_gap:
        print(f"note: no batch in the {max_gap} ids above {batch}, this looks like the start of the history", file=sys.stderr)
    return result


def fetch_merges(fetch, token, since):
    """Return merged master PRs updated since the given time, newest pages first."""
    merges = {}
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    for number in range(1, MAX_PULL_PAGES + 1):
        query = f"state=closed&base=master&sort=updated&direction=desc&per_page=100&page={number}"
        status, body = fetch(f"{PULLS}?{query}", headers)
        if status != 200:
            raise ParseError(f"pulls: HTTP {status}")
        try:
            pulls = json.loads(body)
        except json.JSONDecodeError as error:
            raise ParseError(f"pulls: response is not JSON: {error}") from error
        for pull in pulls:
            if pull["merged_at"]:
                merges[pull["number"]] = {"number": pull["number"], "merged_at": pull["merged_at"], "title": pull["title"]}
        if not pulls or datetime.fromisoformat(pulls[-1]["updated_at"]) < since:
            return list(merges.values())
    raise ParseError(f"pulls: more than {MAX_PULL_PAGES} pages since {since.isoformat()}")


def read_csv(path):
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def read_jobs(data_dir):
    return [row for path in sorted((data_dir / "jobs").glob("*.csv")) for row in read_csv(path)]


def append_jobs(data_dir, rows):
    """Store rows per month of their queue time, so that no file grows without limit."""
    months = defaultdict(list)
    for row in rows:
        months[row["queued"][:7]].append(row)
    (data_dir / "jobs").mkdir(parents=True, exist_ok=True)
    for month, part in months.items():
        append_csv(data_dir / "jobs" / f"{month}.csv", JOB_FIELDS, part)


def append_csv(path, fields, rows):
    is_new = not path.exists()
    with path.open("a", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fields, lineterminator="\n")
        if is_new:
            writer.writeheader()
        writer.writerows(rows)


def field_summary(rows):
    """Show what the parsed rows contain, so a dry run proves more than the row count."""
    return {
        "empty": {field: empty for field in JOB_FIELDS if (empty := sum(row[field] == "" for row in rows))},
        "types": dict(Counter(row["batch_type"] for row in rows)),
        "outcomes": dict(Counter(row["outcome"] for row in rows)),
        "versions": dict(Counter(row["civiver"] for row in rows)),
        "nodes": dict(Counter(row["node"] for row in rows)),
        "suites": dict(Counter(row["suite"] for row in rows)),
        "example": rows[0] if rows else None,
    }


def run(fetch, data_dir, start_id, max_batches, dry_run, token, pause, now, workers=1, back=False, max_gap=MAX_BACK_GAP):
    """Collect everything first, then write; forwards, any error leaves data/ untouched."""
    cursor_file = data_dir / "cursor.txt"
    if start_id is None and not cursor_file.exists() and not back:
        raise SystemExit("error: no data/cursor.txt yet, pass --start-id with the first batch id to collect")
    if token is None and not dry_run:
        raise SystemExit("error: GITHUB_TOKEN is required to read merged pull requests")
    jobs = read_jobs(data_dir)
    known = {int(job["batch_id"]) for job in jobs}
    kinds = {job["batch_type"] for job in jobs}
    if back:
        if start_id is None and not known:
            raise SystemExit("error: data/ is empty, pass --start-id with the batch id to walk down from")
        start = start_id if start_id is not None else min(known) - 1
        result = walk_back(fetch, start, known, kinds, max_batches, max_gap, pause, workers)
        ids = [int(row["batch_id"]) for row in result["rows"]] or [start]
        first_id, last_id, cursor = min(ids), max(ids), None
    else:
        cursor = start_id - 1 if start_id is not None else int(cursor_file.read_text(encoding="utf-8"))
        result = walk(fetch, cursor, known, kinds, max_batches, now, pause, workers)
        first_id, last_id = cursor + 1, result["cursor"]

    new_merges = []
    started = [parse_time(row["started"]) for row in result["rows"] if row["started"]]
    previous = [parse_time(job["started"]) for job in jobs if job["started"]]
    if (started or (back and previous)) and not dry_run:
        have = {merge["number"] for merge in read_csv(data_dir / "merges.csv")}
        boundary = previous if back else [max(previous)] if previous else []
        since = min(started + boundary) - timedelta(days=1)
        try:
            new_merges = [merge for merge in fetch_merges(fetch, token, since) if str(merge["number"]) not in have]
        except (ParseError, OSError) as error:
            if not back:
                raise
            result["error"] = f"merges: {error}"
            print(f"note: {result['error']}; the next walk reads them again", file=sys.stderr)

    summary = {
        "at": now.isoformat(timespec="seconds"), "mode": "back" if back else "forward", "first_id": first_id, "last_id": last_id,
        "batches": result["batches"], "jobs": len(result["rows"]), "merges": len(new_merges),
        "stopped_at_open": result["stopped_at_open"], "abandoned": result["abandoned"], "error": result["error"],
    }
    print(("dry run: " if dry_run else "") + json.dumps(summary))
    if dry_run:
        print(json.dumps(field_summary(result["rows"]), indent=1))
        return summary
    if result["cursor"] == cursor and not result["rows"] and not new_merges:
        return summary
    append_jobs(data_dir, result["rows"])
    append_csv(data_dir / "merges.csv", MERGE_FIELDS, sorted(new_merges, key=lambda merge: merge["number"]))
    append_csv(data_dir / "runs.csv", RUN_FIELDS, [summary])
    if not back:
        cursor_file.write_text(f"{result['cursor']}\n", encoding="utf-8")
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=Path(__file__).parent / "data")
    parser.add_argument("--start-id", type=int, help="first batch id, required until data/cursor.txt exists; with --back, the id to walk down from")
    parser.add_argument("--back", action="store_true", help="collect older batches below the oldest known one")
    parser.add_argument("--max-gap", type=int, default=MAX_BACK_GAP, help="with --back, missing ids in a row that end the walk")
    parser.add_argument("--max-batches", type=int, default=60, help="batches per run (19 to 49 requests each)")
    parser.add_argument("--workers", type=int, default=1, help="parallel task requests, for one-off backfills")
    parser.add_argument("--dry-run", action="store_true", help="print the counters and write nothing")
    args = parser.parse_args()
    try:
        run(http_get, args.data, args.start_id, args.max_batches, args.dry_run, os.environ.get("GITHUB_TOKEN"),
            lambda: time.sleep(PAUSE_SECONDS), datetime.now(UTC), args.workers, args.back, args.max_gap)
    except (ParseError, OSError) as error:
        print(f"error: {error}; nothing was written", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
