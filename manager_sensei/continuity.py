"""Complete the fixed continuity step with a fresh installed Manager process."""
from pathlib import Path

from .core import closed, parse
from .native import check, fields, invoke

COMPONENT = "manager-sensei"


def prepare(h, settings, root, journal):
    # All authority and dependencies come from the journal. This adapter has no settings.
    closed(settings, [], "continuity dispatch")
    check(h["profile_ref"] == "cli:manager-sensei" and h["task"]["required_capabilities"] == ["prove_continuity"]
          and h["task"]["acceptance"] == ["continuity"] and h["candidate"],
          "Use the fixed Manager continuity criterion on the final candidate.")
    return {"run_ref": str(root)}


def launch(h, journal):
    """Dispatch already committed the intent. Continuity has only a read-only observation."""


def observe(h, journal, evidence):
    n = h["native"]
    code, raw = invoke(n["tool"], ["report", "--db", journal.path], n["root"])
    envelope = parse(raw)
    check(code == 0 and type(envelope) is dict and envelope.get("schema") == "sensei.manager.command/1.0"
          and envelope.get("ok") is True and envelope.get("command") == "report",
          "The fresh Manager process could not read retained evidence.")
    report = fields(envelope.get("data"), ("schema", "workflow_id", "behavior_digest", "candidate",
                                           "unresolved_operations", "tasks"), "Manager continuity report")
    pending = report["unresolved_operations"]
    check(report["schema"] == "sensei.manager.report/1.0" and report["workflow_id"] == h["workflow_id"]
          and report["behavior_digest"] == h["behavior_digest"]
          and report["candidate"] == h["candidate"]
          and type(pending) is list and len(pending) == 1 and isinstance(pending[0], dict)
          and pending[0].get("operation_id") == h["operation_id"] and pending[0].get("task_id") == h["task_id"],
          "Fresh-process report has another candidate or an open operation.")
    completed = {}
    check(type(report["tasks"]) is list, "Incomplete continuity task inventory.")
    for row in report["tasks"]:
        fields(row, ("task_id", "role", "state", "receipt"), "continuity task")
        if row["state"] != "passed":
            continue
        receipt = fields(row["receipt"], ("candidate", "state", "effects", "obligations", "handoff_operation_id",
                                          "component_run_ref", "task_id"), "passed task receipt")
        native = fields(row.get("native_operation"), ("operation_id", "component_run_ref"), "passed native operation")
        check(receipt["state"] == "passed" and receipt["effects"] == "confirmed" and receipt["obligations"] == []
              and receipt["task_id"] == row["task_id"] and receipt["handoff_operation_id"] == native["operation_id"]
              and receipt["component_run_ref"] == native["component_run_ref"], "Conflicting native continuity evidence.")
        if receipt["candidate"] == h["candidate"]:
            completed[row["task_id"]] = row["role"]
    check("code" in completed.values()
          and {completed.get(task) for task in h["task"]["dependencies"]} == {"review", "qa"},
          "Independent native candidate evidence is incomplete.")
    evidence.add("resume_receipt", raw, Path(n["root"]) / "report.stdout")
    return evidence.receipt("passed", "Fresh Manager process recovered the same candidate and native verdicts.",
                            candidate=h["candidate"], criteria={"continuity": "passed"})
