"""Verified, resumable cross-format migration from a caller-selected bare backup."""

from dataclasses import asdict, dataclass
from hashlib import sha256
from itertools import islice
from pathlib import Path
import json

from .errors import InvalidObject, UnsupportedFormat
from .filesystem import check_path, read_file, replace_file, storage_exists
from .maintenance import _encoded, verify_backup
from .names import validate_branch, validate_refname
from .object_store import ObjectLimitExceeded
from .objects import ObjectFormat, ObjectId, ObjectType
from .pack_writer import PackWriteLimits
from .ref_transaction import (MAX_REFS, STATE_NAME as REF_STATE, RefChange,
                              _load as _load_ref_transaction)
from .refs import DirectRef, RefConflict, SymbolicRef
from .repository import Repository
from .translation import GraphTranslator, _translated_raw, _translation_graph


_STATE = 'migration.json'
_STATE_LIMIT = 1024 * 1024
_BATCH_SIZE = 32


@dataclass(frozen=True, slots=True)
class MigrationPlan:
    snapshot: Path
    destination: Path
    snapshot_receipt: str
    source_format: ObjectFormat
    target_format: ObjectFormat
    refs: tuple[tuple[str, ObjectId], ...]
    default_branch: str
    limits: PackWriteLimits


@dataclass(frozen=True, slots=True)
class MigrationResult:
    destination: Path
    source_format: ObjectFormat
    target_format: ObjectFormat
    refs: tuple[tuple[str, ObjectId, ObjectId], ...]


def _paths(snapshot, destination):
    source, target = Path(snapshot).absolute(), Path(destination).absolute()
    for path in (source, target):
        check_path(path, path)
    source, target = source.resolve(), target.resolve()
    if source == target or source in target.parents or target in source.parents:
        raise ValueError('migration requires separate, non-nested storage')
    return source, target


def _receipt(snapshot):
    return sha256(read_file(snapshot, snapshot / 'backup.json', 16 * 1024 * 1024)).hexdigest()


def _selection(refs, source_format, default_branch):
    validate_branch(default_branch)
    if not 0 < len(refs) <= MAX_REFS:
        raise ObjectLimitExceeded('migration ref count exceeds the supported range')
    names = set()
    for name, oid in refs:
        validate_refname(name)
        if len(name) > 1024 or not name.startswith(('refs/heads/', 'refs/tags/')):
            raise ValueError('migration requires portable branch or tag refs')
        if not isinstance(oid, ObjectId) or oid.format != source_format or not any(oid.bytes):
            raise InvalidObject('migration ref requires a full source-format object ID')
        folded = name.casefold()
        if any(folded == existing or folded.startswith(existing + '/') or existing.startswith(folded + '/')
               for existing in names):
            raise RefConflict('migration refs conflict in the destination namespace')
        names.add(folded)
    if 'refs/heads/' + default_branch not in dict(refs):
        raise ValueError('the migration default branch must be selected')
    return tuple(sorted(refs))


def _source(plan, check):
    if _paths(plan.snapshot, plan.destination) != (plan.snapshot, plan.destination):
        raise ValueError('migration paths differ from the reviewed plan')
    if not isinstance(plan.limits, PackWriteLimits) or not isinstance(plan.target_format, ObjectFormat):
        raise TypeError('migration requires explicit format and pack limits')
    if _selection(plan.refs, plan.source_format, plan.default_branch) != plan.refs:
        raise ValueError('migration refs differ from the reviewed order')
    source = verify_backup(plan.snapshot, limits=plan.limits, check=check)
    if _receipt(plan.snapshot) != plan.snapshot_receipt or source.object_format != plan.source_format:
        raise RefConflict('migration backup differs from the reviewed receipt')
    if source.object_format == plan.target_format:
        raise ValueError('migration requires different object formats')
    for name, oid in plan.refs:
        check()
        if source.refs.read(name) != DirectRef(oid):
            raise RefConflict('migration backup refs differ from the reviewed values')
        if name.startswith('refs/heads/') and source.objects.read(oid).kind is not ObjectType.COMMIT:
            raise InvalidObject('migration branch must point to a commit')
    return source, _translation_graph(source, (oid for _, oid in plan.refs), plan.limits, check)


def plan_migration(snapshot, destination, *, object_format, refs, default_branch, limits=None, check=None):
    """Review exact branches/tags from a verified DX-27 backup, without writes."""
    snapshot, destination = _paths(snapshot, destination)
    source = Repository.open(snapshot)
    selected = _selection(tuple(islice(refs.items(), MAX_REFS + 1)), source.object_format, default_branch)
    plan = MigrationPlan(snapshot, destination, _receipt(snapshot), source.object_format,
                         ObjectFormat(object_format), selected, default_branch,
                         PackWriteLimits() if limits is None else limits)
    _source(plan, check or (lambda: None))
    return plan


def _record(plan, target):
    info = target.git_dir.stat()
    return {
        'version': 1, 'destination': str(plan.destination), 'identity': [info.st_dev, info.st_ino],
        'backup_receipt': plan.snapshot_receipt, 'source_format': plan.source_format.value,
        'target_format': plan.target_format.value, 'default_branch': plan.default_branch,
        'refs': [[name, oid.hex] for name, oid in plan.refs], 'limits': asdict(plan.limits),
    }


def _save(plan, target, phase, completed):
    state = {'plan': _record(plan, target), 'phase': phase, 'completed': [oid.hex for oid in completed]}
    encoded = _encoded(state)
    if len(encoded) > _STATE_LIMIT:
        raise ObjectLimitExceeded('migration state exceeds its metadata limit')
    replace_file(target.git_dir, target.git_dir / _STATE, encoded)


