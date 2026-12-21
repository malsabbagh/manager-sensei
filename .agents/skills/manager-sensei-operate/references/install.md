# Install, update, and remove `manager-sensei-operate`

Install only this single folder into the target project's `.agents/skills/manager-sensei-operate/` from a reviewed `manager-sensei` commit SHA. Do not install globally and do not modify agent or editor settings.

## Pick and record a reviewed revision

From a reviewed clone or archive of `manager-sensei`, record the exact commit SHA you reviewed:

```sh
REVIEWED_SHA=$(git -C "$MANAGER_REPO" rev-parse HEAD)
echo "$REVIEWED_SHA"
```

## Install into a target project

Check whether the destination already exists before copying. Never overwrite an existing copy without comparing first.

```sh
SRC="$MANAGER_REPO/.agents/skills/manager-sensei-operate"
DST="$TARGET_PROJECT/.agents/skills/manager-sensei-operate"

if [ -e "$DST" ]; then
  echo "Destination exists; compare before changing:"
  diff -ru "$SRC" "$DST" || true
  exit 1
fi

mkdir -p "$TARGET_PROJECT/.agents/skills"
cp -R "$SRC" "$DST"
```

Record `REVIEWED_SHA` in your project's notes or PR description so later updates can detect local customizations.

## Detect custom copies and update

Before updating to a new reviewed SHA, compare the installed folder against the previously recorded revision (or the new revision):

```sh
diff -ru "$OLD_SRC" "$DST"
```

- If there is no diff against the previously recorded SHA, replace `$DST` from the new reviewed SHA.
- If there are local differences, preserve the custom copy and merge changes intentionally rather than overwriting.

## Remove

Compare against the recorded revision first so custom edits are not lost, then remove only this folder:

```sh
diff -ru "$SRC" "$DST"
rm -rf "$DST"
```
