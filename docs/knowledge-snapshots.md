# Offline knowledge snapshots

Select `snapshot-preview` to check a local `sensei.knowledge/1` artifact.

```sh
manager-sensei snapshot-preview --snapshot snapshot.json --grant grant.json --roots roots.json
```

Supply the grant and roots from the trusted operator's current configuration.
The grant carries `producer`, `extractor`, `scope_digest`, `policy_digest`,
`repositories`, `paths` and `snapshot_digest`. The repository vector is
sorted by ID and each row has `id`, `commit` and `tree`. The `paths` object
maps every repository ID to its list of permitted literal relative paths.
The roots object maps those same IDs to local Git checkout roots. Updating
the authorization or pin vector requires a matching new projection.

Manager checks scope before accessing source and reads the pinned commit's
tree and regular blobs through local Git. Worktree edits do not change the
pinned view. The reader verifies canonical snapshot and fact digests, file
mode, blob identity, evidence byte hash and line bounds. Local limits are
1 MiB per interchange document, 4 MiB per source blob and 32 MiB of distinct
source blobs per preview. The result omits repository IDs, paths and content.

| Status | Meaning |
| --- | --- |
| `verified` | Complete scoped snapshot with verified source bindings |
| `incomplete` | Missing input or source, incomplete coverage, or a local read limit |
| `stale` | Repository vector, source pin or evidence differs |
| `incompatible` | Unsupported protocol, extractor or required fact kind |
| `denied` | Current producer trust, policy, scope or redaction check failed |
| `invalid` | Malformed artifact or digest mismatch |

The preview exits 0 for `verified`, 2 for invalid input and 3 for other
holds. Automation can also call
`manager_sensei.core_snapshot.verify_snapshot(raw, grant=grant, roots=roots)`.
The preview checks the identity and provenance class of declarations and
generated suggestions. Approvals remain the responsibility of the native
Manager contracts. To disable the preview for new work, omit the explicit
command. Admitted workflows retain their original evidence and authority.
