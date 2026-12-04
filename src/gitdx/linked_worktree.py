"""Explicit read-only inspection of an owner-controlled native linked worktree."""

from dataclasses import dataclass, field, replace
import os
from pathlib import Path
import stat

from .errors import UnsupportedFormat
from .filesystem import check_path, read_file, storage_names
from .names import InvalidRef, validate_refname
from .object_store import ObjectLimitExceeded
from .objects import ObjectId
from .packed_refs import PackedRefs
from .refs import DirectRef, ResolvedRef, SymbolicRef
from .repository import Repository


_PRIVATE = ('refs/bisect/', 'refs/worktree/', 'refs/rewritten/')


def _private(name):
    return name == 'HEAD' or name.startswith(_PRIVATE)


def _owned(root, path, *, directory=False):
    check_path(root, path)
    info = path.lstat()
    if not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)):
        raise UnsupportedFormat('linked-worktree metadata has the wrong file type')
    if hasattr(os, 'geteuid') and info.st_uid != os.geteuid():
        raise UnsupportedFormat('linked-worktree metadata must be owned by the caller')
    return info.st_dev, info.st_ino


def _path_value(data, base):
    data = data.removesuffix(b'\n').removesuffix(b'\r')
    if not data or any(c in data for c in (b'\0', b'\n', b'\r')):
        raise UnsupportedFormat('invalid linked-worktree path metadata')
    return Path(os.path.abspath(base / os.fsdecode(data)))


def _layout(work_tree, common_dir):
    identities = [_owned(work_tree, work_tree, directory=True),
                  _owned(common_dir, common_dir, directory=True)]
    marker = work_tree / '.git'
    _owned(work_tree, marker)
    gitfile = read_file(work_tree, marker, 4096)
    if not gitfile.startswith(b'gitdir: '):
        raise UnsupportedFormat('linked worktree requires a native gitfile')
    selected = _path_value(gitfile[8:], work_tree)
    # Git canonicalizes system aliases such as macOS /var -> /private/var.
    # Accept only the caller's root or that root's canonical ancestor spelling;
    # never resolve an arbitrary repository-supplied redirect into the root.
    relative = next((selected.relative_to(root) for root in (common_dir, common_dir.resolve())
                     if selected.is_relative_to(root)), None)
    if not relative or len(relative.parts) != 2 or relative.parts[0] != 'worktrees':
        raise UnsupportedFormat('gitfile does not select an entry in the trusted common directory')
    git_dir = common_dir / relative
    _owned(common_dir, common_dir / 'worktrees', directory=True)
    identities.append(_owned(common_dir, git_dir, directory=True))
    metadata = [gitfile]
    for name, expected in (('commondir', common_dir), ('gitdir', marker)):
        path = git_dir / name
        _owned(common_dir, path)
        data = read_file(common_dir, path, 4096)
        if _path_value(data, git_dir) not in (expected, expected.resolve()):
            raise UnsupportedFormat('linked-worktree path relationship changed or is foreign')
        metadata.append(data)
    for root in (common_dir, git_dir):
        for name in ('config.worktree', 'commondir' if root == common_dir else 'packed-refs'):
            path = root / name
            check_path(root, path)
            if path.exists():
                raise UnsupportedFormat('unsupported linked-worktree configuration or reference layout')
    _owned(common_dir, common_dir / 'config')
    metadata.append(read_file(common_dir, common_dir / 'config', 1024 * 1024))
    # Ordinary opening retains all of its extension, shallow, alternate and
    # promisor refusals. It is never returned through the inspection interface.
    common = Repository.open(common_dir)
    if common.config.ref_storage != 'files':
        raise UnsupportedFormat('linked-worktree inspection currently requires files refs')
    _owned(common_dir, git_dir / 'HEAD')
    locked = git_dir / 'locked'
    check_path(common_dir, locked)
    if locked.exists():
        _owned(common_dir, locked)
        read_file(common_dir, locked, 4096)
    return git_dir, replace(common.config, bare=False), tuple(identities), tuple(metadata), locked.exists()


@dataclass(frozen=True, slots=True)
class _ReadOnlyObjects:
    _reader: object = field(repr=False)
    _store: object = field(repr=False)

    @property
    def path(self):return self._store.path

    @property
    def format(self):return self._store.format

    @property
    def pack_limits(self):return self._store.pack_limits

    def read(self, oid):
        self._reader._check()
        return self._store.read(oid)

    def write(self, *args, **options):
        raise UnsupportedFormat('linked-worktree inspection is read-only')


