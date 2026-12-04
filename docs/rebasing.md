# Linear rebase into a new branch

DX-32C selects bounded, noninteractive linear replay in an owner-controlled,
non-bare, single-worktree files-ref repository. The first profile creates a new
branch and preserves the source branch, HEAD, index and working files. Existing
branch replacement and shared-history rewriting are outside this selection.

```python
plan = repo.plan_rebase(
    upstream_oid, onto_oid,
    commits=(first_oid, second_oid),  # oldest first; contiguous after upstream
    source_ref="refs/heads/topic", expected_source=second_oid,
    target_ref="refs/heads/topic-rebased",
    committers=(first_committer_bytes, second_committer_bytes),
    author_policy="preserve", empty_policy="stop",
)
print(plan.target_ref, plan.mapping)
```

Planning writes no files or objects. Each clean step exposes its old/new commit,
new parent, tree and independent in-memory index. A conflict retains native
stage 1/2/3 entries, leaves that target and later targets pending, and requires
explicit conflict-path resolutions before a complete mapping can be reviewed.
Planning and execution never use the working index as a resolution workspace.
The source checkout must be clean and remain unchanged until completion/abort.

Source authors, messages, encoding and unknown headers retain their exact bytes.
Callers supply one explicit committer identity, timestamp and timezone per step.
New commits omit source signature and mergetag headers; original objects retain
their bytes and signatures. Rebase does not sign commits or run hooks/editors.

Root/merge source commits, gaps/reordering/ranges, empty source changes and empty
replay results are refused. Empty results are never silently skipped. Interactive
instructions, exec, autosquash, automatic rename heuristics, remote updates,
replacement/graft/shallow histories, linked layouts, submodules and conversion
drivers remain outside this profile. Existing conservative merge rules apply.

`RebaseLimits` bounds commits, generated objects and durable metadata (at most
16 MiB for state version 1). One shared checkout byte budget and text comparison
budget cover graph validation and the complete sequence; path/file/depth bounds
apply to each input and output tree. Limits do not reset for each commit. These source APIs extend the published
0.1.0a3 preview; publication is a separate step.

## Apply, conflict resolution and finish

```python
progress = repo.apply_rebase(plan)  # ready, or conflicted at a specific source

# For a conflict, explicitly supply existing blob IDs for chosen conflict paths.
# Omitted conflict paths are deliberately deleted; unrelated paths cannot change.
resolution = RebaseResolution(
    conflicted_source_oid,
    (IndexEntry(b"file.txt", resolved_blob_oid, 0o100644),),
)
reviewed = repo.plan_continue_rebase(resolution=resolution)
progress = repo.continue_rebase(reviewed)

finish = repo.plan_finish_rebase()  # complete old/new mapping and new ref
result = repo.finish_rebase(finish)
```

Use `RebaseResolution` and `IndexEntry` from `gitdx`. Resolution blobs must already
exist in this repository's object store; planning never writes them. Resolved
trees still obey portable path, byte, attribute and file/directory checks. An
empty resolution remains pending for explicit abort. Native index staging is
not the resolution interface for this object-only profile.

Apply and continue hold the state, HEAD, index, source, target and packed-ref
locks, revalidate the reviewed checkout, and verify/write each new tree/commit
before recording that exact completed mapping. Resume re-derives the reviewed
IDs from immutable inputs and persisted resolutions, verifies completed objects,
and advances only unrecorded steps. Caller metadata cannot change on restart.
Ordinary commit, staging, checkout, merge, replay and ref writers refuse active
rebase; object reads and explicit resolution-blob creation remain available.

Finish verifies the complete target graph, checks that the source and destination
still match their exact expected values under locks, and creates only the new
branch. It does not switch HEAD, populate files, change the index, update remotes,
or replace an existing ref. Source, onto and intermediate original objects are
retained. `ORIG_HEAD` and native operation metadata are never rewritten.

## Abort and recovery

```python
repo.abort_rebase(repo.plan_abort_rebase())
progress = repo.recover_rebase()
# If recovery reports pending clean steps, review and advance them:
progress = repo.continue_rebase(repo.plan_continue_rebase())
```

Abort removes only the exact reviewed private state, preserving valid unreachable
objects and all original refs/files. Changed HEAD/ref identity, index bytes,
configuration, local attributes, tracked content/permissions or path layout refuse
apply/continue/finish/abort/recovery. No unknown later edits or lockfiles are
removed. Untracked file bytes are never read for replay or changed; path layout
is captured conservatively.

The checksummed, strictly decoded `.git/rebase-state` version-1 file binds the
repository identity, exact request/limits/metadata, explicit resolutions and
completed mapping. Atomic checkpoint replacement precedes further progress.
An interrupted step may leave valid unreachable objects; restart verifies their
bytes without rewriting matching objects or duplicating a completed mapping.

Final publication records a prepared phase before creating the loose branch and
a committed phase afterward. Recovery rolls back only the exact prepared branch
creation and returns to ready; committed recovery verifies the target and retires
state. Missing/changed objects, unknown ref bytes, changed packed refs, corrupt or
foreign state preserve evidence and refuse recovery. Native writers must remain
stopped while state is pending; killed-process locks require ownership inspection
before manual removal. Recover before downgrading to an installation without
this journal. There is no multi-file atomic view or power-loss guarantee.
