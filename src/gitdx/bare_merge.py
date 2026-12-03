"""Pure, bounded merge proposals and packs for explicitly selected bare stores."""

from dataclasses import dataclass, field, replace
from enum import StrEnum

from .checkout import _Budget, _tree
from .config import parse_config
from .errors import GitdxError, InvalidObject, UnsupportedFormat
from .filesystem import read_file
from .history import HistoryLimits, read_commit, validate_identity, write_tree
from .merge import MergeConflict, MergeLimits, _merge_entries, _Overlay
from .object_store import ObjectLimitExceeded
from .objects import Commit, ObjectId, ObjectType, RawObject
from .pack import PackFile, PackIndex
from .pack_writer import PackBundle, PackWriteLimits, write_pack
from .repository_profile import check_repository_features
from .revisions import RevisionLimits, check_history_profile
from .worktree_policy import validate_attributes, worktree_policy


class MergeMethod(StrEnum):
    GIT_DEFAULT = "git-default"
    FF_ONLY = "ff-only"
    NO_FF = "no-ff"
    SQUASH = "squash"


class MergeRefused(GitdxError):
    """A conflicted or changed proposal cannot be prepared for publication."""


@dataclass(frozen=True, slots=True)
class BareMergeLimits:
    merge: MergeLimits = field(default_factory=MergeLimits)
    history: RevisionLimits = field(default_factory=RevisionLimits)
    pack: PackWriteLimits = field(default_factory=PackWriteLimits)

    def __post_init__(self):
        if (not isinstance(self.merge, MergeLimits) or not isinstance(self.history, RevisionLimits)
                or not isinstance(self.pack, PackWriteLimits)):
            raise TypeError("select typed merge, history and pack limits")


@dataclass(frozen=True, slots=True)
class BareMergePlan:
    base: ObjectId
    head: ObjectId
    method: MergeMethod
    ancestor: ObjectId | None
    explicit_ancestor: ObjectId | None
    state: str
    tree: ObjectId | None
    parents: tuple[ObjectId, ...]
    target: ObjectId | None
    conflicts: tuple[MergeConflict, ...]
    objects: tuple[RawObject, ...] = field(repr=False)
    config: bytes = field(repr=False)
    limits: BareMergeLimits


@dataclass(frozen=True, slots=True)
class PreparedMerge:
    plan: BareMergePlan
    target: ObjectId
    bundle: PackBundle = field(repr=False)


def _profile(repo):
    if not repo.bare:
        raise UnsupportedFormat("bare merge planning requires an explicit bare repository")
    data = read_file(repo.git_dir, repo.git_dir / "config", 1024 * 1024)
    config = parse_config(data)
    if not config.bare or config.object_format != repo.object_format or config.ref_storage != "files":
        raise UnsupportedFormat("bare merge profile changed or uses unsupported ref storage")
    check_repository_features(repo.git_dir, config)
    check_history_profile(repo)
    worktree_policy(config)
    if any(e.section == "merge" and e.subsection is not None for e in config.values.entries):
        raise UnsupportedFormat("custom merge drivers require a separate profile")
    try:
        attributes = read_file(repo.git_dir, repo.git_dir / "info/attributes", 1024 * 1024)
    except FileNotFoundError:
        attributes = b""
    if any(line.strip() and not line.lstrip().startswith(b"#") for line in attributes.splitlines()):
        raise UnsupportedFormat("repository attribute overrides require a separate merge profile")
    return data


def _attributes(repo, trees, budget):
    seen = set()
    for tree in trees:
        for path, (oid, _) in tree.items():
            if path.rsplit(b"/", 1)[-1].lower() != b".gitattributes" or oid in seen:
                continue
            seen.add(oid)
            data = repo.objects.read(oid).data
            budget.add(len(data))
            validate_attributes(data)
            for line in data.splitlines():
                if not line.strip() or line.lstrip().startswith(b"#"):
                    continue
                if any(token.lstrip(b"-!").split(b"=", 1)[0] in (b"merge", b"binary")
                       for token in line.split()[1:]):
                    raise UnsupportedFormat("merge attributes require a separate merge profile")


