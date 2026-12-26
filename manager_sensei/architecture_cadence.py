"""External ticks, never a scheduler. Discovery and qualification are independent."""
import calendar
import os
import re
import subprocess
from datetime import datetime, timedelta

from .architecture import OID, branch, check, epoch, git, instant, snapshot
from .architecture_store import active, freeze, lookup, read_run, subjects
from .core import Refusal, closed, load, parse, require


def validate_cadence(c, repos):
    check(type(c) is dict and c.keys() <= {"every", "calendar", "full", "github", "since"},
          "Unknown cadence option.")
    for key in ("calendar", "full"):
        if key in c:
            check(c[key] in ("weekly", "monthly"), "Expected weekly or monthly cadence.")
    if "every" in c:
        check(type(c["every"]) is int and c["every"] > 0, "Expected positive PR threshold.")
        check("since" in c, "Merge enrollment requires a UTC lower bound.")
        check(c["since"] is not None, "Expected UTC enrollment instant.")
        instant(c["since"])
    else:
        check(not {"github", "since"}.intersection(c), "Merge enrollment requires every.")
    if "github" in c:
        closed(c["github"], repos, "GitHub repository mapping")
        slugs = c["github"].values()
        check(all(re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", slug) for slug in slugs)
              and len(set(s.lower() for s in slugs)) == len(repos), "Invalid GitHub mapping.")


def window(period, at):
    """Latest scheduled boundary, Monday or last day of month at 00:00 UTC."""
    day = datetime.fromisoformat(at).date()
    if period == "weekly":
        day -= timedelta(days=day.weekday())
    elif day.day != calendar.monthrange(day.year, day.month)[1]:
        day = day.replace(day=1) - timedelta(days=1)
    return day.isoformat() + "T00:00:00Z"


def ancestor(path, oid, head):
    try:
        git(path, "merge-base", "--is-ancestor", oid, head)
        return True
    except Refusal:
        return False


def github_pages(slug):
    """Rescan closed PRs, including delayed events older than the high water mark."""
    # Keep gh's normal credentials and PATH, independent of the caller's
    # Git repository or Python interpreter configuration.
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "PYTHON"))}
    pages = []
    for n in range(1, 10001):
        url = f"repos/{slug}/pulls?state=closed&sort=created&direction=asc&per_page=100&page={n}"
        query = "[.[] | {number,state,base:.base.ref,merged_at,merge_commit_sha}]"
        raw = subprocess.check_output(["gh", "api", url, "--jq", query], timeout=60, env=env,
                                      stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
        rows = parse(raw)
        check(type(rows) is list and len(rows) <= 100, "Invalid merge page.")
        pages.append(dict(page=n, more=len(rows) == 100, items=rows))
        if len(rows) < 100:
            return pages
    raise Refusal("pagination_gap", "Merge scan exceeded the page limit.")


def events(pages, default, since):
    check(type(pages) is list and pages, "Missing merge pages.")
    results = {}
    for n, page in enumerate(pages, 1):
        closed(page, ("page", "more", "items"), "merge page")
        check(type(page["page"]) is int and page["page"] == n and page["more"] is (n < len(pages))
              and type(page["items"]) is list, "Incomplete merge page sequence.")
        for row in page["items"]:
            closed(row, ("number", "state", "base", "merged_at", "merge_commit_sha"), "pull request")
            check(row["state"] in ("open", "closed") and isinstance(row["base"], str), "Invalid PR state.")
            if row["state"] != "closed" or row["merged_at"] is None or row["base"] != default:
                continue
            if instant(row["merged_at"]) < since:
                continue
            number = row["number"]
            oid = row["merge_commit_sha"]
            check(type(number) is int and 0 < number < 2**63 and OID.fullmatch(oid), "Unprovable merge.")
            value = (oid, row["merged_at"])
            check(results.setdefault(number, value) == value, "Conflicting merge identity.")
    return results


def discover(db, m, vector, file):
    c = m["cadence"]
    if "every" not in c:
        check(not file, "Merge discovery requires opt-in.")
        return []
    feed = None
    feed_error = None
    if file:
        try:
            feed = load(file)
            closed(feed, ("schema", "repositories"), "merge discovery")
            check(feed["schema"] == "sensei.manager.merges/1.0", "Unknown merge format.")
            feed = feed["repositories"]
            check(type(feed) is dict, "Expected a per-repository merge export.")
        except OSError:
            feed_error = "merge_export_unreadable"
        except Refusal:
            feed_error = "merge_export_malformed"
    heads = {r["repo_id"]: r["commit"] for r in vector}
    gaps = []
    for repo in m["baseline"]["repositories"]:
        rid = repo["repo_id"]
        old = db.execute("SELECT * FROM discovery WHERE repo=?", (rid,)).fetchone()
        previous = old["head"] if old else None
        cursor = old["cursor"] if old else None
        head = heads.get(rid)
        problem = None
        try:
            if feed_error:
                raise Refusal(feed_error, "Cannot use the supplied merge export.")
            if file:
                require(rid in feed, "merge_export_missing_repository", "Missing enrolled repository.")
                pages = feed[rid]
            elif "github" in c:
                pages = github_pages(c["github"][rid])
            else:
                raise Refusal("merge_export_required", "Offline enrollment requires --events FILE.")
            rows = events(pages, branch(repo["default_ref"]), c["since"])
            for number, (oid, merged) in rows.items():
                db.execute("INSERT OR IGNORE INTO merge_event VALUES(?,?,?,?,NULL)", (rid, number, oid, merged))
                stored = db.execute("SELECT oid,merged FROM merge_event WHERE repo=? AND number=?",
                                    (rid, number)).fetchone()
                check(tuple(stored) == (oid, merged), "Conflicting retained merge.")
            cursor = max([cursor or c["since"]] + [v[1] for v in rows.values()])
            if not head or previous and not ancestor(m["locations"][rid], previous, head):
                problem = "history_reconciliation"
        except Refusal as exc:
            problem = exc.code if exc.code.startswith("merge_export_") else "merge_discovery_incomplete"
        except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError):
            problem = "merge_discovery_incomplete"
        if problem:
            gaps.append(dict(repo_id=rid, reason=problem))
        db.execute("INSERT OR REPLACE INTO discovery VALUES(?,?,?,?)",
                   (rid, cursor, previous if problem else head, problem))
    return gaps


