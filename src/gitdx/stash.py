"""Explicit plans for tracked-only native stash capture and application."""

from dataclasses import dataclass, field, replace
from hashlib import sha256

from .checkout import (CheckoutChange, CheckoutConflict, CheckoutLimits, _Budget, _index_bytes,
                       _plan_checkout, _profile, _tree, plan_checkout)
from .errors import UnsupportedFormat
from .history import HistoryLimits, validate_identity, write_tree
from .index import Index, IndexEntry
from .merge import MergeConflict, MergeLimits, _merge_entries, _Overlay, _snapshot
from .object_store import ObjectLimitExceeded
from .objects import Blob, Commit, ObjectId, ObjectType, RawObject
from .reflog import ReflogUpdate
from .refs import DirectRef, RefConflict
from .reset_restore import _entries, _index, _index_changes, _reference_plan
from .stash_metadata import (MAX_STASH_LOG, STASH_LOG, STASH_REF, StashLogRecord,
                             attributes_stamp, read_stash_metadata, ref_bytes,
                             stash_identity, stash_trees, without_entry)
from .working_tree import WorkingTree
from .worktree_transaction import MetadataChange, MutationPlan, apply_mutation, make_mutation


_REGULAR = (0o100644, 0o100755)
_MAX_MESSAGE = 64 * 1024


@dataclass(frozen=True, slots=True)
class StashEntry:
    position: int
    oid: ObjectId
    reflog_sha256: str
    identity: bytes
    message: bytes


@dataclass(frozen=True, slots=True)
class StashInspection:
    entry: StashEntry
    base: ObjectId
    index_commit: ObjectId
    worktree_tree: ObjectId
    index_tree: ObjectId
    staged_changes: tuple[CheckoutChange, ...]
    unstaged_changes: tuple[CheckoutChange, ...]


@dataclass(frozen=True, slots=True)
class StashCapturePlan:
    head: ObjectId
    oid: ObjectId
    index_commit: ObjectId
    index_tree: ObjectId
    worktree_tree: ObjectId
    identity: bytes
    message: bytes
    index_message: bytes
    reflog_message: bytes
    limits: CheckoutLimits
    index_changes: tuple[CheckoutChange, ...]
    mutation: MutationPlan = field(repr=False)
    objects: tuple[RawObject, ...] = field(repr=False)

    @property
    def worktree_changes(self):
        return self.mutation.changes


@dataclass(frozen=True, slots=True)
class StashApplyPlan:
    entry: StashEntry
    head: ObjectId
    restore_index: bool
    limits: MergeLimits
    conflicts: tuple[MergeConflict, ...]
    index_conflicts: tuple[MergeConflict, ...]
    index_changes: tuple[CheckoutChange, ...]
    mutation: MutationPlan | None = field(repr=False)
    objects: tuple[RawObject, ...] = field(repr=False)

    @property
    def worktree_changes(self):
        return self.mutation.changes if self.mutation else ()


@dataclass(frozen=True, slots=True)
class StashResult:
    oid: ObjectId
    head: ObjectId
    cleanup_pending: bool


@dataclass(frozen=True, slots=True)
class StashDropPlan:
    entry: StashEntry
    head: ObjectId
    replacement_tip: ObjectId | None
    limits: CheckoutLimits
    mutation: MutationPlan = field(repr=False)


def _stack(log, records):
    digest = sha256(log or b'').hexdigest()
    return tuple(StashEntry(position, record.new, digest, record.update.identity, record.update.message)
                 for position, record in enumerate(reversed(records)))


def list_stashes(repo):
    """Return native stash entries, newest first, with an exact stack identity."""
    _profile(repo)
    _, log, records = read_stash_metadata(repo)
    return _stack(log, records)


def _select(repo, entry):
    if not isinstance(entry, StashEntry):
        raise TypeError('select an exact StashEntry from list_stashes')
    ref, log, records = read_stash_metadata(repo)
    entries = _stack(log, records)
    if type(entry.position) is not int or not 0 <= entry.position < len(entries) or entries[entry.position] != entry:
        raise RefConflict('stash stack changed since selection')
    return ref, log, records


