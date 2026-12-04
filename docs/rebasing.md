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

`RebaseLimits` bounds commits, generated objects and durable metadata. One shared
checkout byte/path budget and text comparison budget cover the complete sequence;
limits do not reset for each commit. These source APIs extend the published
0.1.0a3 preview; publication is a separate step.
