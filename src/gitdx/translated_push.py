"""Experimental create-only transfer from a DX-30 migration to a local peer."""

from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
from typing import ClassVar

from .errors import InvalidObject, UnsupportedFormat
from .filesystem import check_path, read_file, replace_file, storage_exists, storage_unlink
from .maintenance import _encoded
from .migration import MigrationPlan, verify_migration
from .names import validate_refname
from .object_store import ObjectLimitExceeded
from .objects import ObjectFormat, ObjectId
from .pack_writer import PackWriteLimits, reachable_objects, write_pack
from .push_protocol import PushCommand
from .receive import (ReceiveInterrupted, ReceiveLimits, ReceivePolicy, ReceiveRejected,
                      ReceiveState, receive, receive_profile)
from .ref_transaction import (STATE_NAME as REF_STATE, RefChange, RefTransactionInterrupted,
                              _load as _load_ref_transaction, require_no_ref_transaction)
from .refs import DirectRef, RefConflict
from .repository import Repository
from .transfers import TransferCancelled, TransferControl, TransferError, TransferTimeout


_PROFILE = 'gitdx-translated-push/1'
_RECEIPTS = 'translated-push'
_RECEIPT_LIMIT = 16 * 1024


class TranslatedPushRejected(TransferError):
    """The peer refused the pack or ref and discarded the pending mapping."""


class TranslatedPushUncertain(TransferError):
    """Completion is unconfirmed; retry the exact reviewed transfer plan."""


@dataclass(frozen=True, slots=True)
class TranslatedPeerOffer:
    profile: str
    path: Path
    identity: tuple[int, int]
    source_format: ObjectFormat
    target_format: ObjectFormat


@dataclass(frozen=True, slots=True)
class TranslatedRefMapping:
    ref: str
    original: ObjectId
    translated: ObjectId
    backup_receipt: str
    graph_sha256: str


@dataclass(frozen=True, slots=True)
class TranslatedPushPlan:
    migration: MigrationPlan
    peer: TranslatedPeerOffer
    mapping: TranslatedRefMapping


@dataclass(frozen=True, slots=True)
class LocalTranslatedPeer:
    """Explicit opt-in for one original object format at a trusted local peer."""

    path: Path
    source_format: ObjectFormat
    profile: ClassVar[str] = _PROFILE

    def __post_init__(self):
        path = Path(self.path).absolute()
        check_path(path, path)
        object.__setattr__(self, 'path', path.resolve())
        object.__setattr__(self, 'source_format', ObjectFormat(self.source_format))

    def _open(self, control):
        repo = Repository.open(self.path)
        if repo.git_dir != self.path or not repo.bare or repo.config.ref_storage != 'files':
            raise UnsupportedFormat('translated push selects a bare files-ref peer')
        if repo.object_format == self.source_format:
            raise UnsupportedFormat('translated push requires different original and peer formats')
        receive_profile(repo, control)
        return repo, TranslatedPeerOffer(self.profile, self.path, repo.storage_identity,
                                         self.source_format, repo.object_format)

    def _deliver(self, plan, pack, limits, control):
        repo, offer = self._open(control)
        if offer != plan.peer:
            raise RefConflict('translated push peer capability changed before delivery')
        with repo.refs._lock(repo.git_dir / _RECEIPTS):
            return _accept(repo, plan, pack, limits, control)


def _limits(limits):
    if limits is None:
        return ReceiveLimits()
    if not isinstance(limits, ReceiveLimits):
        raise TypeError('translated push requires ReceiveLimits')
    return limits


def _peer(peer, control):
    if not isinstance(peer, LocalTranslatedPeer):
        raise UnsupportedFormat('translated push requires an explicitly opted-in Gitdx peer')
    repo, offer = peer._open(control)
    if offer.profile != _PROFILE:
        raise UnsupportedFormat('translated push peer capability is unsupported')
    return repo, offer


def _hash_object(digest, oid, raw):
    digest.update(oid.bytes)
    digest.update(f'{raw.kind.value} {len(raw.data)}\0'.encode('ascii'))
    digest.update(raw.data)


def _fingerprint(repo, oid, limits, check):
    digest = sha256()
    for object_id, raw in reachable_objects(repo.objects, (oid,), limits=limits.graph, check=check):
        check()
        _hash_object(digest, object_id, raw)
    return digest.hexdigest()