def inspect_stash(repo, entry, *, limits=None):
    """Inspect the native base, staged tree and unstaged changes of one stash."""
    _profile(repo)
    limits = CheckoutLimits() if limits is None else limits
    _select(repo, entry)
    base, index, working_tree, index_tree, (original, staged, working) = stash_trees(repo, entry.oid, limits)
    _select(repo, entry)
    return StashInspection(entry, base, index, working_tree, index_tree,
                           _index_changes(original, staged), _index_changes(staged, working))


def _head(repo, expected_head):
    head = repo.refs.resolve().oid
    if head is None:
        raise UnsupportedFormat('stash requires an existing HEAD commit')
    if head != expected_head:
        raise RefConflict('stash HEAD differs from the expected commit')
    return head


def _stash_index(repo):
    index = _index(repo)
    if any(entry.assume_valid for entry in index.entries):
        raise UnsupportedFormat('stash requires ordinary index entries without assume-unchanged flags')
    return index


def _context(repo, attributes, oid, position):
    return {'repository': stash_identity(repo), 'attributes': attributes, 'stash': oid.hex, 'position': position}


def _metadata_changes(ref, log, *, new_ref, new_log):
    return (MetadataChange(STASH_LOG, log, new_log), MetadataChange(STASH_REF, ref, new_ref))


def _working_snapshot(repo, checkout, staged, original, overlay):
    before = dict(checkout.before)
    for path in original.keys() - staged.keys():
        if before[path] is not None and before[path].mode != 0o40000:
            raise CheckoutConflict('stash cleanup would touch an untracked staged-deletion path')
    profile = WorkingTree(repo)
    working = {}
    for path, (_, previous_mode) in staged.items():
        value = before[path]
        if value is None:
            continue
        mode = value.mode
        if mode == 0o40000:
            raise CheckoutConflict('a tracked stash path is obstructed by a directory')
        if mode in _REGULAR:
            if not profile.symlinks and previous_mode == 0o120000:
                mode = previous_mode
            elif not profile.filemode and previous_mode in _REGULAR:
                mode = previous_mode
        working[path] = (overlay.write(Blob(value.data).to_raw()), mode)
    return working


def _as_index(repo, values):
    return Index(tuple(IndexEntry(path, oid, mode) for path, (oid, mode) in values.items()), repo.object_format)


def plan_stash_capture(repo, *, expected_head, identity, message, index_message=b'index snapshot\n',
                       reflog_message=None, limits=None):
    """Preview native stash objects, an exact append and tracked cleanup."""
    _profile(repo)
    limits = CheckoutLimits() if limits is None else limits
    validate_identity(identity)
    if not isinstance(message, bytes) or not isinstance(index_message, bytes):
        raise TypeError('stash commit messages must be immutable bytes')
    if reflog_message is None:
        reflog_message = message.partition(b'\n')[0]
    update = ReflogUpdate(identity, reflog_message)
    if sum(map(len, (identity, message, index_message, reflog_message))) > _MAX_MESSAGE:
        raise ObjectLimitExceeded('stash commit and reflog metadata exceed their byte limit')
    head = _head(repo, expected_head)
    attributes = attributes_stamp(repo)
    ref, log, records = read_stash_metadata(repo)
    index = _stash_index(repo)
    staged = _entries(index)
    original = _tree(repo, head, limits, _Budget(limits))
    checkout = _plan_checkout(repo, head, overwrite_tracked=True, limits=limits)
    if (_entries(_stash_index(repo)) != staged or _index_bytes(repo) != checkout.old_index or
            checkout.source_value != DirectRef(head)):
        raise CheckoutConflict('stash inputs changed during capture planning')
    overlay = _Overlay(repo.objects)
    virtual = replace(repo, objects=overlay)
    working = _working_snapshot(repo, checkout, staged, original, overlay)
    if original == staged == working:
        raise CheckoutConflict('stash capture has no tracked changes')
    history = HistoryLimits(max_bytes=limits.max_bytes, max_paths=limits.max_paths, max_depth=limits.max_depth)
    index_tree = write_tree(virtual, index, history)
    working_tree = write_tree(virtual, _as_index(repo, working), history)
    index_commit = overlay.write(Commit.create(index_tree, author=identity, committer=identity,
                                               message=index_message, parents=(head,)).to_raw())
    oid = overlay.write(Commit.create(working_tree, author=identity, committer=identity,
                                     message=message, parents=(head, index_commit)).to_raw())
    stash_trees(virtual, oid, limits)
    old = records[-1].new if records else ObjectId('0' * repo.object_format.hex_size, repo.object_format)
    new_log = (log or b'') + StashLogRecord(old, oid, update).encode()
    if len(new_log) > MAX_STASH_LOG:
        raise ObjectLimitExceeded('stash reflog exceeds its byte limit')
    git_changes = _metadata_changes(ref, log, new_ref=ref_bytes(oid), new_log=new_log)
    mutation = make_mutation(repo, checkout, 'stash-capture', metadata_changes=git_changes,
                             context=_context(repo, attributes, oid, 0))
    if attributes_stamp(repo) != attributes or read_stash_metadata(repo)[:2] != (ref, log):
        raise CheckoutConflict('stash metadata changed during capture planning')
    objects = tuple(overlay.added.values())
    return StashCapturePlan(head, oid, index_commit, index_tree, working_tree, identity, message,
                            index_message, reflog_message, limits, _index_changes(staged, original), mutation, objects)


