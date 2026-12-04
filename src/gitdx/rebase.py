"""Bounded linear replay into a new branch, independent of the working index."""

from dataclasses import dataclass, field, replace
import hashlib
from itertools import islice
import json

from .bare_merge import _attributes
from .checkout import CheckoutConflict, _Budget, _plan_checkout, _profile, _tree
from .config import parse_config
from .errors import GitdxError, InvalidObject, UnsupportedFormat
from .filesystem import check_path, read_file
from .history import HistoryLimits, read_commit, validate_identity, write_tree
from .index import Index, IndexEntry
from .merge import MergeConflict, MergeLimits, _merge_entries, _Overlay
from .names import validate_refname
from .object_store import ObjectLimitExceeded
from .objects import Commit, Header, ObjectId, ObjectType, RawObject
from .refs import DirectRef, RefConflict, SymbolicRef
from .revisions import check_history_profile
from .working_tree import portable_path


class RebaseRefused(GitdxError):
    """A changed, incomplete or empty replay cannot be published."""


@dataclass(frozen=True, slots=True)
class RebaseLimits:
    merge: MergeLimits = field(default_factory=MergeLimits)
    max_commits: int = 256
    max_objects: int = 100_000
    max_state_bytes: int = 16 * 1024 * 1024

    def __post_init__(self):
        if not isinstance(self.merge, MergeLimits):raise TypeError("select MergeLimits for rebase")
        for name in ("max_commits", "max_objects", "max_state_bytes"):
            if type(getattr(self, name)) is not int or getattr(self, name) <= 0:
                raise ValueError("rebase limits must be positive integers")


@dataclass(frozen=True, slots=True)
class RebaseResolution:
    """Explicit stage-0 choices for a source commit's conflict paths.

    Omitted conflict paths are deliberately deleted. Other paths cannot change.
    Blobs must already exist in the selected object store.
    """

    source: ObjectId
    entries: tuple[IndexEntry, ...]


@dataclass(frozen=True, slots=True)
class RebaseStep:
    source: ObjectId
    parent: ObjectId | None
    target: ObjectId | None
    tree: ObjectId | None
    index: Index | None
    conflicts: tuple[MergeConflict, ...] = ()


@dataclass(frozen=True, slots=True)
class RebasePlan:
    git_dir: str
    source_ref: str
    expected_source: ObjectId
    upstream: ObjectId
    onto: ObjectId
    target_ref: str
    commits: tuple[ObjectId, ...]
    committers: tuple[bytes, ...]
    author_policy: str
    empty_policy: str
    limits: RebaseLimits
    inputs: str
    steps: tuple[RebaseStep, ...]
    resolutions: tuple[RebaseResolution, ...] = ()
    objects: tuple[RawObject, ...] = field(default=(), repr=False)

    @property
    def mapping(self):return tuple((step.source, step.target) for step in self.steps)

    @property
    def target(self):return self.steps[-1].target

    @property
    def conflicts(self):return next((step.conflicts for step in self.steps if step.conflicts), ())

    @property
    def state(self):return "conflicted" if self.conflicts else "ready"


def _metadata(repo, name, limit=1024*1024):
    try:return read_file(repo.git_dir, repo.git_dir/name, limit)
    except FileNotFoundError:return None


def _canonical(value):return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("ascii")


def _digest(value):return None if value is None else hashlib.sha256(value).hexdigest()


