# Read-only linked-worktree inspection

`LinkedWorktreeReader.open(path, common_dir=...)` explicitly selects an existing
native linked worktree and a trusted, caller-owned common Git directory. It
validates the gitfile, `commondir`, reverse `gitdir` link, ownership and bounded
metadata before returning a separate reader. Relative native paths are allowed
only when the complete relationship agrees with the selected roots. Missing,
moved, foreign or redirected layouts refuse; inspection never repairs them.
Static checks assume owner-controlled directories, not hostile concurrent path
replacement.
Ownership is checked against the effective UID where the platform supplies one.
On Windows, the caller must establish ownership/control of the selected roots;
this reader does not inspect Windows ACL ownership or establish a security sandbox.

```python
from gitdx import LinkedWorktreeReader

reader = LinkedWorktreeReader.open('/work/feature', common_dir='/work/main/.git')
tip = reader.refs.resolve().oid
entries = reader.log(max_count=20)
branches = reader.branches()
raw = reader.objects.read(tip)
```

Objects, ordinary shared refs and packed refs come from the common directory.
HEAD and refs below `refs/bisect/`, `refs/worktree/` and `refs/rewritten/` come
from the selected private directory. Symbolic HEAD resolves through these same
rules. Ref snapshots combine the two namespaces under explicit count/depth
limits. Objects, revision resolution and history reuse their existing byte,
graph and traversal budgets; path records are limited to 4,096 bytes, config to
1 MiB and packed refs to 16 MiB. Layout/configuration changes require reopening.
History queries refuse replacements and grafts.

The reader exposes objects, refs, revisions, bounded history and branch/tag
listings. It exposes no writable repository, index or lifecycle interface.
Object/ref writes explicitly refuse. Ordinary `Repository.open` and discovery
continue to reject gitfiles/commondir. Linked reftable storage, private packed
refs, `extensions.worktreeConfig`, `config.worktree` and cross-worktree ref
aliases remain outside this first profile. Locked native entries can be read;
their lock marker is retained. No worktree is created, moved, repaired, pruned,
deleted or checked out by this interface.

Native SHA-1/SHA-256 fixtures compare shared/packed and private refs, distinct
HEADs, commit history and packed objects. Refusal, ownership, resource and
before/after byte/mode fixtures run in source and independently installed wheel
and sdist qualification. A separate empty-PATH worker inspects a native linked
fixture without executable helpers. See the [native sharing rules](https://git-scm.com/docs/git-worktree#_refs)
and [qualification policy](qualification.md).