def _source_mapping(migration, offer, ref, limits, check):
    if not isinstance(migration, MigrationPlan):
        raise TypeError('translated push requires a reviewed DX-30 migration')
    if (offer.source_format, offer.target_format) != (migration.source_format, migration.target_format):
        raise UnsupportedFormat('peer does not accept this translation direction')
    for source in (migration.snapshot, migration.destination):
        if source == offer.path or source in offer.path.parents or offer.path in source.parents:
            raise UnsupportedFormat('translated push requires separate, non-nested peer storage')
    validate_refname(ref)
    if len(ref) > 1024 or not ref.startswith(('refs/heads/', 'refs/tags/')):
        raise UnsupportedFormat('translated push selects one portable branch or tag')
    verified = verify_migration(migration, check=check)
    mappings = {name: (old, new) for name, old, new in verified.refs}
    if ref not in mappings:
        raise RefConflict('selected ref is outside the verified migration')
    old, new = mappings[ref]
    source = Repository.open(verified.destination)
    digest = _fingerprint(source, new, limits, check)
    return source, TranslatedRefMapping(ref, old, new, migration.snapshot_receipt, digest)


def plan_translated_push(migration, peer, *, ref, limits=None, cancel=None):
    """Review a single ref, its verified translation and the selected peer offer."""
    limits = _limits(limits)
    control = TransferControl(limits.transfer, cancel)
    _, offer = _peer(peer, control)
    _, mapping = _source_mapping(migration, offer, ref, limits, control.check)
    return TranslatedPushPlan(migration, offer, mapping)


def _receipt_path(repo, mapping):
    key = sha256(mapping.ref.casefold().encode('ascii')).hexdigest()
    path = repo.git_dir / _RECEIPTS / (key + '.json')
    check_path(repo.git_dir, path)
    return path


def _record(plan, phase):
    offer, mapping = plan.peer, plan.mapping
    return {'profile': offer.profile, 'phase': phase, 'peer': str(offer.path),
            'identity': list(offer.identity), 'source_format': offer.source_format.value,
            'target_format': offer.target_format.value, 'ref': mapping.ref,
            'original': mapping.original.hex, 'translated': mapping.translated.hex,
            'backup_receipt': mapping.backup_receipt, 'graph_sha256': mapping.graph_sha256}


def _receipt_state(repo, path, plan):
    try:
        raw = read_file(repo.git_dir, path, _RECEIPT_LIMIT)
    except FileNotFoundError:
        return None
    try:
        state = json.loads(raw)['state']
        phase = state['phase']
        if phase not in ('pending', 'publishing', 'complete') or raw != _encoded(_record(plan, phase)):
            raise ValueError('receipt differs from reviewed plan')
    except (ValueError, TypeError, KeyError, RecursionError) as error:
        raise InvalidObject('translated push receipt is corrupt or belongs to another plan') from error
    return phase


def _save(repo, path, plan, phase):
    raw = _encoded(_record(plan, phase))
    if len(raw) > _RECEIPT_LIMIT:
        raise ObjectLimitExceeded('translated push receipt exceeds its byte limit')
    replace_file(repo.git_dir, path, raw)


def _verify_mapping(repo, mapping, limits, check):
    if repo.refs.read(mapping.ref) != DirectRef(mapping.translated):
        raise RefConflict('peer ref differs from the reviewed translated tip')
    if _fingerprint(repo, mapping.translated, limits, check) != mapping.graph_sha256:
        raise InvalidObject('peer graph differs from the reviewed translation')
    if repo.refs.read(mapping.ref) != DirectRef(mapping.translated):
        raise RefConflict('peer ref changed during translated push verification')
    return mapping


def _receive_pack(repo, path, plan, pack, limits, control):
    mapping = plan.mapping
    digest = sha256()

    def object_check(oid, raw):
        _hash_object(digest, oid, raw)
        return True

    def ref_check(_view, _command):
        return None if digest.hexdigest() == mapping.graph_sha256 else b'translated closure differs from the offer'

    @contextmanager
    def publication_guard(_view, _commands):
        _save(repo, path, plan, 'publishing')
        yield

    command = PushCommand(mapping.ref.encode('ascii'), None, mapping.translated)
    policy = ReceivePolicy(object_check=object_check, ref_check=ref_check, publication_guard=publication_guard)
    try:
        result = receive(repo, (command,), pack, policy=policy, limits=limits,
                         coordinated=True, _control=control)
    except ReceiveRejected as error:
        storage_unlink(path)
        raise TranslatedPushRejected('peer refused the translated pack') from error
    if not result.complete:
        if result.outcomes[0].state is ReceiveState.REJECTED:
            storage_unlink(path)
            raise TranslatedPushRejected('peer refused the translated ref')
        raise TranslatedPushUncertain('peer did not confirm the translated ref')


