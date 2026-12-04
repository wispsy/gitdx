"""Bounded linear replay into a new branch, independent of the working index."""

from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
import hashlib
from itertools import islice
import json
import re
import uuid

from .bare_merge import _attributes
from .checkout import CheckoutLimits, _Budget, _plan_checkout, _profile, _tree
from .config import parse_config
from .errors import GitdxError, InvalidObject, UnsupportedFormat
from .filesystem import check_path, read_file, replace_file, storage_unlink
from .history import HistoryLimits, read_commit, validate_identity, write_tree
from .index import Index, IndexEntry
from .merge import MergeConflict, MergeLimits, _merge_entries, _Overlay
from .names import validate_refname
from .object_store import MissingObject, ObjectLimitExceeded
from .objects import Commit, Header, ObjectId, ObjectType, RawObject, Tree
from .pack_writer import PackWriteLimits, reachable_objects
from .refs import DirectRef, RefConflict, SymbolicRef
from .revisions import check_history_profile
from .working_tree import portable_path


class RebaseRefused(GitdxError):
    """A changed, incomplete or empty replay cannot be published."""


STATE_NAME="rebase-state"
MAX_STATE_BYTES=16*1024*1024


class RebaseRecoveryRequired(RebaseRefused):
    """Retained rebase evidence is invalid, interrupted or has changed inputs."""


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
        if self.max_state_bytes>MAX_STATE_BYTES:raise ValueError("rebase metadata exceeds its format limit")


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


@dataclass(frozen=True, slots=True)
class RebaseActionPlan:
    action: str
    token: str
    snapshot: str
    plan: RebasePlan
    completed: int


