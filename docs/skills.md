# Standalone ManagerSensei Agent Skills

ManagerSensei ships two self-contained agent skills under `.agents/skills/`. Each folder works on its own in any target project with only `manager-sensei` (Python 3.11+) installed—no companion skill, peer Sensei CLI, source checkout, or shared method pack is required.

## Supported jobs

| Skill folder | Job | Example prompts |
| --- | --- | --- |
| `.agents/skills/manager-sensei-plan/` | Turn a feature request, PRD, business requirement, or bounded bug request into a validated, editable plan with phases, stories, interfaces, write scopes, observable acceptance criteria, and early QA check bindings. Ends before journal admission, approval, dispatch, or implementation. | "Turn this PRD into a ManagerSensei plan and show me the decisions I still need to make." / "Build a single-story initiative plan and verify every criterion binds a trusted QA profile." |
| `.agents/skills/manager-sensei-operate/` | Inspect an existing v0, v1, or v2 journal (`status`, `report`, `events`, `initiative status`), run explicitly authorized handoff transitions, reconcile interrupted or unknown-effect operations, and evaluate fixed or scoped gates (`story:ID`, `feature:ID`, `phase:ID`, `pre-merge`, `release`, `initiative`). | "Where did this initiative stop, and can we ship?" / "Reconcile the interrupted handoff in `initiative.sqlite` without double-charging allowances." |

## Prerequisites

- Python 3.11+ and the `manager-sensei` CLI installed in the active environment (`manager-sensei --version`, `manager-sensei capabilities --json`).
- No peer Sensei CLI (`code-sensei`, `review-sensei`, `qa-sensei`), provider credentials, or network access is required for planning, journal readback, recovery, or scoped gate inspection.
- When an explicitly authorized native dispatch requires a missing peer CLI, Manager refuses before reservation (`native_evidence`, exit `3`) and leaves the journal unchanged.

## Install from a reviewed revision

Copy only the individual skill folder you need from a reviewed `manager-sensei` commit SHA into the target project's `.agents/skills/`. Do not install globally and do not change editor or agent settings.

```sh
REVIEWED_SHA=$(git -C "$MANAGER_REPO" rev-parse HEAD)
SKILL=manager-sensei-plan   # or manager-sensei-operate
SRC="$MANAGER_REPO/.agents/skills/$SKILL"
DST="$TARGET_PROJECT/.agents/skills/$SKILL"

if [ -e "$DST" ]; then
  echo "Destination exists; compare before changing:"
  diff -ru "$SRC" "$DST" || true
  exit 1
fi

mkdir -p "$TARGET_PROJECT/.agents/skills"
cp -R "$SRC" "$DST"
```

Record `REVIEWED_SHA` in your project notes or PR description.

## Detect custom copies, update, and remove

Before updating or removing an installed skill folder, compare it against the previously recorded revision so local customizations are never silently overwritten:

```sh
diff -ru "$RECORDED_MANAGER_REPO/.agents/skills/$SKILL" "$TARGET_PROJECT/.agents/skills/$SKILL"
```

- **No diff**: safe to replace from a newly reviewed SHA or remove with `rm -rf "$TARGET_PROJECT/.agents/skills/$SKILL"`.
- **Local diff present**: preserve the custom copy and merge updates intentionally.