def ledger(db):
    return dict(discovery=[dict(r) for r in db.execute("SELECT * FROM discovery ORDER BY repo")],
                merges=[dict(r) for r in db.execute("SELECT * FROM merge_event ORDER BY repo,number")])


def included(db, run):
    m = run["manifest"]
    heads = {r["repo_id"]: r["commit"] for r in run["snapshot"]}
    for row in db.execute("SELECT * FROM merge_event WHERE covered_by IS NULL ORDER BY repo,number"):
        rid = row["repo"]
        if (rid in heads and "every" in m["cadence"] and row["merged"] >= m["cadence"]["since"]
                and ancestor(m["locations"][rid], row["oid"], heads[rid])):
            yield rid, row["number"]


def qualify(db, run):
    """Called atomically with last receipt. Never consume by discovery time."""
    if run["gaps"] or any(row["state"] != "complete" for row in subjects(db, run).values()):
        return
    name = run["run_id"]
    db.execute("UPDATE audit SET qualified=1 WHERE run=?", (name,))
    if active(db) != run["manifest"]:
        return
    for rid, number in list(included(db, run)):
        db.execute("UPDATE merge_event SET covered_by=? WHERE repo=? AND number=?", (name, rid, number))
    if run["mode"] == "full":
        for p in run["snapshot"]:
            db.execute("""UPDATE discovery SET problem=NULL,head=?
                          WHERE repo=? AND problem='history_reconciliation'""", (p["commit"], p["repo_id"]))


def checkpoints(db, revision):
    last = full = None
    for row in db.execute("""SELECT run FROM audit WHERE revision=? AND qualified=1
                             ORDER BY evaluated DESC,rowid DESC""", (revision,)):
        run = read_run(db, row["run"])
        last = last or run
        if run["mode"] == "full":
            full = run
            break
    return last, full


def evaluate(db, *, at, manual=False, full=False, file=None, name=None):
    if name and (existing := lookup(db, name)):
        return dict(due=True, replay=True, run=existing)
    m = active(db)
    b, c = m["baseline"], m["cadence"]
    at = instant(at)
    vector, gaps = snapshot(m)
    problems = discover(db, m, vector, file)
    run = dict(run_id=name, manifest=m, snapshot=vector, gaps=gaps, evaluated_at=at,
               expired=epoch(b, at), reasons=[], mode="incremental")
    last, sweep = checkpoints(db, b["revision"])
    require(not last or last["evaluated_at"] <= at, "stale_tick", "Tick predates the qualified checkpoint.")
    reasons = run["reasons"]
    if manual or full:
        reasons.append("manual")
    if c and last and last["expired"] != run["expired"]:
        reasons.append("exception_expiry")
    for key, previous in (("calendar", last), ("full", sweep)):
        if key in c and (not previous or previous["evaluated_at"] < window(c[key], at)):
            reasons.append(key)
    if any(g["reason"] == "history_reconciliation" for g in problems):
        reasons.append("history_reconciliation")
    if full or "full" in reasons or "history_reconciliation" in reasons:
        run["mode"] = "full"
    pending = list(included(db, run)) if "every" in c else []
    if "every" in c and len(pending) >= c["every"]:
        reasons.append("threshold")
    result = dict(due=bool(reasons), reasons=reasons, mode=run["mode"], eligible=pending,
                  discovery_gaps=problems, gaps=gaps, snapshot=vector,
                  last_qualified=last and last["run_id"], last_full=sweep and sweep["run_id"],
                  **ledger(db))
    if not name or not reasons:
        return result
    # A concurrent tick can share a reservation, never a stale exception epoch
    # or an already-settled partial. A full sweep may satisfy an incremental tick.
    for row in db.execute("SELECT run,qualified FROM audit WHERE revision=? ORDER BY rowid DESC",
                          (b["revision"],)):
        prior = read_run(db, row["run"])
        if prior["snapshot"] != vector or prior["gaps"] != gaps or prior["expired"] != run["expired"]:
            continue
        if run["mode"] == "full" and prior["mode"] != "full":
            continue
        states = {s["state"] for s in subjects(db, prior).values()}
        if row["qualified"] and prior["evaluated_at"] == at or (
                states & {"ready", "reserved", "unsupported"} and not states & {"invalid", "partial"}
                and not gaps and all(k not in reasons or prior["evaluated_at"] >= window(c[k], at)
                                     for k in ("calendar", "full"))):
            db.execute("INSERT INTO alias VALUES(?,?)", (name, prior["run_id"]))
            return result | dict(run=prior, replay=True)
        break
    return result | dict(run=freeze(db, run), replay=False)