@dataclass(frozen=True, slots=True)
class RebaseResult:
    token: str
    state: str
    completed: int
    mapping: tuple[tuple[ObjectId, ObjectId], ...]
    target_ref: str
    target: ObjectId | None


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
    if config.bare or config.ref_storage!="files" or config.object_format!=repo.object_format:
        raise UnsupportedFormat("rebase storage configuration changed")
    if any(e.section=="merge" and e.subsection is not None for e in config.values.entries):
        raise UnsupportedFormat("custom merge drivers require a separate rebase profile")
    attributes=_metadata(repo,"info/attributes")
    if attributes and any(line.strip() and not line.lstrip().startswith(b"#") for line in attributes.splitlines()):
        raise UnsupportedFormat("local attribute overrides require a separate rebase profile")
    work=repo.work_tree.stat()
    record={"repository":[str(repo.git_dir),identity.st_dev,identity.st_ino],
            "worktree":[str(repo.work_tree),work.st_dev,work.st_ino],
            "head":source_ref,"source":expected_source.hex,
            "head_bytes":_digest(_metadata(repo,"HEAD",4096)),
            "source_bytes":_digest(_metadata(repo,source_ref,4096)),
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
    graph_limits=PackWriteLimits(max_objects=limits.max_objects,max_object_bytes=limits.merge.checkout.max_file_bytes,
                                max_bytes=limits.merge.checkout.max_bytes)
    for _,raw in reachable_objects(repo.objects,(expected_source,onto),limits=graph_limits):budget.add(len(raw.data))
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
    normalized=tuple(RebaseResolution(oid,tuple(IndexEntry(e.path,e.oid,e.mode) for e in choices[oid].entries))
                     for oid in commits if oid in choices)
    return RebasePlan(str(repo.git_dir),source_ref,expected_source,upstream,onto,target_ref,commits,
        committers,author_policy,empty_policy,limits,inputs,tuple(steps),normalized,objects)


def plan_rebase(repo, upstream, onto, **options):
    """Preview a new branch and its full clean mapping without writing anything.

    A conflict exposes its native stages and leaves later targets pending until
    the caller supplies explicit object/index choices. HEAD and the working
    index are never used as the resolution workspace.
    """
    _profile(repo)
    pending=repo.git_dir/"rebase-state";check_path(repo.git_dir,pending)
    if pending.exists():raise RebaseRefused("finish or abort the active rebase first")
    if "published" in options:raise TypeError("published targets belong to recovery only")
    return _plan(repo,upstream,onto,**options)


def require_no_rebase(root):
    """Ordinary writers cannot invalidate an active rebase's reviewed inputs."""
    path=root/STATE_NAME;check_path(root,path)
    if path.exists():raise UnsupportedFormat("finish, abort or recover the active rebase before mutation")


def _execution_profile(repo):
    from .ref_transaction import require_no_ref_transaction
    require_no_ref_transaction(repo.git_dir)
    if repo.bare or repo.config.ref_storage!="files":
        raise UnsupportedFormat("rebase requires a non-bare single-worktree files-ref repository")
    for name in ("checkout-state","operation-state","merge-state","replay-state","MERGE_HEAD",
                 "CHERRY_PICK_HEAD","REVERT_HEAD","rebase-merge","rebase-apply","sequencer"):
        path=repo.git_dir/name;check_path(repo.git_dir,path)
        if path.exists():raise RebaseRecoveryRequired("a foreign repository operation blocks rebase")


def _request(plan):
    # Bound large byte vectors before duplicating them as hexadecimal JSON.
    # The final encoder separately checks the complete structural overhead.
    size=sum(2*len(value) for value in plan.committers)
    size+=len(plan.commits)*plan.expected_source.format.hex_size
    for resolution in plan.resolutions:
        size+=resolution.source.format.hex_size
        for entry in resolution.entries:
            size+=2*len(entry.path)+entry.oid.format.hex_size
            if size>plan.limits.max_state_bytes:raise ObjectLimitExceeded("rebase request metadata limit exceeded")
    if size>plan.limits.max_state_bytes:raise ObjectLimitExceeded("rebase request metadata limit exceeded")
    return {"source_ref":plan.source_ref,"expected_source":plan.expected_source.hex,
            "upstream":plan.upstream.hex,"onto":plan.onto.hex,"target_ref":plan.target_ref,
            "commits":[oid.hex for oid in plan.commits],"committers":[v.hex() for v in plan.committers],
            "author_policy":plan.author_policy,"empty_policy":plan.empty_policy,"limits":asdict(plan.limits),
            "resolutions":[[r.source.hex,[[e.path.hex(),e.oid.hex,e.mode] for e in r.entries]] for r in plan.resolutions]}


def _unhex(value):
    if not isinstance(value,str):raise ValueError("expected canonical hex bytes")
    data=bytes.fromhex(value)
    if data.hex()!=value:raise ValueError("noncanonical hex bytes")
    return data


def _options(repo, request):
    if not isinstance(request,dict) or set(request)!={"source_ref","expected_source","upstream","onto",
            "target_ref","commits","committers","author_policy","empty_policy","limits","resolutions"}:
        raise ValueError("invalid rebase request fields")
    limits=request["limits"]
    if not isinstance(limits,dict) or set(limits)!={"merge","max_commits","max_objects","max_state_bytes"}:
        raise ValueError("invalid rebase limit fields")
    merge=limits["merge"]
    if not isinstance(merge,dict) or set(merge)!={"checkout","max_text_lines","max_text_work"}:
        raise ValueError("invalid merge limit fields")
    checkout=merge["checkout"]
    if not isinstance(checkout,dict) or set(checkout)!=set(CheckoutLimits.__slots__):
        raise ValueError("invalid checkout limit fields")
    selected=RebaseLimits(**dict(limits,merge=MergeLimits(**dict(merge,checkout=CheckoutLimits(**checkout)))))
    for name in ("commits","committers","resolutions"):
        if not isinstance(request[name],list) or len(request[name])>selected.max_commits:
            raise ValueError("invalid rebase sequence")
    oid=lambda value:ObjectId(value,repo.object_format)
    resolutions=[]
    for record in request["resolutions"]:
        if not isinstance(record,list) or len(record)!=2 or not isinstance(record[1],list) or len(record[1])>selected.merge.checkout.max_paths:
            raise ValueError("invalid resolution record")
        entries=[]
        for entry in record[1]:
            if not isinstance(entry,list) or len(entry)!=3:raise ValueError("invalid resolution entry")
            entries.append(IndexEntry(_unhex(entry[0]),oid(entry[1]),entry[2]))
        resolutions.append(RebaseResolution(oid(record[0]),tuple(entries)))
    return dict(source_ref=request["source_ref"],expected_source=oid(request["expected_source"]),
        upstream=oid(request["upstream"]),onto=oid(request["onto"]),target_ref=request["target_ref"],
        commits=tuple(map(oid,request["commits"])),committers=tuple(map(_unhex,request["committers"])),
        author_policy=request["author_policy"],empty_policy=request["empty_policy"],limits=selected,
        resolutions=tuple(resolutions))


def _encode(state):
    data=_canonical(dict(state,checksum=_digest(_canonical(state))))
    if len(data)>state["request"]["limits"]["max_state_bytes"]:
        raise ObjectLimitExceeded("rebase durable metadata limit exceeded")
    return data


def _preflight(state, plan):
    # Reserve the complete checkpoint before installing any new objects; an
    # interrupted step must never make its next durable mapping too large.
    complete=[[oid.hex,"0"*plan.expected_source.format.hex_size] for oid in plan.commits]
    _encode(dict(state,phase="publishing",completed=complete))


def _save(repo, state):
    replace_file(repo.git_dir,repo.git_dir/STATE_NAME,_encode(state))


def _state(repo, plan):
    info=repo.git_dir.stat()
    return {"version":1,"token":uuid.uuid4().hex,"repository":[info.st_dev,info.st_ino],
            "git_dir":str(repo.git_dir),"format":repo.object_format.value,"phase":"active",
            "inputs":plan.inputs,"request":_request(plan),"completed":[]}


def _verify_completed(repo, plan, count):
    expected={raw.oid(repo.object_format):raw for raw in plan.objects}
    budget=_Budget(plan.limits.merge.checkout)
    for step in plan.steps[:count]:
        if step.target is None:raise ValueError("checkpoint includes an incomplete step")
        if repo.objects.read(step.target)!=expected[step.target]:raise InvalidObject("completed rebase commit bytes differ")
        for oid,_ in _tree(repo,step.target,plan.limits.merge.checkout,budget).values():
            raw=repo.objects.read(oid);budget.add(len(raw.data))
            if raw.kind is not ObjectType.BLOB:raise InvalidObject("completed rebase tree leaf is not a blob")


def _load(repo):
    _execution_profile(repo)
    def unique(pairs):
        value={}
        for key,item in pairs:
            if key in value:raise ValueError("duplicate rebase state field")
            value[key]=item
        return value
    try:
        raw=read_file(repo.git_dir,repo.git_dir/STATE_NAME,MAX_STATE_BYTES)
        state=json.loads(raw,object_pairs_hook=unique)
        if not isinstance(state,dict) or set(state)!={"version","token","repository","git_dir","format",
                                                    "phase","inputs","request","completed","checksum"}:
            raise ValueError("invalid rebase state fields")
        checksum=state.pop("checksum")
        if not isinstance(checksum,str) or _digest(_canonical(state))!=checksum:raise ValueError("rebase checksum mismatch")
        info=repo.git_dir.stat()
        if (type(state["version"]) is not int or state["version"]!=1 or state["repository"]!=[info.st_dev,info.st_ino]
                or state["git_dir"]!=str(repo.git_dir) or state["format"]!=repo.object_format.value):
            raise ValueError("rebase state belongs to different storage or format")
        if not isinstance(state["token"],str) or not re.fullmatch("[0-9a-f]{32}",state["token"]):raise ValueError("invalid rebase token")
        if state["phase"] not in ("active","publishing","committed"):raise ValueError("invalid rebase phase")
        options=_options(repo,state["request"])
        if len(raw)>options["limits"].max_state_bytes:raise ValueError("oversized rebase state")
        target=repo.refs.read(options["target_ref"])
        published=target.oid if isinstance(target,DirectRef) and state["phase"]!="active" else None
        plan=_plan(repo,**options,published=published)
        if (plan.inputs!=state["inputs"] or _request(plan)!=state["request"]
                or published is not None and published!=plan.target):
            raise ValueError("rebase inputs, decisions or published target changed")
        completed=state["completed"]
        if (not isinstance(completed,list) or len(completed)>len(plan.commits)
                or completed!=[[a.hex,b.hex if b else None] for a,b in plan.mapping[:len(completed)]]
                or any(pair[1] is None for pair in completed)):
            raise ValueError("invalid rebase checkpoint mapping")
        if state["phase"]!="active" and (len(completed)!=len(plan.commits) or plan.target is None):
            raise ValueError("publication requires a complete rebase")
        if state["phase"]=="committed" and published!=plan.target:raise ValueError("committed branch is missing")
        if published is not None and _metadata(repo,options["target_ref"],4096)!=published.hex.encode()+b"\n":
            raise ValueError("published branch bytes changed")
        _verify_completed(repo,plan,len(completed))
        return state,plan,_digest(raw)
    except (OSError,ValueError,TypeError,KeyError,RecursionError,GitdxError) as error:
        raise RebaseRecoveryRequired("rebase state is invalid or its inputs changed; preserve it for inspection") from error


@contextmanager
def _locks(repo, plan):
    refs=repo.refs
    with refs._lock(repo.git_dir/STATE_NAME),refs._lock(repo.git_dir/"HEAD"),refs._lock(repo.git_dir/"index"):
        with refs._mutation_locks(plan.target_ref),refs._lock(refs._path(plan.source_ref)):
            _execution_profile(repo)
            yield


def _materialize(repo, plan, step):
    """Install only this step's generated tree closure, then its commit.

    A crash before the checkpoint may leave valid unreachable objects. Matching
    existing bytes are verified and never rewritten on restart.
    """
    generated={raw.oid(repo.object_format):raw for raw in plan.objects}
    pending=[step.tree];seen=set();needed=[]
    while pending:
        oid=pending.pop()
        if oid in seen:continue
        seen.add(oid)
        if len(seen)>plan.limits.max_objects:raise ObjectLimitExceeded("rebase step object limit exceeded")
        raw=generated.get(oid)
        if raw is None:raw=repo.objects.read(oid)
        if raw.kind is ObjectType.TREE:
            pending.extend(e.oid for e in Tree.from_bytes(raw.data,repo.object_format).entries)
        elif raw.kind is not ObjectType.BLOB:raise InvalidObject("rebase tree references a non-file object")
        if oid in generated:needed.append((oid,raw))
    needed.append((step.target,generated[step.target]))
    for oid,raw in needed:
        try:actual=repo.objects.read(oid)
        except MissingObject:actual=None
        if actual is None:
            if repo.objects.write(raw)!=oid:raise InvalidObject("rebase object publication changed its ID")
            actual=repo.objects.read(oid)
        if actual!=raw:raise InvalidObject("rebase object bytes differ from the reviewed plan")


def _result(state, plan, *, finished=False):
    count=len(state["completed"])
    status="committed" if finished else "ready" if count==len(plan.commits) else "conflicted" if plan.steps[count].conflicts else "pending"
    return RebaseResult(state["token"],status,count,tuple(plan.mapping[:count]),plan.target_ref,
                        plan.target if count==len(plan.commits) else None)


def _run(repo, state, plan):
    for step in plan.steps[len(state["completed"]):]:
        if step.target is None:break
        _materialize(repo,plan,step)
        state["completed"].append([step.source.hex,step.target.hex])
        _save(repo,state)
    if _inputs(repo,plan.source_ref,plan.expected_source,plan.target_ref,plan.limits)!=plan.inputs:
        raise RebaseRecoveryRequired("source checkout changed during rebase; preserve the checkpoint")
    return _result(state,plan)


def apply_rebase(repo, plan):
    if not isinstance(plan,RebasePlan):raise TypeError("review a RebasePlan")
    fresh=plan_rebase(repo,**_options(repo,_request(plan)))
    if fresh!=plan:raise RebaseRefused("rebase inputs changed; review a fresh plan")
    state=_state(repo,plan);_preflight(state,plan)
    with _locks(repo,plan):
        require_no_rebase(repo.git_dir)
        if plan_rebase(repo,**_options(repo,_request(plan)))!=plan:raise RebaseRefused("rebase inputs changed under its locks")
        _save(repo,state)
        return _run(repo,state,plan)


def plan_continue_rebase(repo, *, resolution=None):
    state,plan,snapshot=_load(repo)
    if state["phase"]!="active":raise RebaseRecoveryRequired("recover interrupted publication first")
    count=len(state["completed"])
    if count==len(plan.commits):raise RebaseRefused("review finish for the complete rebase")
    current=plan.steps[count]
    if current.conflicts:
        if not isinstance(resolution,RebaseResolution) or resolution.source!=current.source:
            raise RebaseRefused("select an explicit resolution for the current conflicted source")
        options=_options(repo,state["request"])
        options["resolutions"]=(*options["resolutions"],resolution)
        plan=_plan(repo,**options)
    elif resolution is not None:raise RebaseRefused("the next step has no conflict to resolve")
    return RebaseActionPlan("continue",state["token"],snapshot,plan,count)


def _review(repo, selected, action):
    if not isinstance(selected,RebaseActionPlan) or selected.action!=action:raise TypeError("review the selected rebase action")
    state,plan,snapshot=_load(repo)
    if state["phase"]!="active":raise RebaseRecoveryRequired("recover interrupted publication first")
    if (state["token"],snapshot,len(state["completed"]))!=(selected.token,selected.snapshot,selected.completed):
        raise RebaseRefused("rebase state changed after action planning")
    if action=="continue":
        previous=plan.resolutions;next_choices=selected.plan.resolutions
        added=tuple(r for r in next_choices if r not in previous)
        if tuple(r for r in next_choices if r in previous)!=previous or len(added)>1:
            raise RebaseRefused("completed resolution decisions cannot change")
        fresh=plan_continue_rebase(repo,resolution=added[0] if added else None)
        if fresh!=selected:raise RebaseRefused("rebase continuation differs from its reviewed plan")
        plan=selected.plan
    elif plan!=selected.plan:raise RebaseRefused("rebase action inputs changed")
    return state,plan


def continue_rebase(repo, selected):
    if not isinstance(selected,RebaseActionPlan):raise TypeError("review a continuation plan")
    with _locks(repo,selected.plan):
        state,plan=_review(repo,selected,"continue")
        state["request"]=_request(plan);_preflight(state,plan)
        _save(repo,state)  # Persist explicit resolution before advancing.
        return _run(repo,state,plan)


def plan_finish_rebase(repo):
    state,plan,snapshot=_load(repo)
    if state["phase"]!="active":raise RebaseRecoveryRequired("recover interrupted publication first")
    if len(state["completed"])!=len(plan.commits) or plan.target is None:
        raise RebaseRefused("complete and resolve every step before publication")
    return RebaseActionPlan("finish",state["token"],snapshot,plan,len(state["completed"]))


def _verify_graph(repo, plan):
    checkout=plan.limits.merge.checkout
    limits=PackWriteLimits(max_objects=plan.limits.max_objects,max_object_bytes=checkout.max_file_bytes,max_bytes=checkout.max_bytes)
    for _ in reachable_objects(repo.objects,(plan.target,),limits=limits):pass


def _retire(repo, expected):
    if _digest(read_file(repo.git_dir,repo.git_dir/STATE_NAME,MAX_STATE_BYTES))!=expected:
        raise RebaseRecoveryRequired("rebase state changed before cleanup")
    storage_unlink(repo.git_dir/STATE_NAME)


def finish_rebase(repo, selected):
    if not isinstance(selected,RebaseActionPlan):raise TypeError("review a finish plan")
    with _locks(repo,selected.plan):
        state,plan=_review(repo,selected,"finish")
        if selected.completed!=len(plan.commits) or plan.target is None:raise RebaseRefused("rebase is incomplete")
        _verify_graph(repo,plan)
        state["phase"]="publishing";_save(repo,state)
        replace_file(repo.git_dir,repo.refs._path(plan.target_ref),plan.target.hex.encode()+b"\n")
        if _inputs(repo,plan.source_ref,plan.expected_source,plan.target_ref,plan.limits,published=plan.target)!=plan.inputs:
            raise RebaseRecoveryRequired("rebase inputs changed during final publication")
        state["phase"]="committed";_save(repo,state)
        _retire(repo,_digest(_encode(state)))
        return _result(state,plan,finished=True)


def plan_abort_rebase(repo):
    state,plan,snapshot=_load(repo)
    if state["phase"]!="active":raise RebaseRecoveryRequired("recover interrupted publication before abort")
    return RebaseActionPlan("abort",state["token"],snapshot,plan,len(state["completed"]))


def abort_rebase(repo, selected):
    if not isinstance(selected,RebaseActionPlan):raise TypeError("review an abort plan")
    with _locks(repo,selected.plan):
        state,plan=_review(repo,selected,"abort")
        _retire(repo,selected.snapshot)
        result=_result(state,plan)
        return replace(result,state="aborted")


def recover_rebase(repo):
    """Verify active progress; roll back prepared or finish committed publication."""
    state,plan,snapshot=_load(repo)
    with _locks(repo,plan):
        current,fresh,token=_load(repo)
        if token!=snapshot or current!=state or fresh!=plan:raise RebaseRecoveryRequired("rebase changed before recovery acquired locks")
        if state["phase"]=="active":return _result(state,plan)
        _verify_graph(repo,plan)
        if state["phase"]=="committed":
            _retire(repo,snapshot)
            return _result(state,plan,finished=True)
        # Only our exact newly created loose branch may be rolled back. A
        # changed ref, packed snapshot, source or worktree was refused by load.
        value=repo.refs.read(plan.target_ref)
        if value is not None:
            if value!=DirectRef(plan.target):raise RebaseRecoveryRequired("unknown final branch blocks recovery")
            storage_unlink(repo.refs._path(plan.target_ref))
        state["phase"]="active";_save(repo,state)
        return _result(state,plan)
