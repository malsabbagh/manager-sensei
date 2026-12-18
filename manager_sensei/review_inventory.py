"""Check LF-framed Git text against Review's independently emitted inventory."""
import re

from .core import Refusal
from .native import check


def _identity(header):
    check(len(header) >= 3, "Incomplete Review file header.")
    first, *meta, before, after = header
    check(before.startswith(b"--- ") and after.startswith(b"+++ "), "Missing Review file markers.")
    left, right = (raw[4:].removesuffix(b"\t") for raw in (before, after))
    added, deleted = left == b"/dev/null", right == b"/dev/null"
    check(not (added and deleted), "A Review file must have at least one path.")

    # A filename can contain spaces, including the string " b/". Rebuild
    # the entire header from its marker instead of splitting it on spaces.
    mark = left if deleted else right
    quoted = mark.startswith(b'"')
    prefix = b'"' if quoted else b""
    side = b"a/" if deleted else b"b/"
    check(mark.startswith(prefix + side) and mark.endswith(prefix), "Ambiguous Review path.")
    name = mark[len(prefix) + 2:]
    a, b = prefix + b"a/" + name, prefix + b"b/" + name
    check(first == b"diff --git " + a + b" " + b and (added or left == a) and (deleted or right == b),
          "Review paths disagree.")
    if quoted:
        name = name[:-1]
        # Admit only Git's canonical high-byte octals for UTF-8. Reject
        # other escapes before decoding, including controls and ASCII octals.
        check(re.fullmatch(rb'(?:[\x20-\x21\x23-\x5b\x5d-\x7e]|\\[23][0-7]{2})+', name)
              and b"\\" in name, "Unsupported Git path quoting.")
        name = re.sub(rb"\\([23][0-7]{2})", lambda m: bytes([int(m[1], 8)]), name)
    check(b"\\" not in name and b'"' not in name and not re.search(rb"[\x00-\x1f\x7f]", name)
          and all(p not in (b"", b".", b"..", b".git") for p in name.split(b"/")),
          "Unsupported Review path.")
    if added or deleted:
        kind = b"new file mode " if added else b"deleted file mode "
        check(meta and meta.pop(0) in (kind + b"100644", kind + b"100755"),
              "Review requires an ordinary file addition or deletion.")
        check(meta, "Review additions and deletions need a Git index without a mode suffix.")
    # Old modification captures sometimes omit the index. Review's native
    # inventory is still mandatory for new reservations.
    if meta:
        index = re.fullmatch(rb"index ([0-9a-f]{4,40})\.\.([0-9a-f]{4,40})( 100(?:644|755))?", meta[0])
        check(len(meta) == 1 and index and bool(index[3]) == (not added and not deleted)
              and (not index[1].strip(b"0")) == added and (not index[2].strip(b"0")) == deleted,
              "Unsupported Review file metadata.")
    try:
        return name.decode("utf-8"), added, deleted, quoted
    except UnicodeDecodeError as exc:
        raise Refusal("native_evidence", "Review needs a UTF-8 path.", 3) from exc


def inventory(patch, *, postimage=None, deletions=None, ordinary=False):
    """Count every text hunk in wire order, keeping deletions in coverage."""
    try:
        patch.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise Refusal("native_evidence", "Review needs UTF-8 text.", 3) from exc
    check(patch.startswith(b"diff --git ") and b"\0" not in patch, "Review requires a Git text diff.")
    paths, seen, hunks = [], set(), []
    for file in patch[len(b"diff --git "):].split(b"\ndiff --git "):
        header, *changes = file.removesuffix(b"\n").split(b"\n@@ ")
        check(b"\r" not in header, "Review requires LF-delimited Git diff headers; CRLF source lines are allowed.")
        path, added, deleted, quoted = _identity((b"diff --git " + header).split(b"\n"))
        if ordinary:
            check(not added and not deleted and not quoted and re.fullmatch(r"[\w./-]+", path),
                  "This route supports ordinary modifications only.")
        check(changes and path not in seen, "Every Review file needs a unique path and text hunks.")
        seen.add(path)
        paths.append(path)
        if deleted and deletions is not None:
            deletions.add(path)
        for change in changes:
            line, *body = change.split(b"\n")
            match = re.fullmatch(rb"-([0-9]{1,9})(?:,([0-9]{1,9}))? \+([0-9]{1,9})(?:,([0-9]{1,9}))? @@[^\r]*", line)
            check(match, "Unsupported Review hunk.")
            old, start = int(match[1]), int(match[3])
            left, right = int(match[2] or b"1"), int(match[4] or b"1")
            # A zero-length side in a modification can follow a nonzero
            # line. The missing side of a whole-file change must start at 0.
            check((left or right) and (not left or old) and (not right or start)
                  and (not added or (len(changes) == 1 and old == left == 0 and start == 1))
                  and (not deleted or (len(changes) == 1 and start == right == 0 and old == 1))
                  and left <= len(body) and right <= len(body), "Invalid Review hunk range.")
            previous = False
            removed = inserted = 0
            for row in body:
                if row == rb"\ No newline at end of file":
                    check(previous, "Misplaced Git newline marker.")
                    previous = False
                    continue
                check(row and row[0] in b" +-", "Unsupported diff hunk.")
                previous = True
                removed += row[0] in b" -"
                inserted += row[0] in b" +"
            check((removed, inserted) == (left, right), "Inconsistent diff hunk lengths.")
            hunks.append((len(hunks) + 1, path))
            if postimage is not None and right:
                postimage.setdefault(path, []).append(range(start, start + right))
    return paths, hunks