@dataclass(frozen=True, slots=True)
class _ReadOnlyRefs:
    _reader: object = field(repr=False)

    def read(self, name):
        reader = self._reader
        reader._check()
        if name != 'HEAD':validate_refname(name)
        if not _private(name):
            from .refs import FilesRefStore
            return FilesRefStore(reader.common_dir, reader.objects).read(name)
        from .refs import FilesRefStore
        path = FilesRefStore(reader.git_dir, reader.objects)._path(name)
        try:data = read_file(reader.git_dir, path, 4096).removesuffix(b'\n')
        except FileNotFoundError:return None
        try:
            return (SymbolicRef(data[5:].decode('utf-8')) if data.startswith(b'ref: ')
                    else DirectRef(ObjectId(data.decode('ascii'), reader.object_format)))
        except UnicodeError as error:
            raise InvalidRef('invalid linked-worktree ref encoding') from error

    def resolve(self, name='HEAD'):
        chain = []
        for _ in range(16):
            if name in chain:raise InvalidRef('symbolic ref cycle')
            value = self.read(name)
            if not isinstance(value, SymbolicRef):
                return ResolvedRef(name, value.oid if value else None, tuple(chain))
            chain.append(name)
            name = value.target
        raise InvalidRef('symbolic ref chain exceeds the supported depth')

    def snapshot(self, prefix='refs/', *, max_refs=10_000, max_depth=64, check=None):
        if not isinstance(prefix, str) or not prefix.startswith('refs/'):
            raise ValueError('linked-worktree snapshots require a refs/ prefix')
        if any(type(n) is not int or n <= 0 for n in (max_refs, max_depth)):
            raise ValueError('reference limits must be positive integers')
        reader = self._reader
        reader._check()
        check = check or (lambda: None)
        try:data = read_file(reader.common_dir, reader.common_dir / 'packed-refs', 16 * 1024 * 1024)
        except FileNotFoundError:data = b''
        names = {e.name for e in PackedRefs.from_bytes(data, reader.object_format).entries
                 if not _private(e.name) and e.name.startswith(prefix)}
        stack = [(reader.common_dir, reader.common_dir / 'refs', 0),
                 (reader.git_dir, reader.git_dir / 'refs', 0)]
        scanned = 0
        while stack:
            check()
            root, path, depth = stack.pop()
            check_path(root, path)
            if not path.exists():continue
            if depth > max_depth:raise ObjectLimitExceeded('linked-worktree ref depth exceeded')
            for component in storage_names(path):
                check()
                scanned += 1
                if scanned > max_refs:raise ObjectLimitExceeded('linked-worktree ref scan budget exceeded')
                target = path / component
                check_path(root, target)
                name = target.relative_to(root).as_posix()
                private = _private(name + '/' if target.is_dir() else name)
                if root == reader.common_dir and private:continue
                if root == reader.git_dir and not private and name != 'refs':continue
                if target.is_dir():stack.append((root, target, depth + 1))
                elif name.startswith(prefix) and not component.endswith('.lock'):names.add(name)
                if len(names) > max_refs:raise ObjectLimitExceeded('linked-worktree ref count exceeded')
        if len(names) > max_refs:raise ObjectLimitExceeded('linked-worktree ref count exceeded')
        result = []
        for name in sorted(names):
            check()
            result.append((name, self.read(name)))
        return tuple(result)

    def update(self, *args, **options):
        raise UnsupportedFormat('linked-worktree inspection is read-only')

    delete = update


@dataclass(frozen=True, slots=True)
class LinkedWorktreeReader:
    """A separate reader, with no writable repository, index or lifecycle API.

    The caller owns both roots. Static path/ownership checks do not provide a
    sandbox against a process concurrently replacing directory components.
    Cross-worktree ref aliases and worktree-specific configuration are refused.
    """

    git_dir: Path
    common_dir: Path
    work_tree: Path
    config: object
    locked: bool
    _identities: tuple = field(repr=False)
    _metadata: tuple = field(repr=False)
    _store: object = field(repr=False)

    @classmethod
    def open(cls, path, *, common_dir, limits=None, pack_limits=None):
        work_tree = Path(os.path.abspath(path))
        common_dir = Path(os.path.abspath(common_dir))
        git_dir, config, identities, metadata, locked = _layout(work_tree, common_dir)
        from .pack import RepositoryObjectStore
        store = RepositoryObjectStore(common_dir / 'objects', config.object_format,
                                      limits=limits, pack_limits=pack_limits)
        reader = cls(git_dir, common_dir, work_tree, config, locked, identities, metadata, store)
        if reader.refs.read('HEAD') is None:raise InvalidRef('linked worktree requires HEAD')
        return reader

    def _check(self):
        git_dir, _, identities, metadata, _ = _layout(self.work_tree, self.common_dir)
        if (git_dir, identities, metadata) != (self.git_dir, self._identities, self._metadata):
            raise UnsupportedFormat('linked-worktree layout changed; explicitly reopen it')

    @property
    def object_format(self):return self.config.object_format

    @property
    def bare(self):return False

    @property
    def objects(self):return _ReadOnlyObjects(self, self._store)

    @property
    def refs(self):return _ReadOnlyRefs(self)

    @property
    def index(self):
        raise UnsupportedFormat('linked-worktree index operations are not selected')

    def _history(self):
        self._check()
        path = self.common_dir / 'info/grafts'
        check_path(self.common_dir, path)
        if path.exists() or self.refs.snapshot('refs/replace/'):
            raise UnsupportedFormat('replacement and graft history is unsupported')

    def resolve(self, revision, *, limits=None):
        from .revisions import resolve_revision
        self._history()
        return resolve_revision(self, revision, limits=limits)

    def log(self, start=None, *, max_count=100, limits=None):
        from .history import log
        self._history()
        return log(self, start, max_count=max_count, limits=limits)

    def walk_history(self, starts, *, limits=None):
        from .history import walk_history
        self._history()
        return walk_history(self, starts, limits=limits)

    def branches(self, *, limits=None):
        from .history import list_refs
        return list_refs(self, 'refs/heads/', limits=limits)

    def tags(self, *, limits=None):
        from .history import list_refs
        return list_refs(self, 'refs/tags/', limits=limits)
