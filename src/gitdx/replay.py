"""Bounded single-commit replay with explicit single-parent completion."""

from dataclasses import dataclass, field, replace
import hashlib
import json

from .checkout import (CheckoutChange, CheckoutConflict, CheckoutRecoveryRequired,
                       _Budget, _capture, _index_bytes, _parents, _profile, _tree,
                       _value_id, plan_checkout)
from .errors import GitdxError, UnsupportedFormat
from .filesystem import check_path
from .history import HistoryLimits, read_commit, validate_identity, write_tree
from .index import Index
from .merge import MergeConflict, MergeLimits, _Overlay, _empty_plan, _merge_entries, _snapshot
from .object_store import ObjectLimitExceeded
from .objects import Commit, ObjectId, ObjectType
from .refs import RefConflict
from .working_tree import WorkingTree, WorktreeLimits
from .worktree_policy import validate_attributes
from .worktree_transaction import (MetadataChange, MutationPlan, _guard, apply_mutation,
                                   load_mutation, make_mutation, metadata, recover_mutation)


@dataclass(frozen=True, slots=True)
class ReplayPlan:
    operation: str
    revision: str | ObjectId
    head: ObjectId
    source: ObjectId
    parent: ObjectId
    limits: MergeLimits
    index: Index
    conflicts: tuple[MergeConflict, ...]
    mutation: MutationPlan
    objects: tuple = field(default=(), repr=False)

    @property
    def changes(self):return self.mutation.changes


@dataclass(frozen=True, slots=True)
class ReplayResult:
    state: str
    operation: str
    head: ObjectId
    source: ObjectId
    conflicts: tuple[MergeConflict, ...] = ()


def _attributes(repo):
    data=metadata(repo,"info/attributes")
    if data is not None:
        validate_attributes(data)
        return hashlib.sha256(data).hexdigest()
    return None


def _head_name(operation):return "CHERRY_PICK_HEAD" if operation=="cherry-pick" else "REVERT_HEAD"


def _plan(repo, revision, operation, *, expected_head, limits=None):
    if operation not in ("cherry-pick","revert"):raise ValueError("unknown replay operation")
    limits=limits or MergeLimits()
    if not isinstance(limits,MergeLimits):raise TypeError("select MergeLimits for replay")
    _profile(repo);head=repo.refs.resolve().oid
    if head is None:raise UnsupportedFormat("replay requires an existing HEAD commit")
    if head!=expected_head:raise RefConflict("HEAD differs from its expected value")
    attributes=_attributes(repo)
    clean=plan_checkout(repo,head,limits=limits.checkout)
    source=repo.resolve(revision);selected,size=read_commit(repo,source)
    if len(selected.parents)!=1:raise UnsupportedFormat("replay selects exactly one single-parent commit")
    parent=selected.parents[0];original,parent_size=read_commit(repo,parent)
    if selected.tree==original.tree:raise UnsupportedFormat("empty source changes are outside the replay profile")
    budget=_Budget(limits.checkout);budget.add(size);budget.add(parent_size)
    base,other=(parent,source) if operation=="cherry-pick" else (source,parent)
    overlay,index,conflicts,working=_merge_entries(repo,base,head,other,limits,budget=budget,label=_head_name(operation).encode("ascii"))
    if not conflicts and {e.path:(e.oid,e.mode) for e in index.entries}==_tree(repo,head,limits.checkout,budget):
        raise UnsupportedFormat("replay would be empty; no operation was started")
    checkout=_snapshot(repo,overlay,working,limits.checkout)
    before,after=dict(checkout.before),dict(checkout.after)
    guarded=set(conflicts)
    for path in tuple(guarded):guarded.update(_parents(path))
    for path in guarded:
        if path not in before:before[path]=_capture(repo.work_tree,path,budget);after[path]=before[path]
    if len(before)>limits.checkout.max_paths:raise ObjectLimitExceeded("replay expanded path limit exceeded")
    changes={c.path:c for c in checkout.changes}
    for path in guarded:
        changes.setdefault(path,CheckoutChange(path,before[path].mode if before[path] else None,after[path].mode if after[path] else None,
                                               _value_id(before[path],repo.object_format),_value_id(after[path],repo.object_format)))
    checkout=replace(checkout,new_index=index.encode(repo.index.limits),changes=tuple(changes[p] for p in sorted(changes)),
                     before=tuple(sorted(before.items())),after=tuple(sorted(after.items())))
    git_changes=(MetadataChange("ORIG_HEAD",metadata(repo,"ORIG_HEAD"),head.hex.encode()+b"\n"),
                 MetadataChange(_head_name(operation),None,source.hex.encode()+b"\n"))
    context={"head":head.hex,"source":source.hex,"parent":parent.hex,"attributes":attributes}
    mutation=make_mutation(repo,checkout,operation+"-begin",metadata_changes=git_changes,context=context)
    if (clean.old_index,clean.head,clean.config)!=(checkout.old_index,checkout.head,checkout.config) or _attributes(repo)!=attributes:
        raise CheckoutConflict("replay inputs changed during planning")
    objects=tuple(raw for _,raw in sorted(overlay.added.items(),key=lambda v:v[0].hex) if raw.kind is ObjectType.BLOB)
    return ReplayPlan(operation,revision,head,source,parent,limits,index,tuple(sorted(conflicts.values(),key=lambda c:c.path)),mutation,objects)


