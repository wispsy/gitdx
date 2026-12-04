# Read-only attribute resolution

`resolve_attributes(repo, paths, names, source=...)` selects a local worktree,
index or exact-tree attribute view. `repo.resolve_attributes(...)` is the
convenience form. Paths and returned names/values preserve bytes. The caller
selects the attribute names; each result distinguishes set, unset, value
(including an empty value) and unspecified states. `native_value` exposes the
native `check-attr -z` value bytes without losing that distinction.

```python
results = repo.resolve_attributes(
    [b'src/main.py', b'assets/image.bin'],
    ['text', 'diff', 'binary'],
    source='tree', tree=repo.resolve('HEAD^{tree}'),
)
for result in results:
    for value in result.values:
        print(result.path, value.name, value.state, value.value)
```

Worktree `.gitattributes` files take precedence over the index at each directory;
a missing worktree source falls back to its index entry. Index selection reads
only the index, matching native `--cached`. Tree selection requires an exact
same-format tree ID and reads only its relevant ancestor trees/blobs. It never
falls back to current index/worktree content. A missing attribute source adds
no rules. Unmerged or nonregular source entries refuse; worktree symlinks and
filesystem redirects are never followed. Explicit tree inspection also accepts
the separate linked-worktree reader; linked index/worktree views remain refused.

By default, the selected repository's local `info/attributes` is included at the
highest precedence; `info=False` excludes it. Linked readers use the common
directory for that file. No system/global files or `core.attributesFile` paths
are read, and ambient environment variables do not select additional sources.
These sources are local snapshots, not an atomic cross-file view against
concurrent writers.

Rules preserve per-attribute last-match precedence and nested directory
precedence. The selected case-sensitive byte matcher supports anchored and
basename patterns, `*`, `?`, component `**`, simple bracket ranges/classes,
backslash literals and C-quoted patterns with standard/three-digit octal byte
escapes. Directory patterns match directory queries ending in `/`; they do not
implicitly recurse. POSIX classes/collation, custom macros, negative patterns,
NUL-containing sources, malformed syntax and reserved computed `builtin_` attributes refuse rather
than approximate. `core.ignoreCase=true` is outside this first profile.
Physical Windows source paths retain the portable filesystem checks.

The built-in `binary` macro expands a set value to unset `diff`, `merge` and
`text`. Later per-attribute assignments win; later unset/unspecified `binary`
suppresses earlier expansion. Text/filter/encoding/driver attribute values can
be inspected as inert data. Inspection never runs converters or helpers and
does not relax the existing mutation attribute allowlist.

`AttributeLimits` retains hard maxima of 1 MiB per file, 10,000 rules and 4,096
bytes per rule (callers may lower them). Defaults additionally bound aggregate
source bytes (64 MiB, including tree/index data), paths (10,000), requested
attributes (256), query bytes (1 MiB), path bytes (4,096), depth (128), source
files (4,096), tree/index entries (100,000), traversal steps (200,000), aggregate
match work (4,000,000) and result cells (100,000). Exceeding a budget returns no
partial result and changes no source.

Both hashes have native `git check-attr --stdin -z` comparisons for all source
views, missing-source fallback, nested/info overrides, directory/glob/quoted
raw paths, the binary macro and explicit unspecified states. Refusal and source
preservation fixtures run in source and independently installed wheel/sdist
qualification. Separate empty-PATH workers resolve the views with network and
executable helpers blocked. See the [native attribute semantics](https://git-scm.com/docs/gitattributes)
and [qualification policy](qualification.md).
