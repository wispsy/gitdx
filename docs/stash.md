# Tracked-only stash

[DX-32D](https://github.com/wispsy/gitdx/issues/108) selects native
SHA-1/SHA-256 in an owner-controlled, single-worktree repository with files
refs. The stash stack uses a direct loose `refs/stash` and its native reflog.
Packed stash refs, unborn HEAD, unresolved indexes, submodules and unsupported
layouts or conversion policies refuse before publication.

## Capture and inspect

```python
capture = repo.plan_stash_capture(
    expected_head=reviewed_head,
    identity=caller_identity,
    message=b"Tracked work in progress\n",
)
repo.capture_stash(capture)
entry = repo.list_stashes()[0]
inspection = repo.inspect_stash(entry)
```

The capture plan previews index and worktree cleanup separately. The caller
supplies identity bytes, including a Unix timestamp and numeric timezone, and
the stash commit message. A separate index commit points to the original
HEAD. The stash commit records the working tree with HEAD first and the index
commit second. Its tree contains staged additions and their working bytes,
tracked modifications, and tracked deletions. Untracked and ignored files stay
in the checkout. A staged-deletion path that now contains an untracked file
blocks the operation if cleanup would touch it.

`list_stashes()` returns newest-first `StashEntry` values. An entry binds its
exact position and object ID to the reflog fingerprint. Re-list after the
stack changes. Inspection returns the base commit, the staged and working
trees, and their changes. It accepts native stashes with the same tracked-only
topology.

## Apply

```python
plan = repo.plan_stash_apply(entry, expected_head=reviewed_head, restore_index=True)
if not plan.conflicts and not plan.index_conflicts:
    repo.apply_stash(plan)
```

Apply requires a clean index and tracked worktree. It uses the stash base and
the current HEAD for a bounded three-way merge. Conflicts are returned during
planning and leave the index, working files, and stash intact. Untracked and
ignored obstructions refuse. `restore_index=True` independently merges the
staged snapshot. `False` leaves changes to existing tracked files unstaged
and stages new paths with their merged working bytes, matching native plain
apply on the qualified fixtures. Apply retains the selected entry.

## Drop

```python
drop = repo.plan_stash_drop(entry, expected_head=reviewed_head)
repo.drop_stash(drop)
```

Review the exact entry and the proposed replacement tip. Drop rewrites the
selected reflog link and retains the remaining entries in order. Dropping
the last entry removes the stash ref and its reflog. Working files, index,
and objects are preserved. A pending operation must be recovered before a
drop can be planned.

## Recovery

Capture verifies the full stash snapshot, writes a version-3 operation
journal, and publishes the native reflog and ref before cleanup. A prepared
interruption restores reviewed files and index before rolling back stash
metadata. A committed interruption verifies and retires the journal. Apply
uses the same journal with the stash ref and reflog held stable. Stop native
writers while a journal is pending and call `repo.recover_operation()`. Later
edits, mismatched repository identity and foreign locks preserve recovery
evidence. Finish recovery before opening the checkout for writes with an
older installation.

Checkout, merge and journal bounds apply. Stash reflogs are limited to 512 KiB.
Pop, automatic expiry, pathspec selection, untracked and ignored capture,
and external helpers are outside this profile.

The experimental capability reports selected fixture evidence for native
topology, index and working bytes, drop parity, interruption and recovery,
and a separate empty-PATH worker. The source and independent wheel and sdist
profiles require these fixtures in both object formats.
