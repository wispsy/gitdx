# Verified cross-format repository migration

[DX-30](https://github.com/wispsy/gitdx/issues/30) selects an experimental
migration between SHA-1 and SHA-256 in separately owned repository paths.
The initial profile combines [isolated graph translation](translation.md)
with [verified bare backups](maintenance.md). It consumes a separately selected
backup so translation works independently of the live repository.

## Initial profile

- Accept a verified bare files-ref backup, the expected object IDs of
  explicitly selected direct branches and tags, and a selected default branch
  among them. Bind a read-only plan to those exact inputs, both object formats,
  a bounded work profile and a fresh, separate destination.
- Create the backup with `backup_repository` under the existing caller-owned
  writer guard. Migration checks that the exact backup receipt and planned refs
  match on every attempt. Keep the backup available for resume and verification.
- Carry object bytes and typed edges according to DX-29. Refuse the entire
  selected graph on recognized signatures, mergetags, gitlinks, invalid objects
  or unsupported repository metadata. Preserve unselected history and signature
  bytes in the source. Initialize the destination with fresh configuration and
  migrate only the selected branch/tag graph, without hooks, credential material,
  remotes, reflogs or a working checkout.
- Reserve an exclusive, private destination directory. Keep the directory
  outside service or reader discovery until verification yields a completion
  receipt. Use the existing files-ref transaction for guarded new refs and the
  reviewed default branch. The private directory is required because the
  files backend exposes intermediate states during multi-ref publication.

## Review, apply and verify

```python
from gitdx import ObjectFormat, apply_migration, plan_migration, verify_migration

plan = plan_migration(
    snapshot_path, destination_path,
    object_format=ObjectFormat.SHA256,
    refs={"refs/heads/main": expected_tip, "refs/tags/v1": expected_tag},
    default_branch="main",
)
result = apply_migration(plan)
assert verify_migration(plan) == result
```

Use exact `ObjectId` values in `refs`. The default branch is an explicitly
selected short branch name. Reconstruct the same reviewed plan and call
`apply_migration` again to resume. Keep the destination private until the call
returns a verified result. If initialization was interrupted before the first
checkpoint or a lock survives a process exit, preserve the workspace for
inspection. An existing directory without a matching checkpoint refuses.

## Resume and verification

1. Persist a versioned plan and progress record in the private workspace. Bind
   it to the verified snapshot receipt, exact selected roots, destination path,
   directory identity and object formats. A resume checks these bindings and
   resumes the recorded plan. Conflicting or foreign state requires inspection.
2. Preflight the complete selected closure before translation. Use stable batches
   of reviewed roots and persist batch progress after verifying their target
   bytes. Apply cumulative graph and metadata limits across the run. Reuse the
   DX-29 cache for restart and derive mappings again from source objects when
   verifying completed work.
3. Verify the entire target closure and all translated ref tips before beginning
   the ref transaction. Recovery handles prepared or committed ref publication
   using the existing journal. Reverify the exact destination refs, default
   branch and closure before recording completion. The receipt records object
   formats, source-to-destination root mappings, and the verified snapshot and
   destination identities.

The existing components were exercised together in temporary repositories in
both directions. The probe created a verified snapshot, round-tripped seven
object mappings, compared the recovered source object bytes, published two
branches and one annotated tag, ran native `git fsck --strict --no-dangling`
and compared source files and modes before and after.

## Qualification

Source and independently installed wheel/sdist qualification exercise the
selected profile. Fixtures compare native visibility and reversible object
mappings in both directions, exercise stale/corrupt metadata and interrupted
translation and publication, and use a separate worker with an empty PATH
and disabled executable and network helpers.

[DX-31](https://github.com/wispsy/gitdx/issues/31) owns experimental peer transfer.
