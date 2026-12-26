"""Operator entry points for project architecture. Nothing starts by default."""
import argparse
import json
from pathlib import Path

from .architecture import check, digest, epoch, instant, manifest, snapshot
from .architecture_adapter import dispatch, retained, settle
from .architecture_cadence import checkpoints, evaluate, ledger
from .architecture_evidence import raw_hash, validate
from .architecture_report import _validate_qa_observations, markdown, report
from .architecture_store import active, approve, journal, read_run, subjects
from .core import canonical, load, load_bytes, path_scope, require, string, strings


def register(sub):
    root = sub.add_parser("architecture", help="Advisory project audits with an approved baseline")
    actions = root.add_subparsers(dest="action", required=True)
    for action in ("validate", "approve", "freeze", "due", "run-if-due", "resume", "import",
                   "export", "report", "ledger", "follow-up"):
        p = actions.add_parser(action)
        p.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
        if action != "validate":
            p.add_argument("--db", required=True)
        if action in ("approve", "validate"):
            p.add_argument("--manifest", required=True)
        if action in ("approve", "follow-up"):
            p.add_argument("--owner", required=action == "approve")
            p.add_argument("--authority-ref", required=action == "approve")
        if action == "approve":
            p.add_argument("--approved-baseline", required=True)
        if action in ("freeze", "run-if-due", "resume", "import", "export", "report", "follow-up"):
            p.add_argument("--run-id", required=True)
        if action in ("freeze", "due", "run-if-due"):
            p.add_argument("--at", help="Trusted UTC evaluation instant, defaults to now")
            p.add_argument("--events", help="Offline paged merge discovery JSON")
            p.add_argument("--manual", action="store_true", default=action == "freeze")
            p.add_argument("--full", action="store_true", help="Request a fresh full sweep")
        if action in ("run-if-due", "resume"):
            p.add_argument("--review", default="review-sensei")
            p.add_argument("--cache", help="Optional Review-owned cache file")
        if action == "resume":
            p.add_argument("--retry-incomplete", action="store_true",
                           help="Retry a known partial or rejected invocation, never a lost one")
        if action in ("import", "export", "follow-up"):
            p.add_argument("--repo-id", required=True)
        if action == "import":
            p.add_argument("--receipt", required=True)
            p.add_argument("--report-digest", required=True, help="Independent Review report_digest")
        if action == "export":
            p.add_argument("--kind", choices=("request", "report"), required=True)
            p.add_argument("--output", required=True)
        if action == "report":
            p.add_argument("--previous")
            p.add_argument("--markdown", metavar="NEW_FILE")
            p.add_argument("--qa-observations", metavar="FILE",
                           help="Optional QA runtime attempt observations JSON (strictly separate from static bounds)")
        if action == "follow-up":
            p.add_argument("--finding", required=True)
            p.add_argument("--role", choices=("qa", "code"), required=True)
            p.add_argument("--path", action="append", required=True)
            p.add_argument("--objective", required=True)
            p.add_argument("--approve-sha256")
            p.add_argument("--output", required=True)


def write_new(path, data):
    with Path(path).open("xb") as stream:
        stream.write(data)
    return dict(output=path, sha256=raw_hash(data))


