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

Extract only the individual skill folder you need strictly from a reviewed 40-character lowercase hex `manager-sensei` commit SHA via `git archive`—never copy from a mutable working tree. Do not install globally and do not change editor or agent settings.

All shell blocks below are POSIX `/bin/sh` safe verbatim both with and without `set -eu`.

```sh
SKILL="${SKILL:-manager-sensei-plan}"   # manager-sensei-plan or manager-sensei-operate
stage=""
stage_new=""
installed_new=0

cleanup() {
  if [ "$installed_new" -eq 1 ] && [ -e "$DST" ]; then
    rm -rf "$DST"
  fi
  if [ -n "$stage_new" ] && [ -e "$stage_new" ]; then
    rm -rf "$stage_new"
  fi
  if [ -n "$stage" ] && [ -d "$stage" ]; then
    rm -rf "$stage"
  fi
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

for var in MANAGER_REPO TARGET_PROJECT REVIEWED_SHA SKILL; do
  eval "val=\${$var:-}"
  if [ -z "$val" ]; then
    echo "Required variable $var is unset or empty" >&2
    exit 1
  fi
done

case "$SKILL" in
  manager-sensei-plan|manager-sensei-operate) ;;
  *) echo "Unsupported SKILL value: $SKILL" >&2; exit 1 ;;
esac

for p in "$MANAGER_REPO" "$TARGET_PROJECT"; do
  case "$p" in
    /*) ;;
    *) echo "Path must be absolute: $p" >&2; exit 1 ;;
  esac
  case "/$p/" in
    */../*|*/./*) echo "Path must not contain traversal segments: $p" >&2; exit 1 ;;
  esac
done

case "$REVIEWED_SHA" in
  ""|*[!0-9a-f]*) echo "REVIEWED_SHA must be a 40-char lowercase hex commit SHA" >&2; exit 1 ;;
esac
[ "${#REVIEWED_SHA}" -eq 40 ] || { echo "REVIEWED_SHA must be 40 hex chars" >&2; exit 1; }

[ -d "$MANAGER_REPO" ] || { echo "MANAGER_REPO is not a directory: $MANAGER_REPO" >&2; exit 1; }
[ -d "$TARGET_PROJECT" ] && [ ! -L "$TARGET_PROJECT" ] || { echo "TARGET_PROJECT must be a real directory" >&2; exit 1; }

AGENTS_DIR="$TARGET_PROJECT/.agents"
SKILLS_DIR="$AGENTS_DIR/skills"
DST="$SKILLS_DIR/$SKILL"

[ ! -L "$AGENTS_DIR" ] || { echo "Refusing symlink: $AGENTS_DIR" >&2; exit 1; }
[ ! -L "$SKILLS_DIR" ] || { echo "Refusing symlink: $SKILLS_DIR" >&2; exit 1; }
if [ -e "$AGENTS_DIR" ] && [ ! -d "$AGENTS_DIR" ]; then
  echo "Not a directory: $AGENTS_DIR" >&2; exit 1
fi
if [ -e "$SKILLS_DIR" ] && [ ! -d "$SKILLS_DIR" ]; then
  echo "Not a directory: $SKILLS_DIR" >&2; exit 1
fi
if [ -e "$DST" ] || [ -L "$DST" ]; then
  echo "Destination already exists; use update or inspect first: $DST" >&2
  exit 1
fi

git -C "$MANAGER_REPO" cat-file -e "${REVIEWED_SHA}^{commit}" || { echo "Unknown commit: $REVIEWED_SHA" >&2; exit 1; }
git -C "$MANAGER_REPO" cat-file -e "$REVIEWED_SHA:.agents/skills/$SKILL/SKILL.md" || { echo "Missing SKILL.md in $REVIEWED_SHA" >&2; exit 1; }

stage=$(mktemp -d "${TMPDIR:-/tmp}/ms-skill.XXXXXX") || { echo "Failed to create staging dir" >&2; exit 1; }
git -C "$MANAGER_REPO" archive --format=tar -o "$stage/skill.tar" "$REVIEWED_SHA" ".agents/skills/$SKILL" || { echo "git archive failed" >&2; exit 1; }
mkdir -p "$stage/new" || { echo "Failed to create extract dir" >&2; exit 1; }
tar -xf "$stage/skill.tar" -C "$stage/new" || { echo "tar extraction failed" >&2; exit 1; }

SRC_NEW="$stage/new/.agents/skills/$SKILL"
[ -d "$SRC_NEW" ] && [ ! -L "$SRC_NEW" ] && [ -f "$SRC_NEW/SKILL.md" ] && [ ! -L "$SRC_NEW/SKILL.md" ] || {
  echo "Archive did not contain a regular SKILL.md" >&2; exit 1
}
bad=$(find "$SRC_NEW" ! -type f ! -type d) || { echo "Archive entry check failed" >&2; exit 1; }
[ -z "$bad" ] || { echo "Refusing symlink or special file in archive: $bad" >&2; exit 1; }

mkdir -p "$SKILLS_DIR" || { echo "Failed to create $SKILLS_DIR" >&2; exit 1; }
[ -d "$AGENTS_DIR" ] && [ ! -L "$AGENTS_DIR" ] && [ -d "$SKILLS_DIR" ] && [ ! -L "$SKILLS_DIR" ] || {
  echo "Destination parent is not a real directory" >&2; exit 1
}

stage_new="$SKILLS_DIR/.$SKILL.stage.$$"
[ ! -e "$stage_new" ] && [ ! -L "$stage_new" ] || { echo "Staging path already exists: $stage_new" >&2; exit 1; }
cp -R "$SRC_NEW" "$stage_new" || { echo "Failed to stage skill copy" >&2; exit 1; }
diff -r "$SRC_NEW" "$stage_new" >/dev/null || { echo "Staged copy verification failed" >&2; exit 1; }

if [ -e "$DST" ] || [ -L "$DST" ]; then
  echo "Destination appeared concurrently: $DST" >&2; exit 1
fi
mv "$stage_new" "$DST" || { echo "Failed to move staged skill into place" >&2; exit 1; }
stage_new=""
installed_new=1

diff -r "$SRC_NEW" "$DST" >/dev/null || { echo "Readback verification failed; removing incomplete install" >&2; exit 1; }
installed_new=0
echo "Installed $SKILL from $REVIEWED_SHA"
```