def capture_stash(repo, plan):
    """Save a reviewed tracked snapshot and clean only the reviewed paths."""
    if not isinstance(plan, StashCapturePlan):
        raise TypeError('review a StashCapturePlan first')

    def validate():
        fresh = plan_stash_capture(repo, expected_head=plan.head, identity=plan.identity, message=plan.message,
                                   index_message=plan.index_message, reflog_message=plan.reflog_message, limits=plan.limits)
        if fresh != plan:
            raise CheckoutConflict('stash capture inputs changed; review a fresh plan')
        for raw in plan.objects:
            repo.objects.write(raw)

    result = apply_mutation(repo, plan.mutation, validate=validate)
    return StashResult(plan.oid, result.head, result.cleanup_pending)


def plan_stash_apply(repo, entry, *, expected_head, restore_index, limits=None):
    """Preview applying one stash to a clean checkout, with an explicit index policy."""
    _profile(repo)
    limits = MergeLimits() if limits is None else limits
    if not isinstance(limits, MergeLimits) or type(restore_index) is not bool:
        raise TypeError('stash apply requires MergeLimits and an explicit boolean index policy')
    head = _head(repo, expected_head)
    attributes = attributes_stamp(repo)
    ref, log, _ = _select(repo, entry)
    _stash_index(repo)
    clean = plan_checkout(repo, head, limits=limits.checkout)
    if clean.source_value != DirectRef(head):
        raise RefConflict('stash HEAD changed during apply planning')
    budget = _Budget(limits.checkout)
    base, index_commit, _, _, (original, staged, working) = stash_trees(repo, entry.oid, limits.checkout, budget)
    current = _tree(repo, head, limits.checkout, budget)
    work = [0]
    overlay, _, conflicts, wanted = _merge_entries(repo, base, head, entry.oid, limits, markers=False,
                                                    trees=(original, current, working), budget=budget, work=work)
    index_conflicts = {}
    if restore_index:
        index_overlay, index, index_conflicts, _ = _merge_entries(repo, base, head, index_commit, limits,
            markers=False, trees=(original, current, staged), budget=budget, work=work)
        overlay.added.update(index_overlay.added)
    else:
        # Git's plain apply leaves changes to existing tracked entries unstaged
        # and retains new paths as index additions at their merged working bytes.
        added = {path: value for path, value in wanted.items() if path not in current}
        index = _as_index(repo, current | added)
    if conflicts or index_conflicts:
        return StashApplyPlan(entry, head, restore_index, limits,
                              tuple(sorted(conflicts.values(), key=lambda c: c.path)),
                              tuple(sorted(index_conflicts.values(), key=lambda c: c.path)), (), None, ())
    checkout = _snapshot(repo, overlay, wanted, limits.checkout)
    index_changes = _index_changes(current, _entries(index))
    encoded = index.encode(repo.index.limits) if index_changes else checkout.old_index
    if encoded is None:
        encoded = index.encode(repo.index.limits)
    checkout = replace(checkout, new_index=encoded)
    if (checkout.head, checkout.source_value, checkout.old_index, checkout.config) != (
            clean.head, clean.source_value, clean.old_index, clean.config) or attributes_stamp(repo) != attributes:
        raise CheckoutConflict('stash apply inputs changed while planning')
    _select(repo, entry)
    git_changes = _metadata_changes(ref, log, new_ref=ref, new_log=log)
    mutation = make_mutation(repo, checkout, 'stash-apply', metadata_changes=git_changes,
                             context=_context(repo, attributes, entry.oid, entry.position))
    objects = tuple(raw for _, raw in sorted(overlay.added.items(), key=lambda pair: pair[0].hex)
                    if raw.kind is ObjectType.BLOB)
    return StashApplyPlan(entry, head, restore_index, limits, (), (), index_changes, mutation, objects)