def followup(db, run, row, args):
    require(report(db, run["run_id"])["complete"], "incomplete", "Complete native coverage required.")
    m = run["manifest"]
    b = m["baseline"]
    native = retained(row)
    finding = next((f for f in native["findings"] if f["finding_id"] == args.finding), None)
    check(finding and finding["disposition"] == "confirmed_drift", "Choose confirmed native drift.")
    strings(args.path, "follow-up paths")
    string(args.objective, "objective")
    check(args.path == [finding["scope"]] and str(path_scope(args.path[0])) == args.path[0],
          "Only the exact subject path is eligible.")
    proposal = dict(project_id=b["project_id"], run_id=run["run_id"], role=args.role,
                    repository_id=args.repo_id, finding_id=args.finding, rule_id=finding["rule_id"],
                    paths=args.path, objective=args.objective, request_sha256=raw_hash(row["request"]),
                    report_sha256=row["raw_sha"], baseline_sha256=digest(b), vector_sha256=digest(run["snapshot"]))
    key = digest(proposal)
    envelope = dict(schema="sensei.manager.architecture.followup/1.0", proposal=proposal,
                    proposal_sha256=key, approval=None)
    if args.approve_sha256 is not None:
        string(args.authority_ref, "independent authority")
        check(key == args.approve_sha256 and args.owner == b["approved_by"], "Wrong proposal or owner.")
        # Verify the frozen decision at its own instant. A new owner decision
        # additionally requires that it still applies to the current subject.
        evaluated = run["evaluated_at"]
        request = json.loads(row["request"])
        check(request["evaluated_at"] == evaluated and epoch(b, evaluated) == run["expired"],
              "Inconsistent audit time.")
        validate(row["raw"], request, m["locations"], native["report_digest"])
        check(active(db) == m and snapshot(m) == (run["snapshot"], []),
              "Subject or policy changed. Reassess and reapprove.")
        check(epoch(b, instant()) == epoch(b, evaluated), "Exception policy changed. Reassess before approval.")
        envelope["approval"] = dict(owner=args.owner, authority_ref=args.authority_ref, proposal_sha256=key)
        prior = db.execute("SELECT envelope FROM followup WHERE proposal=?", (key,)).fetchone()
        check(not prior or prior[0] == canonical(envelope), "Conflicting authority.")
        db.execute("INSERT OR IGNORE INTO followup VALUES(?,?)", (key, canonical(envelope)))
    else:
        check(args.owner is None and args.authority_ref is None, "Approval requires a proposal digest.")
    return envelope


def execute(args):
    action = args.action
    if action in ("validate", "approve"):
        m = manifest(args.manifest)
        if action == "validate":
            pins, gaps = snapshot(m)
            return dict(baseline_digest=digest(m["baseline"]), snapshot=pins, gaps=gaps,
                        approval_required=True), 3 if gaps else 0
        with journal(args.db, create=True) as db:
            return approve(db, m, args.owner, args.authority_ref, args.approved_baseline), 0
    if action == "ledger":
        with journal(args.db, readonly=True) as db:
            last, full = checkpoints(db, active(db)["baseline"]["revision"])
            return dict(last_qualified=last and last["run_id"], last_full=full and full["run_id"],
                        **ledger(db)), 0
    if action in ("freeze", "due", "run-if-due"):
        with journal(args.db) as db:
            decision = evaluate(db, at=args.at, manual=args.manual, full=args.full, file=args.events,
                                name=getattr(args, "run_id", None))
        if action != "run-if-due" or not decision["due"]:
            if "run" in decision:
                decision["run"] = {k: v for k, v in decision["run"].items() if k != "manifest"}
            gaps = decision.get("discovery_gaps") or decision.get("run", decision).get("gaps")
            return decision, 3 if gaps else 0
    if action in ("export", "follow-up"):
        with journal(args.db, readonly=action == "export" or not args.approve_sha256) as db:
            run = read_run(db, args.run_id)
            row = subjects(db, run).get(args.repo_id)
            check(row, "Unknown repository.")
            if action == "export":
                if args.kind == "report":
                    check(retained(row), "No validated native receipt.")
                data = row["request" if args.kind == "request" else "raw"]
                return write_new(args.output, data), 0
            envelope = followup(db, run, row, args)
            # A failed exclusive export rolls back the journal insertion.
            return write_new(args.output, canonical(envelope)) | envelope, 0
    diagnostics = {}
    if action == "import":
        problem = settle(args.db, args.run_id, args.repo_id, load_bytes(args.receipt), args.report_digest)
        if problem:
            diagnostics["import_error"] = problem
    if action in ("run-if-due", "resume"):
        errors = dispatch(args.db, args.run_id, args.review, retry=getattr(args, "retry_incomplete", False),
                          cache=args.cache)
        if errors:
            diagnostics["settlement_errors"] = errors
    qa_obs = None
    if action == "report" and getattr(args, "qa_observations", None):
        qa_obs = _validate_qa_observations(load(args.qa_observations))
    with journal(args.db, readonly=True) as db:
        data = report(db, args.run_id, getattr(args, "previous", None), qa_observations=qa_obs)
    if action == "report" and args.markdown:
        write_new(args.markdown, markdown(data).encode())
    if action == "run-if-due":
        diagnostics["discovery_gaps"] = decision.get("discovery_gaps", [])
    ok = data["complete"] and not any(diagnostics.values())
    return data | diagnostics, 0 if ok else 3