def plan_bare_merge(repo, base, head, *, method=MergeMethod.GIT_DEFAULT, ancestor=None, limits=None):
    """Compute an exact-commit proposal without writing objects, refs or files."""
    limits = limits or BareMergeLimits()
    if not isinstance(limits, BareMergeLimits):
        raise TypeError("select BareMergeLimits")
    method = MergeMethod(method)
    config = _profile(repo)
    if any(not isinstance(oid, ObjectId) or oid.format != repo.object_format for oid in (base, head)):
        raise TypeError("select base and head ObjectIds in the repository format")
    base_commit, _ = read_commit(repo, base)
    head_commit, _ = read_commit(repo, head)
    integrated = repo.is_ancestor(head, base, limits=limits.history)
    forward = False if integrated else repo.is_ancestor(base, head, limits=limits.history)
    if ancestor is not None and (integrated or forward):
        if ancestor != (head if integrated else base):
            raise ValueError("explicit ancestor is not the verified best common ancestor")
    if not integrated and not forward and method is MergeMethod.FF_ONLY:
        raise MergeRefused("fast-forward-only refuses divergent histories")
    selected = head if integrated else base if forward else None
    if not integrated and not forward:
        bases = repo.merge_bases(base, head, limits=limits.history)
        if not bases:
            raise UnsupportedFormat("unrelated-history merges require a separate policy")
        if ancestor is None:
            if len(bases) != 1:
                raise UnsupportedFormat("select one of the multiple best merge bases explicitly")
            selected = bases[0]
        elif not isinstance(ancestor, ObjectId) or ancestor not in bases:
            raise ValueError("explicit ancestor must be a verified best common ancestor")
        else:
            selected = ancestor
    budget = _Budget(limits.merge.checkout)
    trees = tuple(_tree(repo, oid, limits.merge.checkout, budget) for oid in (selected, base, head))
    _attributes(repo, trees, budget)
    if integrated or forward and method in (MergeMethod.GIT_DEFAULT, MergeMethod.FF_ONLY):
        return BareMergePlan(base, head, method, selected, ancestor,
            "up-to-date" if integrated else "fast-forward", base_commit.tree if integrated else head_commit.tree,
            (), base if integrated else head, (), (), config, limits)
    parents = (base,) if method is MergeMethod.SQUASH else (base, head)
    overlay, index, conflicts, _ = _merge_entries(repo, selected, base, head, limits.merge,
        markers=False, trees=trees, budget=budget)
    tree = None
    if not conflicts:
        checkout = limits.merge.checkout
        # Validate every result leaf against the per-file bound, including
        # one-sided additions that did not need text reconciliation.
        for entry in index.entries:
            if len(overlay.read(entry.oid).data) > checkout.max_file_bytes:
                raise ObjectLimitExceeded("merge result file byte limit exceeded")
        tree = write_tree(replace(repo, objects=overlay), index,
            HistoryLimits(max_paths=checkout.max_paths, max_depth=checkout.max_depth, max_bytes=checkout.max_bytes))
    generated = tuple(raw for _, raw in sorted(overlay.added.items(), key=lambda pair: pair[0].hex))
    return BareMergePlan(base, head, method, selected, ancestor, "conflicted" if conflicts else "ready",
        tree, parents, None, tuple(conflicts[path] for path in sorted(conflicts)), generated, config, limits)


def prepare_bare_merge(repo, plan, *, author, committer, message):
    """Revalidate a proposal and create a complete pack entirely in memory."""
    if not isinstance(plan, BareMergePlan):
        raise TypeError("select a BareMergePlan")
    if plan_bare_merge(repo, plan.base, plan.head, method=plan.method,
                       ancestor=plan.explicit_ancestor, limits=plan.limits) != plan:
        raise MergeRefused("merge inputs changed; review a fresh proposal")
    if plan.conflicts:
        raise MergeRefused("resolve conflicts on the source branch before publication")
    validate_identity(author)
    validate_identity(committer)
    if not isinstance(message, bytes):
        raise TypeError("merge message must be bytes")
    if len(message) > plan.limits.merge.checkout.max_bytes:
        raise ObjectLimitExceeded("merge message byte limit exceeded")
    overlay = _Overlay(repo.objects)
    for raw in plan.objects:
        overlay.write(raw)
    target = plan.target
    if target is None:
        target = overlay.write(Commit.create(plan.tree, author=author, committer=committer,
            message=message, parents=plan.parents).to_raw())
    return PreparedMerge(plan, target, write_pack(overlay, (target,), limits=plan.limits.pack))


def publish_bare_merge(repo, prepared, *, base_ref, head_ref, policy, limits=None, cancel=None):
    """Publish verified intake while locking both reviewed branch tips.

    The caller supplies its explicit receive trust/profile and policy. Host
    authorization, review and method configuration remain caller-owned.
    """
    from .names import validate_refname
    from .push_protocol import PushCommand
    from .receive import ReceivePolicy
    from .refs import DirectRef, RefConflict
    from .ref_transaction import RefGuard

    if not isinstance(prepared, PreparedMerge) or not isinstance(policy, ReceivePolicy):
        raise TypeError("select PreparedMerge and explicit ReceivePolicy")
    for name in (base_ref, head_ref):
        validate_refname(name)
        if not name.startswith("refs/heads/") or len(name) > 1024:
            raise UnsupportedFormat("bare merge publication selects bounded branch refs")
    if base_ref.casefold() == head_ref.casefold():
        raise ValueError("select distinct destination and source branches")
    plan = prepared.plan
    if not isinstance(plan, BareMergePlan):
        raise TypeError("select a BareMergePlan")
    if plan_bare_merge(repo, plan.base, plan.head, method=plan.method,
                       ancestor=plan.explicit_ancestor, limits=plan.limits) != plan:
        raise MergeRefused("merge inputs changed; review a fresh proposal")
    if plan.conflicts or plan.state == "up-to-date":
        raise MergeRefused("conflicted or already integrated proposals have no publication")
    if repo.refs.read(base_ref) != DirectRef(plan.base) or repo.refs.read(head_ref) != DirectRef(plan.head):
        raise RefConflict("reviewed source or destination tip changed")
    bundle = prepared.bundle
    if not isinstance(bundle, PackBundle) or bundle.format != repo.object_format:
        raise InvalidObject("prepared merge pack format differs from storage")
    pack = PackFile(bundle.pack, PackIndex.from_bytes(bundle.index, bundle.format))
    raw = pack.read(prepared.target)
    if raw.kind is not ObjectType.COMMIT:
        raise InvalidObject("prepared merge target must be a commit")
    result = Commit.from_bytes(raw.data, repo.object_format)
    if (result.tree != plan.tree or (plan.target is not None and prepared.target != plan.target)
            or (plan.target is None and result.parents != plan.parents)):
        raise MergeRefused("prepared target differs from the reviewed tree or parents")
    selected = replace(policy, ref_guards=(*policy.ref_guards, RefGuard(head_ref, plan.head)))
    command = PushCommand(base_ref.encode("ascii"), plan.base, prepared.target)
    return repo.receive((command,), bundle.pack, policy=selected, limits=limits, cancel=cancel, coordinated=True)
