# Single-commit replay

Current source provides explicit single-commit cherry-pick and revert APIs in native SHA-1
and SHA-256, for owner-controlled non-bare single-worktree files-ref repositories.
This extends source beyond the published 0.1.0a3 preview. No new runtime package
or executable helper is required.

```python
head = repo.refs.resolve().oid
plan = repo.plan_cherry_pick("feature", expected_head=head)
for change in plan.changes:
    print(change.path, change.before_oid, change.after_oid)
for conflict in plan.conflicts:
    print(conflict.path, conflict.kind, conflict.stages)
result = repo.apply_cherry_pick(plan)

# Resolve deliberately; stage chosen files or removals with add/remove.
oid = repo.finish_cherry_pick(
    author=b"Name <name@example.invalid> 1700000000 +0000",
    committer=b"Name <name@example.invalid> 1700000000 +0000",
    message=b"Apply selected change\n",
    expected_head=plan.head,
    expected_source=plan.source,
    resolved=True,
)
```

Planning is read-only. It selects exactly one existing single-parent commit and
uses its parent tree as base, the destination HEAD as ours, and its tree as
theirs. Destination-only changes survive. Apply rechecks the selected revision,
HEAD identity, configuration, index, working inputs and local info-attribute
snapshot under the existing index/HEAD/branch/packed-ref locks. The source ref
is read again when a ref expression was selected; only the destination can be
published. Applying keeps HEAD at its captured tip until explicit completion.

Completion uses the stage-0 index, caller-supplied identities/timestamps/message
and exactly one parent: the original destination HEAD. Original commit bytes
and signatures are preserved; a new commit inherits no source signature.
Unstaged working edits remain independent of the committed index. Wrong expected
IDs, unmerged stages and a resolved-empty result refuse completion; an empty
resolution remains pending until explicitly aborted.

The bounded [merge rules](merging.md#supported-merge-results) apply. Text conflict
markers use `HEAD` and `CHERRY_PICK_HEAD`; stages 1/2/3 retain base/ours/theirs.
Binary, type, delete and directory/file conflicts retain the selected original
paths rather than native Git's optional conflict-path relocation heuristics.
Native index staging can assist resolution. Use these APIs for completion,
abort and recovery; native commit/continue/abort cannot manage the private state.

`MergeLimits` bounds paths, file/aggregate bytes, tree depth, text lines and
comparison work. `HistoryLimits` separately bounds completion. Dirty starting
index/worktree, root/merge commits, sequences/ranges, no-commit accumulation,
automatic rename heuristics, fast-forward optimization and initially empty or
redundant results are refused. Conservative attribute/configuration rules still
apply. Rebase, stash and other advanced operations remain separately selected.

## Reverting a selected commit

```python
plan = repo.plan_revert("selected-change", expected_head=repo.refs.resolve().oid)
repo.apply_revert(plan)
oid = repo.finish_revert(
    author=b"Name <name@example.invalid> 1700000000 +0000",
    committer=b"Name <name@example.invalid> 1700000000 +0000",
    message=b"Reverse selected change\n",
    expected_head=plan.head,
    expected_source=plan.source,
    resolved=True,
)
```

Revert uses the selected commit's tree as base and its parent tree as theirs,
reversing the change at the current destination. The commit can be the tip or an
older single-parent commit; unrelated later edits remain. Completion creates
one new commit parented by the original destination. Existing history and source
refs are preserved. Conflict stages retain this reversed base/ours/theirs meaning;
text markers use `HEAD` and `REVERT_HEAD`. A repeated/otherwise empty result is
refused. Root/merge sources and mainline selection remain outside this profile.

The lifecycle and recovery rules below apply equally. Use `plan_abort_revert`
and `abort_revert` to review and apply revert abort; edited resolutions require
`discard_tracked=True`. Both operations share `recover_replay`. Plans, active
state, completion and abort cannot be interchanged between the two operations.

## Abort and recovery

```python
abort = repo.plan_abort_cherry_pick()
repo.abort_cherry_pick(abort)

# Deliberately discard edited/staged resolutions in the affected tracked paths:
abort = repo.plan_abort_cherry_pick(discard_tracked=True)
repo.abort_cherry_pick(abort)

# After an interrupted begin, finish or abort:
receipt = repo.recover_replay()  # recover_operation also dispatches this journal
```

Abort planning is read-only, protects staging outside the operation and preserves
unaffected working edits and untracked content. Later edits invalidate its plan.
Original index absence and previous `ORIG_HEAD` bytes are restored on abort.

Begin saves a version-2 operation journal and retains its committed snapshot as
`replay-state`. `CHERRY_PICK_HEAD` or `REVERT_HEAD` identifies the source, and `ORIG_HEAD` records
the original destination. Ordinary commit, checkout, merge, reset, replay and ref
writers refuse active replay. Explicit staging remains available for resolution.
Interrupted publication retains `operation-state`, blocking ordinary mutations.

Prepared operations roll back; committed operations verify completion and retire
their journals. Completion is bound to the exact active replay token and kind.
Changed metadata, refs, packed refs, configuration, unknown working edits, corrupt
payloads or foreign tokens preserve evidence and refuse recovery. A failed finish
can leave valid unreachable objects; no ref may name an unavailable commit.
Native writers must remain stopped while recovery is pending. Lockfiles left by
a killed process require ownership inspection before manual removal. There is
no multi-file atomic view or power-loss guarantee. Version-1 merge/reset/restore
journals remain recoverable; recover pending version-2 replay before downgrading.

The native Git [cherry-pick](https://git-scm.com/docs/git-cherry-pick) and
[revert](https://git-scm.com/docs/git-revert) contracts guide the
fixtures; the qualified profile is intentionally bounded as described above.