def _inputs(repo, source_ref, expected_source, target_ref, limits, *, published=None):
    """Bind the untouched source checkout, metadata, and selected ref identities."""
    check_path(repo.git_dir, repo.git_dir)
    identity=repo.git_dir.stat()
    if repo.storage_identity is not None and (identity.st_dev, identity.st_ino)!=repo.storage_identity:
        raise RebaseRefused("rebase storage identity changed")
    head=repo.refs.read("HEAD")
    if head!=SymbolicRef(source_ref) or repo.refs.read(source_ref)!=DirectRef(expected_source):
        raise RefConflict("rebase requires the unchanged selected source branch at HEAD")
    target=repo.refs.read(target_ref)
    if target!=(DirectRef(published) if published else None):
        raise RefConflict("rebase destination must be a new, unpublished branch")
    checkout=_plan_checkout(repo, expected_source, limits=limits.merge.checkout)
    config=parse_config(checkout.config)
    if any(e.section=="merge" and e.subsection is not None for e in config.values.entries):
        raise UnsupportedFormat("custom merge drivers require a separate rebase profile")
    attributes=_metadata(repo,"info/attributes")
    if attributes and any(line.strip() and not line.lstrip().startswith(b"#") for line in attributes.splitlines()):
        raise UnsupportedFormat("local attribute overrides require a separate rebase profile")
    work=repo.work_tree.stat()
    record={"repository":[str(repo.git_dir),identity.st_dev,identity.st_ino],
            "worktree":[str(repo.work_tree),work.st_dev,work.st_ino],
            "head":source_ref,"source":expected_source.hex,
            "config":_digest(checkout.config),"index":_digest(checkout.old_index),
            "attributes":_digest(attributes),
            "packed":_digest(_metadata(repo,"packed-refs",16*1024*1024)),
            "files":[[p.hex(), None if value is None else [value.mode,value.permissions,_digest(value.data)]]
                     for p,value in checkout.before],
            "layout":[[p.hex(),kind] for p,kind in checkout.layout]}
    return _digest(_canonical(record))


def _branch(name):
    validate_refname(name)
    if not name.startswith("refs/heads/") or len(name)>1024:
        raise UnsupportedFormat("rebase selects bounded local branch refs")


def _rewrite(source, tree, parent, committer):
    # Preserve author, message, encoding and unknown headers as bytes. A new
    # commit must never inherit a source signature or a signed merge payload.
    values={b"tree":tree.hex.encode("ascii"), b"parent":parent.hex.encode("ascii"), b"committer":committer}
    headers=tuple(Header(h.name,values.get(h.name,h.value)) for h in source.headers
                  if h.name not in (b"gpgsig",b"gpgsig-sha256",b"mergetag"))
    return Commit(headers,source.message,source.format).to_raw()


def _resolve(index, conflicts, resolution, repo):
    if not isinstance(resolution.entries,tuple):raise TypeError("select immutable resolution entries")
    paths={c.path for c in conflicts}
    entries=[]
    for entry in resolution.entries:
        if (not isinstance(entry,IndexEntry) or entry.stage or entry.path not in paths
                or entry.mode not in (0o100644,0o100755,0o120000) or entry.oid.format!=repo.object_format):
            raise RebaseRefused("resolution selects only stage-0 entries at the current conflict paths")
        entries.append(IndexEntry(entry.path,entry.oid,entry.mode))
    result=Index(tuple(e for e in index.entries if e.path not in paths)+tuple(entries),repo.object_format)
    # Encoding validates duplicate entries before write_tree's directory checks.
    result.encode()
    return result


