# Read-only gitlink and submodule metadata inspection

`inspect_submodules(repo, tree, metadata=False)` selects an exact same-format tree
object. `repo.inspect_submodules(...)` is the convenience form. It walks only
trees and retains each gitlink's exact byte path and object ID. A gitlink names
another repository's commit: its object does not need to exist in the
superproject and is never read as a local blob/tree or traversed recursively.

```python
result = repo.inspect_submodules(repo.resolve('HEAD^{tree}'), metadata=True)
for link in result.gitlinks:
    print(link.path, link.oid)
```

With `metadata=True`, inspection additionally reads only the selected tree's
root `.gitmodules` regular blob. The result distinguishes selected/present
metadata, lists gitlinks independently of metadata, and maps configured module
names to exact gitlink paths. Missing `.gitmodules` and unconfigured gitlinks
are retained as such. Index/worktree files, `.git/config`, remotes and child
repositories do not supply fallback values.

The first metadata profile uses bounded UTF-8 Git configuration. It accepts
`path`, `url`, `branch`, `update`, `fetchRecurseSubmodules`, `ignore` and `shallow`
within named submodule sections. Required path/URL values, unique exact gitlink
correspondence and portable relative module names/paths are validated; duplicate,
escaping, case-aliased, executable-update, include and unknown metadata refuse.
Other option values remain inert data. Raw gitlink inspection still preserves
non-UTF-8 paths. URLs are available only as explicitly inspected data; URL and
option values are omitted from result representations and diagnostic errors.
Relative URLs are retained literally, never resolved or fetched.

`SubmoduleLimits` bounds tree entries (100,000), depth (128), path bytes (4,096),
aggregate tree/metadata bytes (64 MiB), metadata bytes (1 MiB) and gitlinks/modules
(10,000). The existing config parser also caps configuration entries at 10,000.
Object storage retains its own read/decompression limits. Exhaustion refuses
without writes; no partial result is advertised as complete.

This API never initializes, recurses into, updates, absorbs, deinitializes or
deletes modules. It changes no ref, index, working file, config or credential
selection. Existing staging/checkout/merge refusals for unsupported gitlink
states remain in force. Both native hashes are compared with `ls-tree` and
configuration inspection, including nested paths, missing objects, native
uninitialized/old-form child layouts and hostile child metadata. Byte/mode
snapshots and blocked child/network/helper fixtures back source and installed
qualification; the separate empty-PATH worker inspects a native gitlink tree.
See [native submodule metadata](https://git-scm.com/docs/gitmodules) and
[qualification](qualification.md).
