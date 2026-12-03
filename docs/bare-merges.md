# Bare repository merge plans

Current source adds pure merge planning for bare files-ref repositories. This
additive API does not change the existing worktree merge contract or enable
hosted publication by itself. Gitdx computes trees and parent topology; the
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
in source/wheel/sdist profiles. Both native formats are covered. Guarded
publication must additionally verify the reviewed source/destination refs and
host authorization through qualified receive; an in-memory pack alone is not
permission to publish or proof of hosted-write qualification.