def _load(plan, target):
    raw = read_file(target.git_dir, target.git_dir / _STATE, _STATE_LIMIT)
    try:
        envelope = json.loads(raw)
        state = envelope['state']
        phase, entries = state['phase'], state['completed']
        completed = tuple(ObjectId(value, plan.target_format) for value in entries)
        if (set(state) != {'plan', 'phase', 'completed'} or _encoded(state) != raw or
                _encoded(state['plan']) != _encoded(_record(plan, target)) or not isinstance(entries, list) or
                len(completed) > len(plan.refs) or any(not any(oid.bytes) for oid in completed) or
                phase not in ('translating', 'publishing', 'complete') or
                (len(completed) < len(plan.refs) and (phase != 'translating' or len(completed) % _BATCH_SIZE))):
            raise ValueError('invalid checkpoint')
    except (ValueError, TypeError, KeyError, InvalidObject, RecursionError) as error:
        raise InvalidObject('migration checkpoint is invalid or belongs to another plan') from error
    return phase, completed


def _verify_target(plan, target, graph, completed, check):
    roots, objects, parsed, order = graph
    mapped = {}
    total = 0
    for oid in order:
        check()
        raw = _translated_raw(parsed[oid], objects[oid], plan.source_format, plan.target_format, mapped)
        total += len(raw.data)
        if len(raw.data) > plan.limits.max_object_bytes or total > plan.limits.max_bytes:
            raise ObjectLimitExceeded('migration destination exceeds the reviewed byte limit')
        expected = raw.oid(plan.target_format)
        if target.objects.read(expected) != raw:
            raise InvalidObject('migration destination object differs from the verified translation')
        mapped[oid] = expected
    if tuple(mapped[oid] for oid in roots) != completed:
        raise InvalidObject('migration checkpoint roots differ from the verified translation')
    return tuple((name, source_oid, target_oid) for (name, source_oid), target_oid in zip(plan.refs, completed))


def _destination(plan):
    target = Repository.open(plan.destination)
    if (target.git_dir != plan.destination or not target.bare or target.object_format != plan.target_format or
            target.config.ref_storage != 'files'):
        raise UnsupportedFormat('migration requires the reviewed bare files-ref destination')
    if target.refs.read('HEAD') != SymbolicRef('refs/heads/' + plan.default_branch):
        raise RefConflict('migration destination HEAD changed')
    return target


def _expected_refs(mappings):
    return tuple((name, DirectRef(new)) for name, _, new in mappings)


def _result(plan, target, mappings, check):
    if (target.refs.snapshot(check=check) != _expected_refs(mappings) or
            target.refs.read('HEAD') != SymbolicRef('refs/heads/' + plan.default_branch)):
        raise RefConflict('migration destination refs differ from the verified plan')
    return MigrationResult(plan.destination, plan.source_format, plan.target_format, mappings)


def apply_migration(plan, *, check=None):
    """Create or resume a migration in a private, owner-controlled destination."""
    check = check or (lambda: None)
    source, graph = _source(plan, check)
    if not storage_exists(plan.destination):
        check()
        plan.destination.mkdir()  # Reserve the exact fresh path exclusively.
        target = Repository.init(plan.destination, bare=True, object_format=plan.target_format,
                                 initial_branch=plan.default_branch)
        _save(plan, target, 'translating', ())
    target = _destination(plan)
    _load(plan, target)  # Refuse an existing foreign destination before taking a lock.
    with target.refs._lock(target.git_dir / 'migration'):
        phase, completed = _load(plan, target)
        ref_state = target.git_dir / REF_STATE
        if phase == 'translating':
            if storage_exists(ref_state):
                raise RefConflict('unexpected ref transaction in a translating destination')
            translator = GraphTranslator(source, target, limits=plan.limits)
            roots = graph[0]
            for offset in range(len(completed), len(roots), _BATCH_SIZE):
                result = translator.translate(roots[offset:offset + _BATCH_SIZE], check=check)
                completed += result.roots
                _save(plan, target, 'translating', completed)
        mappings = _verify_target(plan, target, graph, completed, check)
        if phase == 'complete':
            if storage_exists(ref_state):
                raise RefConflict('unexpected ref transaction in a completed destination')
            return _result(plan, target, mappings, check)
        if _receipt(plan.snapshot) != plan.snapshot_receipt:
            raise RefConflict('migration backup changed before publication')
        changes = tuple(RefChange(name, new=new, expected=None) for name, _, new in mappings)
        _save(plan, target, 'publishing', completed)
        if storage_exists(ref_state):
            _, pending, _ = _load_ref_transaction(target.refs)
            if pending != changes:
                raise RefConflict('pending ref transaction belongs to a different operation')
            target.refs.recover_transaction(check=check)
        current = target.refs.snapshot(check=check)
        if not current:
            target.refs.transaction(changes, check=check)
        elif current != _expected_refs(mappings):
            raise RefConflict('existing destination refs differ from the verified plan')
        result = _result(plan, target, mappings, check)
        _save(plan, target, 'complete', completed)
        return result


def verify_migration(plan, *, check=None):
    """Check the completion receipt, exact destination refs and translated graph."""
    check = check or (lambda: None)
    _, graph = _source(plan, check)
    target = _destination(plan)
    phase, completed = _load(plan, target)
    if phase != 'complete' or storage_exists(target.git_dir / REF_STATE):
        raise RefConflict('migration has unfinished publication')
    return _result(plan, target, _verify_target(plan, target, graph, completed, check), check)