def plan_cherry_pick(repo, revision, *, expected_head, limits=None):
    """Preview one single-parent commit applied to the explicit destination."""
    return _plan(repo,revision,"cherry-pick",expected_head=expected_head,limits=limits)


def plan_revert(repo, revision, *, expected_head, limits=None):
    """Preview reversing one single-parent commit at an explicit destination."""
    return _plan(repo,revision,"revert",expected_head=expected_head,limits=limits)


def _apply(repo, plan, operation):
    if not isinstance(plan,ReplayPlan) or plan.operation!=operation:raise TypeError("review a plan for the selected replay operation")
    def validate():
        if _plan(repo,plan.revision,operation,expected_head=plan.head,limits=plan.limits)!=plan:
            raise CheckoutConflict("replay inputs changed; review a fresh plan")
        for raw in plan.objects:repo.objects.write(raw)
    apply_mutation(repo,plan.mutation,validate=validate)
    return ReplayResult("conflicted" if plan.conflicts else "ready",operation,plan.head,plan.source,plan.conflicts)


def apply_cherry_pick(repo, plan):return _apply(repo,plan,"cherry-pick")


def apply_revert(repo, plan):return _apply(repo,plan,"revert")


def _active(repo, operation):
    for name in ("operation-state","checkout-state","merge-state","ref-transaction-state",
                 "MERGE_HEAD","REVERT_HEAD" if operation=="cherry-pick" else "CHERRY_PICK_HEAD","rebase-merge","rebase-apply","sequencer"):
        path=repo.git_dir/name;check_path(repo.git_dir,path)
        if path.exists():raise CheckoutRecoveryRequired("recover the pending repository operation first")
    loaded,record,changes,oid=load_mutation(repo,state_name="replay-state")
    receipt,refs,*_=loaded
    if receipt["phase"]!="committed" or record["name"]!=operation+"-begin" or oid is not None:
        raise CheckoutRecoveryRequired("active state belongs to another replay operation")
    _guard(repo,receipt,refs,record,changes,oid,after=True)
    context=record["context"]
    try:
        head,source,parent=(ObjectId(context[key],repo.object_format) for key in ("head","source","parent"))
        selected,_=read_commit(repo,source);read_commit(repo,head);read_commit(repo,parent)
        if selected.parents!=(parent,) or repo.refs.resolve().oid!=head:raise ValueError("replay context does not match its commits")
        if _attributes(repo)!=context["attributes"]:raise CheckoutConflict("replay attributes changed")
    except (ValueError,TypeError,KeyError,GitdxError) as error:
        if isinstance(error,CheckoutConflict):raise
        raise CheckoutRecoveryRequired("invalid replay context; preserve it for inspection") from error
    return loaded,record,head,source


def _resolution(repo, loaded, limits):
    index_bytes=_index_bytes(repo);index=repo.index.read()
    if any(e.stage for e in index.entries):raise CheckoutConflict("resolve and stage every replay conflict before completing")
    checkout_limits=loaded[-1]
    work=WorkingTree(repo,limits=WorktreeLimits(checkout_limits.max_paths,checkout_limits.max_file_bytes,checkout_limits.max_bytes))
    # Revalidate configuration, path aliases and attributes, including untracked
    # attribute files; resolution may contain deliberate unrelated tracked edits.
    work._paths(index,force=True)
    for entry in index.entries:
        if entry.path.split(b"/")[-1].lower()==b".gitattributes":validate_attributes(repo.objects.read(entry.oid).data)
    overlay=_Overlay(repo.objects)
    tree=write_tree(replace(repo,objects=overlay),index,limits)
    return index_bytes,tree,tuple(overlay.added.values())


