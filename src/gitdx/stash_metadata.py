"""Native stash reflog records and version-3 worktree journal rules."""

from dataclasses import dataclass, replace
import hashlib

from .checkout import CheckoutConflict, _Budget, _tree
from .errors import InvalidObject, UnsupportedFormat
from .filesystem import read_file
from .history import read_commit
from .object_store import ObjectLimitExceeded
from .objects import ObjectId, ObjectType
from .reflog import ReflogUpdate
from .refs import DirectRef
from .worktree_policy import validate_attributes


STASH_REF = 'refs/stash'
STASH_LOG = 'logs/refs/stash'
STASH_OPERATIONS = frozenset(('stash-capture', 'stash-apply', 'stash-drop'))
MAX_STASH_LOG = 512 * 1024


@dataclass(frozen=True, slots=True)
class StashLogRecord:
    old: ObjectId
    new: ObjectId
    update: ReflogUpdate

    def encode(self):
        return f'{self.old} {self.new} '.encode('ascii') + self.update.identity + b'\t' + self.update.message + b'\n'


def ref_bytes(oid):
    return oid.hex.encode('ascii') + b'\n' if oid is not None else None


def read_log(ref, log, object_format):
    if ref is None and log is None:
        return ()
    if ref is None or not log or not log.endswith(b'\n'):
        raise InvalidObject('stash ref and reflog must describe the same stack')
    if len(log) > MAX_STASH_LOG:
        raise ObjectLimitExceeded('stash reflog exceeds its byte limit')
    records = []
    for line in log[:-1].split(b'\n'):
        old, new, remainder = line.split(b' ', 2)
        identity, message = remainder.split(b'\t', 1)
        record = StashLogRecord(ObjectId(old.decode('ascii'), object_format),
                                ObjectId(new.decode('ascii'), object_format), ReflogUpdate(identity, message))
        if not any(record.new.bytes) or records and record.old != records[-1].new:
            raise InvalidObject('stash reflog does not form a continuous stack')
        records.append(record)
    if ref != ref_bytes(records[-1].new):
        raise InvalidObject('stash ref differs from its latest reflog entry')
    return tuple(records)


def read_stash_metadata(repo):
    for entry in repo.refs.packed().entries:
        name = entry.name.casefold()
        if name == STASH_REF or name.startswith(STASH_REF + '/'):
            raise UnsupportedFormat('stash requires a loose refs/stash without packed aliases')
    value = repo.refs.read(STASH_REF)
    if value is not None and not isinstance(value, DirectRef):
        raise UnsupportedFormat('stash requires a direct refs/stash')
    paths = (STASH_REF, STASH_LOG)
    data = []
    for name, limit in zip(paths, (128, MAX_STASH_LOG)):
        try:
            data.append(read_file(repo.git_dir, repo.git_dir / name, limit, limit_error=ObjectLimitExceeded))
        except FileNotFoundError:
            data.append(None)
    ref, log = data
    if ref != ref_bytes(value.oid if value is not None else None):
        raise CheckoutConflict('stash ref changed while reading its reflog')
    try:
        return ref, log, read_log(ref, log, repo.object_format)
    except (ValueError, UnicodeError) as error:
        raise InvalidObject('malformed native stash reflog') from error


def without_entry(records, position):
    offset = len(records) - 1 - position
    kept = list(records)
    removed = kept.pop(offset)
    if offset < len(kept):
        kept[offset] = replace(kept[offset], old=removed.old)
    return (ref_bytes(kept[-1].new), b''.join(record.encode() for record in kept)) if kept else (None, None)


def attributes_stamp(repo):
    try:
        data = read_file(repo.git_dir, repo.git_dir / 'info/attributes', 1024 * 1024)
    except FileNotFoundError:
        return None
    validate_attributes(data)
    return hashlib.sha256(data).hexdigest()


def stash_identity(repo):
    info = repo.git_dir.stat()
    return [str(repo.git_dir), info.st_dev, info.st_ino]


def stash_record(repo, operation, context, changes, new_oid, remove_index):
    if set(context) != {'repository', 'attributes', 'stash', 'position'}:
        raise ValueError('invalid stash journal context')
    identity = context['repository']
    if (not isinstance(identity, list) or len(identity) != 3 or
            any(type(value) is not int for value in identity[1:]) or identity != stash_identity(repo)):
        raise ValueError('stash journal belongs to different storage')
    stamp = context['attributes']
    if stamp is not None and (not isinstance(stamp, str) or len(stamp) != 64 or
                              any(c not in '0123456789abcdef' for c in stamp)):
        raise ValueError('invalid stash attribute fingerprint')
    position = context['position']
    if (type(position) is not int or position < 0 or new_oid is not None or
            remove_index and operation != 'stash-drop' or
            tuple(change.name for change in changes) != (STASH_LOG, STASH_REF)):
        raise ValueError('invalid stash journal operation')
    oid = ObjectId(context['stash'], repo.object_format)
    log, ref = changes
    prior = read_log(ref.before, log.before, repo.object_format)
    if operation == 'stash-capture':
        after = read_log(ref.after, log.after, repo.object_format)
        expected_old = prior[-1].new if prior else ObjectId('0' * repo.object_format.hex_size, repo.object_format)
        if position != 0 or not after or after[:-1] != prior or after[-1].new != oid or after[-1].old != expected_old:
            raise ValueError('stash capture must append exactly one record')
    else:
        if position >= len(prior) or prior[-1 - position].new != oid:
            raise ValueError('stash operation selects a different reflog entry')
        expected = without_entry(prior, position) if operation == 'stash-drop' else (ref.before, log.before)
        if expected != (ref.after, log.after):
            raise ValueError('stash operation has invalid ref or reflog effects')


def stash_trees(repo, oid, limits, budget=None):
    """Verify native tracked-only topology and complete file trees, with a shared budget."""
    budget = _Budget(limits) if budget is None else budget
    work, size = read_commit(repo, oid)
    budget.add(size)
    if len(work.parents) != 2:
        raise UnsupportedFormat('tracked-only stash requires exactly two parents')
    base, staged = work.parents
    index, size = read_commit(repo, staged)
    budget.add(size)
    if index.parents != (base,):
        raise InvalidObject('stash index commit must have the stash base as its sole parent')
    trees = tuple(_tree(repo, root, limits, budget) for root in (base, staged, oid))
    entries = set().union(*(tree.keys() for tree in trees))
    if len(entries) > limits.max_paths:
        raise ObjectLimitExceeded('stash path count exceeded')
    blobs = set()
    for tree in trees:
        for path, (blob, _) in tree.items():
            if blob not in blobs or path.split(b'/')[-1].lower() == b'.gitattributes':
                raw = repo.objects.read(blob)
                if raw.kind is not ObjectType.BLOB:
                    raise InvalidObject('stash file must name a blob')
                if blob not in blobs:
                    budget.add(len(raw.data))
                    blobs.add(blob)
                if path.split(b'/')[-1].lower() == b'.gitattributes':
                    validate_attributes(raw.data)
    return base, staged, work.tree, index.tree, trees
