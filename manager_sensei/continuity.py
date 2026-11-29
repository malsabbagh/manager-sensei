"""Complete the fixed continuity step with a fresh installed Manager process."""
from pathlib import Path

from .core import closed, parse
from .native import check, invoke

COMPONENT = "manager-sensei"


def prepare(h, settings, root, journal):
    closed(settings, [], "continuity dispatch")
    check(h["profile_ref"] == "cli:manager-sensei" and h["task"]["required_capabilities"] == ["prove_continuity"]
          and h["candidate"], "Use the fixed Manager continuity task on the final candidate.")
    return {"run_ref": str(root)}


def launch(h, journal):
    pass


def observe(h, journal, evidence):
    n = h["native"]
    code, raw = invoke(n["tool"], ["report", "--db", journal.path], n["root"])
    envelope = parse(raw)
    check(code == 0 and envelope["schema"] == "sensei.manager.command/1.0" and envelope["ok"] is True
          and envelope["command"] == "report", "The fresh Manager process could not read retained evidence.")
    report = envelope["data"]
    check(report["workflow_id"] == h["workflow_id"] and report["behavior_digest"] == h["behavior_digest"]
          and report["candidate"] == h["candidate"]
          and [op["operation_id"] for op in report["unresolved_operations"]] == [h["operation_id"]],
          "Fresh-process report has another candidate or an open operation.")
    completed = {row["role"] for row in report["tasks"] if row["state"] == "passed" and row["receipt"]["candidate"] == h["candidate"]}
    check({"code", "review", "qa"} <= completed, "Independent native candidate evidence is incomplete.")
    evidence.add("resume_receipt", raw, Path(n["root"]) / "report.stdout")
    return evidence.receipt("passed", "Fresh Manager process recovered the same candidate and native verdicts.",
                            candidate=h["candidate"], criteria=dict.fromkeys(h["task"]["acceptance"], "passed"))