def _finish(repo, operation, *, author, committer, message, expected_head, expected_source, resolved=False, limits=None):
    if resolved is not True:raise CheckoutConflict("explicitly confirm replay resolution")
    loaded,record,head,source=_active(repo,operation)
    if (head,source)!=(expected_head,expected_source):raise RefConflict("replay commits differ from the expected values")
    validate_identity(author);validate_identity(committer)
    if not isinstance(message,bytes):raise TypeError("replay commit message must be bytes")
    limits=limits or HistoryLimits()
    if not isinstance(limits,HistoryLimits):raise TypeError("select HistoryLimits for replay completion")
    if len(message)>limits.max_bytes:raise ObjectLimitExceeded("replay commit message exceeded")
    index_bytes,tree,objects=_resolution(repo,loaded,limits)
    if tree==read_commit(repo,head)[0].tree:raise CheckoutConflict("resolved replay is empty; explicitly abort it")
    raw=Commit.create(tree,author=author,committer=committer,message=message,parents=(head,)).to_raw()
    oid=raw.oid(repo.object_format)
    overlay=_Overlay(repo.objects)
    for value in (*objects,raw):overlay.write(value)
    checkout=_empty_plan(repo,loaded,index_bytes or Index(format=repo.object_format).encode())
    name=_head_name(operation)
    mutation=make_mutation(replace(repo,objects=overlay),checkout,operation+"-finish",metadata_changes=(MetadataChange(name,metadata(repo,name),None),),
        new_oid=oid,context={"replay_token":loaded[0]["token"]})
    def validate():
        current,_,_,_=_active(repo,operation)
        if current[0]["token"]!=loaded[0]["token"] or _resolution(repo,current,limits)[:2]!=(index_bytes,tree):
            raise CheckoutConflict("replay resolution changed before publication")
        for value in objects:repo.objects.write(value)
        repo.objects.write(raw)
    apply_mutation(repo,mutation,validate=validate)
    return oid


def finish_cherry_pick(repo, **options):return _finish(repo,"cherry-pick",**options)


def finish_revert(repo, **options):return _finish(repo,"revert",**options)


def _plan_abort(repo, operation, *, discard_tracked=False):
    if type(discard_tracked) is not bool:raise TypeError("tracked discard must be an explicit boolean")
    loaded,record,_,_=_active(repo,operation)
    receipt,_,before,after,original_index,replayed_index,limits=loaded
    budget=_Budget(limits);current={p:_capture(repo.work_tree,p,budget) for p in before}
    index_bytes=_index_bytes(repo)
    if not discard_tracked and (current!=after or index_bytes!=replayed_index):
        raise CheckoutConflict("replay resolution changed; review explicit tracked discard before abort")
    replayed=Index.from_bytes(replayed_index,repo.object_format);now=repo.index.read()
    affected=set(before)
    if tuple(e for e in now.entries if e.path not in affected)!=tuple(e for e in replayed.entries if e.path not in affected):
        raise CheckoutConflict("staging outside the replay would be lost by abort")
    removed_dirs={p for p,value in current.items() if value and value.mode==0o40000 and (before[p] is None or before[p].mode!=0o40000)}
    if removed_dirs:
        work=WorkingTree(repo,limits=WorktreeLimits(limits.max_paths,limits.max_file_bytes,limits.max_bytes))
        if any(path not in before and _parents(path)&removed_dirs for path in work._paths(now,force=True)):
            raise CheckoutConflict("untracked content prevents replay abort")
    changes=tuple(CheckoutChange(p,current[p].mode if current[p] else None,before[p].mode if before[p] else None,
                                _value_id(current[p],repo.object_format),_value_id(before[p],repo.object_format))
                  for p in sorted(before) if current[p]!=before[p])
    checkout=replace(_empty_plan(repo,loaded,original_index or Index(format=repo.object_format).encode()),
        changes=changes,before=tuple(sorted(current.items())),after=tuple(sorted(before.items())))
    git_changes=tuple(MetadataChange(c["name"],metadata(repo,c["name"]),bytes.fromhex(c["before"]) if c["before"] is not None else None) for c in record["git"])
    return make_mutation(repo,checkout,operation+"-abort",metadata_changes=git_changes,
        context={"replay_token":receipt["token"],"discard_tracked":discard_tracked},remove_index=original_index is None)


def plan_abort_cherry_pick(repo, *, discard_tracked=False):return _plan_abort(repo,"cherry-pick",discard_tracked=discard_tracked)


def plan_abort_revert(repo, *, discard_tracked=False):return _plan_abort(repo,"revert",discard_tracked=discard_tracked)


def _abort(repo, plan, operation):
    if not isinstance(plan,MutationPlan) or plan.operation!=operation+"-abort":raise TypeError("review an abort plan for the selected replay operation")
    context=json.loads(plan.context)
    def validate():
        if _plan_abort(repo,operation,discard_tracked=context["discard_tracked"])!=plan:
            raise CheckoutConflict("replay abort inputs changed; review a fresh plan")
    return apply_mutation(repo,plan,validate=validate)


def abort_cherry_pick(repo, plan):return _abort(repo,plan,"cherry-pick")


def abort_revert(repo, plan):return _abort(repo,plan,"revert")


def recover_replay(repo):
    """Recover an interrupted begin/finish/abort, preserving the active replay."""
    _,record,_,_=load_mutation(repo)
    if record["name"].rsplit("-",1)[0] not in ("cherry-pick","revert"):
        raise CheckoutRecoveryRequired("pending journal is not a replay operation")
    return recover_mutation(repo)