def _accept(repo, plan, pack, limits, control):
    control.check()
    if not isinstance(pack, bytes) or not pack or len(pack) > limits.transfer.max_wire_bytes:
        raise TranslatedPushRejected('translated push pack is missing or exceeds the wire limit')
    mapping = plan.mapping
    path = _receipt_path(repo, mapping)
    phase = _receipt_state(repo, path, plan)
    if phase == 'complete':
        require_no_ref_transaction(repo.git_dir)
        return _verify_mapping(repo, mapping, limits, control.check)
    if phase is None:
        require_no_ref_transaction(repo.git_dir)
        if repo.refs.read(mapping.ref) is not None:
            raise RefConflict('translated push requires an absent ref or a matching receipt')
        path.parent.mkdir(exist_ok=True)
        _save(repo, path, plan, 'pending')
    elif storage_exists(repo.git_dir / REF_STATE):
        _, changes, _ = _load_ref_transaction(repo.refs)
        if phase != 'publishing' or changes != (RefChange(mapping.ref, new=mapping.translated, expected=None),):
            raise RefConflict('pending ref journal belongs to a different operation')
        repo.refs.recover_transaction(check=control.check)
    current = repo.refs.read(mapping.ref)
    if current is None:
        _receive_pack(repo, path, plan, pack, limits, control)
    elif phase != 'publishing' or current != DirectRef(mapping.translated):
        raise RefConflict('peer ref changed during translated push recovery')
    result = _verify_mapping(repo, mapping, limits, control.check)
    _save(repo, path, plan, 'complete')
    return result


def push_translated(plan, peer, *, limits=None, cancel=None):
    """Deliver or resume the exact reviewed translated ref at the selected peer."""
    limits = _limits(limits)
    control = TransferControl(limits.transfer, cancel)
    _, offer = _peer(peer, control)
    if offer != plan.peer:
        raise RefConflict('translated push peer differs from the reviewed offer')
    source, mapping = _source_mapping(plan.migration, offer, plan.mapping.ref, limits, control.check)
    if mapping != plan.mapping:
        raise RefConflict('translation differs from the reviewed mapping')
    pack_limits, graph = limits.transfer.pack, limits.graph
    budget = PackWriteLimits(max_objects=min(pack_limits.max_objects, graph.max_objects), max_edges=graph.max_edges,
                             max_object_bytes=min(pack_limits.max_object_bytes, graph.max_object_bytes),
                             max_bytes=min(pack_limits.max_delta_bytes, graph.max_bytes),
                             max_pack_bytes=min(pack_limits.max_pack_bytes, graph.max_pack_bytes,
                                                limits.transfer.max_wire_bytes),
                             max_index_bytes=min(pack_limits.max_index_bytes, graph.max_index_bytes))
    pack = write_pack(source.objects, (mapping.translated,), limits=budget, check=control.check).pack
    control.check()
    try:
        result = peer._deliver(plan, pack, limits, control)
    except (OSError, ReceiveInterrupted, RefTransactionInterrupted, TransferCancelled, TransferTimeout) as error:
        raise TranslatedPushUncertain('translated push completion is unknown; retry the exact plan') from error
    if result != mapping:
        raise TranslatedPushUncertain('translated push acknowledgment differs from the reviewed mapping')
    return result


def verify_translated_push(plan, peer, *, limits=None, cancel=None):
    """Read the peer's completed mapping and verify its durable ref and graph."""
    limits = _limits(limits)
    control = TransferControl(limits.transfer, cancel)
    repo, offer = _peer(peer, control)
    if offer != plan.peer:
        raise RefConflict('translated push peer differs from the reviewed offer')
    path = _receipt_path(repo, plan.mapping)
    if _receipt_state(repo, path, plan) != 'complete':
        raise TranslatedPushUncertain('peer has no completed receipt for this translated push')
    require_no_ref_transaction(repo.git_dir)
    return _verify_mapping(repo, plan.mapping, limits, control.check)