Record `REVIEWED_SHA` in your project notes or PR description.

## Detect custom copies, update, and remove

### Update

Before replacing an installed skill folder, extract both `PREV_SHA` and `REVIEWED_SHA` from Git objects, verify the destination matches `PREV_SHA` (preserving custom copies untouched), stage the verified new copy, recheck against `PREV_SHA` immediately before swapping, back up the original, verify readback, and roll back automatically on failure:

```sh
SKILL="${SKILL:-manager-sensei-plan}"   # manager-sensei-plan or manager-sensei-operate
stage=""
stage_new=""
stage_bad=""
backup=""
rollback_needed=0

cleanup() {
  if [ "$rollback_needed" -eq 1 ] && [ -n "$backup" ] && [ -e "$backup" ] && [ ! -e "$DST" ] && [ ! -L "$DST" ]; then
    mv "$backup" "$DST" || true
  fi
  if [ -n "$stage_bad" ] && [ -e "$stage_bad" ]; then
    rm -rf "$stage_bad"
  fi
  if [ -n "$stage_new" ] && [ -e "$stage_new" ]; then
    rm -rf "$stage_new"
  fi
  if [ -n "$stage" ] && [ -d "$stage" ]; then
    rm -rf "$stage"
  fi
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

for var in MANAGER_REPO TARGET_PROJECT PREV_SHA REVIEWED_SHA SKILL; do
  eval "val=\${$var:-}"
  if [ -z "$val" ]; then
    echo "Required variable $var is unset or empty" >&2
    exit 1
  fi
done

case "$SKILL" in
  manager-sensei-plan|manager-sensei-operate) ;;
  *) echo "Unsupported SKILL value: $SKILL" >&2; exit 1 ;;
esac

for p in "$MANAGER_REPO" "$TARGET_PROJECT"; do
  case "$p" in
    /*) ;;
    *) echo "Path must be absolute: $p" >&2; exit 1 ;;
  esac
  case "/$p/" in
    */../*|*/./*) echo "Path must not contain traversal segments: $p" >&2; exit 1 ;;
  esac
done

for sha in "$PREV_SHA" "$REVIEWED_SHA"; do
  case "$sha" in
    ""|*[!0-9a-f]*) echo "Commit SHA must be 40 lowercase hex chars: $sha" >&2; exit 1 ;;
  esac
  [ "${#sha}" -eq 40 ] || { echo "Commit SHA must be 40 hex chars: $sha" >&2; exit 1; }
done

[ -d "$MANAGER_REPO" ] || { echo "MANAGER_REPO is not a directory: $MANAGER_REPO" >&2; exit 1; }
[ -d "$TARGET_PROJECT" ] && [ ! -L "$TARGET_PROJECT" ] || { echo "TARGET_PROJECT must be a real directory" >&2; exit 1; }

AGENTS_DIR="$TARGET_PROJECT/.agents"
SKILLS_DIR="$AGENTS_DIR/skills"
DST="$SKILLS_DIR/$SKILL"

[ -d "$AGENTS_DIR" ] && [ ! -L "$AGENTS_DIR" ] || { echo "Missing or symlinked: $AGENTS_DIR" >&2; exit 1; }
[ -d "$SKILLS_DIR" ] && [ ! -L "$SKILLS_DIR" ] || { echo "Missing or symlinked: $SKILLS_DIR" >&2; exit 1; }
[ -d "$DST" ] && [ ! -L "$DST" ] || { echo "Destination must exist as a real directory: $DST" >&2; exit 1; }

git -C "$MANAGER_REPO" cat-file -e "${PREV_SHA}^{commit}" || { echo "Unknown PREV_SHA: $PREV_SHA" >&2; exit 1; }
git -C "$MANAGER_REPO" cat-file -e "$PREV_SHA:.agents/skills/$SKILL/SKILL.md" || { echo "Missing SKILL.md in $PREV_SHA" >&2; exit 1; }
git -C "$MANAGER_REPO" cat-file -e "${REVIEWED_SHA}^{commit}" || { echo "Unknown REVIEWED_SHA: $REVIEWED_SHA" >&2; exit 1; }
git -C "$MANAGER_REPO" cat-file -e "$REVIEWED_SHA:.agents/skills/$SKILL/SKILL.md" || { echo "Missing SKILL.md in $REVIEWED_SHA" >&2; exit 1; }

stage=$(mktemp -d "${TMPDIR:-/tmp}/ms-skill.XXXXXX") || { echo "Failed to create staging dir" >&2; exit 1; }
git -C "$MANAGER_REPO" archive --format=tar -o "$stage/prev.tar" "$PREV_SHA" ".agents/skills/$SKILL" || { echo "git archive prev failed" >&2; exit 1; }
git -C "$MANAGER_REPO" archive --format=tar -o "$stage/new.tar" "$REVIEWED_SHA" ".agents/skills/$SKILL" || { echo "git archive new failed" >&2; exit 1; }
mkdir -p "$stage/prev" "$stage/new" || { echo "Failed to create extract dirs" >&2; exit 1; }
tar -xf "$stage/prev.tar" -C "$stage/prev" || { echo "tar extract prev failed" >&2; exit 1; }
tar -xf "$stage/new.tar" -C "$stage/new" || { echo "tar extract new failed" >&2; exit 1; }

SRC_PREV="$stage/prev/.agents/skills/$SKILL"
SRC_NEW="$stage/new/.agents/skills/$SKILL"
for src in "$SRC_PREV" "$SRC_NEW"; do
  [ -d "$src" ] && [ ! -L "$src" ] && [ -f "$src/SKILL.md" ] && [ ! -L "$src/SKILL.md" ] || {
    echo "Archive did not contain a regular SKILL.md" >&2; exit 1
  }
  bad=$(find "$src" ! -type f ! -type d) || { echo "Archive entry check failed" >&2; exit 1; }
  [ -z "$bad" ] || { echo "Refusing symlink or special file in archive: $bad" >&2; exit 1; }
done

bad_dst=$(find "$DST" ! -type f ! -type d) || { echo "Destination entry check failed" >&2; exit 1; }
[ -z "$bad_dst" ] || { echo "Refusing symlink or special file in destination: $bad_dst" >&2; exit 1; }
diff -r "$SRC_PREV" "$DST" >/dev/null || { echo "Destination differs from PREV_SHA; preserving custom copy" >&2; exit 1; }

stage_new="$SKILLS_DIR/.$SKILL.new.$$"
[ ! -e "$stage_new" ] && [ ! -L "$stage_new" ] || { echo "Staging path already exists: $stage_new" >&2; exit 1; }
cp -R "$SRC_NEW" "$stage_new" || { echo "Failed to stage new copy" >&2; exit 1; }
bad_stage=$(find "$stage_new" ! -type f ! -type d) || { echo "Staged entry check failed" >&2; exit 1; }
[ -z "$bad_stage" ] || { echo "Unexpected entry in staged copy: $bad_stage" >&2; exit 1; }
diff -r "$SRC_NEW" "$stage_new" >/dev/null || { echo "Staged copy verification failed" >&2; exit 1; }

# Concurrent-edit guard right before swap.
[ -d "$DST" ] && [ ! -L "$DST" ] || { echo "Destination changed before swap" >&2; exit 1; }
bad_dst=$(find "$DST" ! -type f ! -type d) || { echo "Destination entry recheck failed" >&2; exit 1; }
[ -z "$bad_dst" ] || { echo "Destination gained symlink or special file before swap" >&2; exit 1; }
diff -r "$SRC_PREV" "$DST" >/dev/null || { echo "Destination changed concurrently before swap; aborting" >&2; exit 1; }

backup="$SKILLS_DIR/.$SKILL.bak.$$"
[ ! -e "$backup" ] && [ ! -L "$backup" ] || { echo "Backup path already exists: $backup" >&2; exit 1; }
mv "$DST" "$backup" || { echo "Failed to move existing copy to backup" >&2; exit 1; }
rollback_needed=1

if ! mv "$stage_new" "$DST"; then
  echo "Swap failed; restoring backup" >&2
  if mv "$backup" "$DST"; then
    rollback_needed=0
  fi
  exit 1
fi
stage_new=""

if ! diff -r "$SRC_NEW" "$DST" >/dev/null; then
  echo "Readback verification failed; restoring backup" >&2
  stage_bad="$SKILLS_DIR/.$SKILL.bad.$$"
  if mv "$DST" "$stage_bad" && mv "$backup" "$DST"; then
    rollback_needed=0
  fi
  exit 1
fi

rollback_needed=0
rm -rf "$backup" || { echo "Updated $SKILL, but failed to clean backup $backup" >&2; exit 1; }
echo "Updated $SKILL from $PREV_SHA to $REVIEWED_SHA"
```