def _plan(repo, upstream, onto, *, commits, source_ref, expected_source, target_ref,
          committers, author_policy, empty_policy, limits=None, resolutions=(), published=None):
    limits=limits or RebaseLimits()
    if not isinstance(limits,RebaseLimits):raise TypeError("select RebaseLimits")
    if author_policy!="preserve" or empty_policy!="stop":
        raise UnsupportedFormat("select explicit preserve-author and stop-on-empty policies")
    _branch(source_ref);_branch(target_ref)
    a,b=source_ref.casefold(),target_ref.casefold()
    if a==b or a.startswith(b+"/") or b.startswith(a+"/"):
        raise RebaseRefused("rebase creates a separate, non-overlapping branch")
    commits=tuple(islice(commits,limits.max_commits+1))
    committers=tuple(islice(committers,limits.max_commits+1))
    if not commits or len(commits)>limits.max_commits or len(set(commits))!=len(commits):
        raise ObjectLimitExceeded("select a nonempty bounded sequence of distinct commits")
    if len(committers)!=len(commits):raise ValueError("supply one committer identity per source commit")
    for identity in committers:validate_identity(identity)
    for oid in (upstream,onto,expected_source,*commits):
        if not isinstance(oid,ObjectId) or oid.format!=repo.object_format:
            raise InvalidObject("rebase selects exact commit IDs in the repository format")
    if commits[-1]!=expected_source:raise RebaseRefused("the ordered sequence must end at the expected source tip")
    check_history_profile(repo)
    inputs=_inputs(repo,source_ref,expected_source,target_ref,limits,published=published)
    budget=_Budget(limits.merge.checkout)
    original=[];previous=upstream
    for oid in (upstream,onto):
        _,size=read_commit(repo,oid);budget.add(size)
    for oid in commits:
        selected,size=read_commit(repo,oid);budget.add(size)
        if selected.parents!=(previous,):raise UnsupportedFormat("rebase selects a contiguous single-parent sequence after upstream")
        parent,size=read_commit(repo,previous);budget.add(size)
        if selected.tree==parent.tree:raise RebaseRefused("empty source commits stop rebase before writes")
        original.append(selected);previous=oid
    resolutions=tuple(islice(resolutions,limits.max_commits+1))
    if (len(resolutions)>limits.max_commits or any(not isinstance(r,RebaseResolution) for r in resolutions)
            or len({r.source for r in resolutions})!=len(resolutions)):
        raise RebaseRefused("select at most one explicit resolution per source commit")
    choices={r.source:r for r in resolutions};used=set()
    overlay=_Overlay(repo.objects);virtual=replace(repo,objects=overlay)
    steps=[];parent=onto;old_parent=upstream;work=[0]
    checkout=limits.merge.checkout
    history=HistoryLimits(max_paths=checkout.max_paths,max_depth=checkout.max_depth,max_bytes=checkout.max_bytes)
    for oid,source,committer in zip(commits,original,committers):
        if parent is None:
            steps.append(RebaseStep(oid,None,None,None,None));continue
        trees=tuple(_tree(virtual,value,checkout,budget) for value in (old_parent,parent,oid))
        _attributes(virtual,trees,budget)
        merged,index,conflicts,_=_merge_entries(virtual,old_parent,parent,oid,limits.merge,
            markers=False,trees=trees,budget=budget,work=work)
        for raw in merged.added.values():overlay.write(raw)
        if conflicts:
            if oid not in choices:
                steps.append(RebaseStep(oid,parent,None,None,index,tuple(conflicts[p] for p in sorted(conflicts))))
                parent=None;old_parent=oid;continue
            if len(choices[oid].entries)>checkout.max_paths:raise ObjectLimitExceeded("resolution path limit exceeded")
            index=_resolve(index,tuple(conflicts.values()),choices[oid],repo);used.add(oid)
        for entry in index.entries:
            portable_path(entry.path)
            raw=overlay.read(entry.oid);budget.add(len(raw.data))
            if raw.kind is not ObjectType.BLOB:raise InvalidObject("rebase leaves must name blobs")
        tree=write_tree(virtual,index,history)
        # Re-read the result through the portable tree validator (including
        # aliases and conflict resolutions that produce file/directory clashes).
        raw=_rewrite(source,tree,parent,committer);target=overlay.write(raw)
        result_tree=_tree(virtual,target,checkout,budget)
        _attributes(virtual,(result_tree,),budget)
        if tree==read_commit(virtual,parent)[0].tree:
            raise RebaseRefused("an empty replay result stops rebase; no commits are silently dropped")
        steps.append(RebaseStep(oid,parent,target,tree,index));parent=target;old_parent=oid
        if len(overlay.added)>limits.max_objects:raise ObjectLimitExceeded("rebase generated object limit exceeded")
    if used!=set(choices):raise RebaseRefused("resolution does not match an encountered conflict")
    objects=tuple(raw for _,raw in sorted(overlay.added.items(),key=lambda p:p[0].hex))
    for raw in objects:budget.add(len(raw.data))
    if _inputs(repo,source_ref,expected_source,target_ref,limits,published=published)!=inputs:
        raise RebaseRefused("rebase inputs changed during planning")
    return RebasePlan(str(repo.git_dir),source_ref,expected_source,upstream,onto,target_ref,commits,
        committers,author_policy,empty_policy,limits,inputs,tuple(steps),resolutions,objects)


def plan_rebase(repo, upstream, onto, **options):
    """Preview a new branch and its full clean mapping without writing anything.

    A conflict exposes its native stages and leaves later targets pending until
    the caller supplies explicit object/index choices. HEAD and the working
    index are never used as the resolution workspace.
    """
    _profile(repo)
    pending=repo.git_dir/"rebase-state";check_path(repo.git_dir,pending)
    if pending.exists():raise RebaseRefused("finish or abort the active rebase first")
    return _plan(repo,upstream,onto,**options)
