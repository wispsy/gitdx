# Bare repository merge plans

Current source adds pure merge planning for bare files-ref repositories. This
additive API does not change the existing worktree merge contract. Gitdx
computes trees and parent topology; the
hosting application owns authorization, reviews and allowed-method settings.

| Method | Result for changes to integrate |
| --- | --- |
| `git-default` | Fast-forward when possible; otherwise a two-parent commit |
| `ff-only` | Fast-forward; refuse divergent histories |
| `no-ff` | Two-parent commit even when a fast-forward is possible |
| `squash` | One new commit with the base as its sole parent |

The base is the destination commit and head is the source commit. Both must be
explicit format-correct `ObjectId` values. A head already included in the base
is `up-to-date` under every method, with no new commit. Squash and no-ff are
distinct policies: a squash retains the merged content without adding the
source tip as a parent. It preserves independent changes on the base branch.

```python
from gitdx import MergeMethod

plan = repo.plan_bare_merge(base_oid, head_oid, method=MergeMethod.SQUASH)
print(plan.state, plan.tree, plan.parents, plan.conflicts)

prepared = repo.prepare_bare_merge(
    plan,
    author=b"Example <example@example.invalid> 1700000000 +0000",
    committer=b"Example <example@example.invalid> 1700000000 +0000",
    message=b"Integrate feature\n",
)
print(prepared.target, len(prepared.bundle.pack))
```

Planning writes no objects, refs, index, journal or worktree. Preparation
recomputes the proposal, checks its configuration and supplied fields, refuses
conflicts, and creates a verified complete native pack in memory. It still
publishes nothing. The intended parents describe a new commit; fast-forward
and up-to-date plans instead select an existing target.

`BareMergeLimits` selects typed merge/tree/text, history and pack budgets. The
content merge rules are shared with [worktree merging](merging.md): deterministic
bounded LF reconciliation, explicit conflict stages, and conservative refusal
of unsupported cases. A unique best common ancestor is automatic; multiple
best bases require an explicitly verified `ancestor`. Unrelated histories,
submodules, rename heuristics, custom drivers and merge attributes remain
outside this profile. External helpers never run. Portability/path constraints
and transforming-attribute/configuration refusals remain explicit.

`merge.bare-plans` qualification combines native Git tree/parent comparisons,
conflict and budget refusal checks, and a separate worker with an empty PATH
in source/wheel/sdist profiles. Both native formats are covered. Publication
additionally verifies the reviewed source/destination refs and
host authorization through qualified receive; an in-memory pack alone is not
permission to publish or proof of hosted-write qualification.

## Guarded publication

```python
receipt = repo.publish_bare_merge(
    prepared,
    base_ref="refs/heads/main",
    head_ref="refs/heads/feature",
    policy=selected_receive_policy,
)
```

Supply an explicit `ReceivePolicy` with the caller's object/ref checks and
publication guard. Trusted local operations can select their local ingestion
profile; hosted writes retain the untrusted SHA-256/qualified-Linux profile.
The method does not infer authorization from a prepared pack.

The destination uses expected-old CAS; a read-only `RefGuard` locks the reviewed
source in the same deterministic lock set. Both tips are verified before
publication. The source is neither rewritten nor added to the journal's changes,
including when it remains packed. Catalog exclusion precedes ref locks through
the receive publication guard, so hosts can repeat current review, permission,
protection and allowed-method checks under their publication boundary.

All input objects and their typed closure pass normal receive validation. Only
the destination changes. Stale refs, altered proposals/packs, conflicts and
already-integrated no-ops refuse publication. A race after preparation can
return a rejected `ReceiveResult`; interrupted publication raises
`ReceiveInterrupted` with truthful per-ref outcomes. `repo.recover_receive()`
uses the existing prepared rollback/committed finalization contract with the
same explicit ingestion profile, without stealing unknown locks.

`merge.bare-publication` evidence adds native fsck of published graphs, packed
source preservation, source/destination races, policy refusal and interruption
recovery to the separate no-helper runtime workload. These engine capabilities
do not themselves implement hosting collaboration checks.