def apply_stash(repo, plan):
    """Apply a reviewed clean stash plan while retaining the stash entry."""
    if not isinstance(plan, StashApplyPlan):
        raise TypeError('review a StashApplyPlan first')
    if plan.mutation is None:
        raise CheckoutConflict('stash apply has conflicts; working files, index and stash were preserved')

    def validate():
        fresh = plan_stash_apply(repo, plan.entry, expected_head=plan.head,
                                 restore_index=plan.restore_index, limits=plan.limits)
        if fresh != plan:
            raise CheckoutConflict('stash apply inputs changed; review a fresh plan')
        for raw in plan.objects:
            repo.objects.write(raw)

    result = apply_mutation(repo, plan.mutation, validate=validate)
    return StashResult(plan.entry.oid, result.head, result.cleanup_pending)


def plan_stash_drop(repo, entry, *, expected_head, limits=None):
    """Review removal of one exact tracked-only reflog entry and its ref effect."""
    _profile(repo)
    limits = CheckoutLimits() if limits is None else limits
    head = _head(repo, expected_head)
    attributes = attributes_stamp(repo)
    ref, log, records = _select(repo, entry)
    _stash_index(repo)
    stash_trees(repo, entry.oid, limits)
    index_bytes = _index_bytes(repo)
    checkout = _reference_plan(repo, index_bytes if index_bytes is not None else
                               Index(format=repo.object_format).encode(repo.index.limits), limits)
    if (checkout.source_value != DirectRef(head) or checkout.old_index != index_bytes or
            attributes_stamp(repo) != attributes):
        raise CheckoutConflict('stash drop inputs changed while planning')
    _select(repo, entry)
    new_ref, new_log = without_entry(records, entry.position)
    tip = ObjectId(new_ref[:-1].decode('ascii'), repo.object_format) if new_ref is not None else None
    mutation = make_mutation(repo, checkout, 'stash-drop',
        metadata_changes=_metadata_changes(ref, log, new_ref=new_ref, new_log=new_log),
        context=_context(repo, attributes, entry.oid, entry.position), remove_index=index_bytes is None)
    return StashDropPlan(entry, head, tip, limits, mutation)


def drop_stash(repo, plan):
    """Drop only the reviewed stash entry, leaving HEAD, index and worktree alone."""
    if not isinstance(plan, StashDropPlan):
        raise TypeError('review a StashDropPlan first')

    def validate():
        if plan_stash_drop(repo, plan.entry, expected_head=plan.head, limits=plan.limits) != plan:
            raise CheckoutConflict('stash drop inputs changed; review a fresh plan')

    result = apply_mutation(repo, plan.mutation, validate=validate)
    return StashResult(plan.entry.oid, result.head, result.cleanup_pending)