### Remove

Verify the installed copy still matches `PREV_SHA` (extracted from Git) before moving it aside and removing it:

```sh
SKILL="${SKILL:-manager-sensei-plan}"   # manager-sensei-plan or manager-sensei-operate
stage=""

cleanup() {
  if [ -n "$stage" ] && [ -d "$stage" ]; then
    rm -rf "$stage"
  fi
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

for var in MANAGER_REPO TARGET_PROJECT PREV_SHA SKILL; do
  eval "val=\${$var:-}"
  if [ -z "$val" ]; then
    echo "Required variable $var is unset or empty" >&2
    exit 1
  fi
done

case "$SKILL" in
  manager-sensei-plan|manager-sensei-operate) ;;
  *) echo "Unsupported SKILL value: $SKILL" >&2; exit 1 ;;
esac

for p in "$MANAGER_REPO" "$TARGET_PROJECT"; do
  case "$p" in
    /*) ;;
    *) echo "Path must be absolute: $p" >&2; exit 1 ;;
  esac
  case "/$p/" in
    */../*|*/./*) echo "Path must not contain traversal segments: $p" >&2; exit 1 ;;
  esac
done

case "$PREV_SHA" in
  ""|*[!0-9a-f]*) echo "PREV_SHA must be a 40-char lowercase hex commit SHA" >&2; exit 1 ;;
esac
[ "${#PREV_SHA}" -eq 40 ] || { echo "PREV_SHA must be 40 hex chars" >&2; exit 1; }

[ -d "$MANAGER_REPO" ] || { echo "MANAGER_REPO is not a directory: $MANAGER_REPO" >&2; exit 1; }
[ -d "$TARGET_PROJECT" ] && [ ! -L "$TARGET_PROJECT" ] || { echo "TARGET_PROJECT must be a real directory" >&2; exit 1; }

AGENTS_DIR="$TARGET_PROJECT/.agents"
SKILLS_DIR="$AGENTS_DIR/skills"
DST="$SKILLS_DIR/$SKILL"

[ -d "$AGENTS_DIR" ] && [ ! -L "$AGENTS_DIR" ] || { echo "Missing or symlinked: $AGENTS_DIR" >&2; exit 1; }
[ -d "$SKILLS_DIR" ] && [ ! -L "$SKILLS_DIR" ] || { echo "Missing or symlinked: $SKILLS_DIR" >&2; exit 1; }
[ -d "$DST" ] && [ ! -L "$DST" ] || { echo "Destination must exist as a real directory: $DST" >&2; exit 1; }

git -C "$MANAGER_REPO" cat-file -e "${PREV_SHA}^{commit}" || { echo "Unknown PREV_SHA: $PREV_SHA" >&2; exit 1; }
git -C "$MANAGER_REPO" cat-file -e "$PREV_SHA:.agents/skills/$SKILL/SKILL.md" || { echo "Missing SKILL.md in $PREV_SHA" >&2; exit 1; }

stage=$(mktemp -d "${TMPDIR:-/tmp}/ms-skill.XXXXXX") || { echo "Failed to create staging dir" >&2; exit 1; }
git -C "$MANAGER_REPO" archive --format=tar -o "$stage/prev.tar" "$PREV_SHA" ".agents/skills/$SKILL" || { echo "git archive prev failed" >&2; exit 1; }
mkdir -p "$stage/prev" || { echo "Failed to create extract dir" >&2; exit 1; }
tar -xf "$stage/prev.tar" -C "$stage/prev" || { echo "tar extract prev failed" >&2; exit 1; }

SRC_PREV="$stage/prev/.agents/skills/$SKILL"
[ -d "$SRC_PREV" ] && [ ! -L "$SRC_PREV" ] && [ -f "$SRC_PREV/SKILL.md" ] && [ ! -L "$SRC_PREV/SKILL.md" ] || {
  echo "Archive did not contain a regular SKILL.md" >&2; exit 1
}
bad=$(find "$SRC_PREV" ! -type f ! -type d) || { echo "Archive entry check failed" >&2; exit 1; }
[ -z "$bad" ] || { echo "Refusing symlink or special file in archive: $bad" >&2; exit 1; }

bad_dst=$(find "$DST" ! -type f ! -type d) || { echo "Destination entry check failed" >&2; exit 1; }
[ -z "$bad_dst" ] || { echo "Refusing symlink or special file in destination: $bad_dst" >&2; exit 1; }
diff -r "$SRC_PREV" "$DST" >/dev/null || { echo "Destination differs from PREV_SHA; preserving custom copy" >&2; exit 1; }

# Recheck right before removal.
[ -d "$DST" ] && [ ! -L "$DST" ] || { echo "Destination changed before removal" >&2; exit 1; }
diff -r "$SRC_PREV" "$DST" >/dev/null || { echo "Destination changed concurrently before removal; aborting" >&2; exit 1; }

backup="$SKILLS_DIR/.$SKILL.bak.$$"
[ ! -e "$backup" ] && [ ! -L "$backup" ] || { echo "Backup path already exists: $backup" >&2; exit 1; }
mv "$DST" "$backup" || { echo "Failed to move skill aside for removal" >&2; exit 1; }
[ ! -e "$DST" ] && [ ! -L "$DST" ] || { echo "Destination still present after move" >&2; exit 1; }
rm -rf "$backup" || { echo "Removed $SKILL, but failed to clean backup $backup" >&2; exit 1; }
echo "Removed $SKILL (verified against $PREV_SHA)"
```

See each skill's `references/install.md` for its skill-specific copy of these commands.
