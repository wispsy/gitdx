"""Bounded tree gitlinks and explicitly selected, inert .gitmodules metadata."""

from dataclasses import dataclass, field
import unicodedata

from .config import parse_values
from .errors import InvalidObject, UnsupportedFormat
from .object_store import ObjectLimitExceeded
from .objects import ObjectId, ObjectType, Tree
from .working_tree import portable_path


@dataclass(frozen=True, slots=True)
class SubmoduleLimits:
    max_entries: int = 100_000
    max_depth: int = 128
    max_path_bytes: int = 4096
    max_bytes: int = 64 * 1024 * 1024
    max_metadata_bytes: int = 1024 * 1024
    max_modules: int = 10_000

    def __post_init__(self):
        if any(type(getattr(self, name)) is not int or getattr(self, name) <= 0 for name in self.__slots__):
            raise ValueError('submodule limits must be positive integers')


@dataclass(frozen=True, slots=True)
class Gitlink:
    path: bytes
    oid: ObjectId


@dataclass(frozen=True, slots=True)
class SubmoduleMetadata:
    name: str
    path: bytes
    url: str = field(repr=False)
    # Optional native values are inert data, with credential-bearing strings
    # excluded from diagnostic representations just like URL values.
    options: tuple = field(default=(), repr=False)


@dataclass(frozen=True, slots=True)
class SubmoduleInspection:
    tree: ObjectId
    gitlinks: tuple[Gitlink, ...]
    modules: tuple[SubmoduleMetadata, ...]
    metadata_selected: bool
    metadata_present: bool


def _metadata(data, links, limits):
    if len(data) > limits.max_metadata_bytes:
        raise ObjectLimitExceeded('submodule metadata byte limit exceeded')
    values = parse_values(data)
    groups = {}
    allowed = {'path', 'url', 'update', 'branch', 'fetchrecursesubmodules', 'ignore', 'shallow'}
    for entry in values.entries:
        if entry.section != 'submodule' or not entry.subsection or entry.name not in allowed:
            raise UnsupportedFormat('unsupported .gitmodules section or variable')
        name = entry.subsection
        if not portable_path(name.encode('utf-8')):
            raise UnsupportedFormat('submodule name must be a relative portable path')
        if len(name.encode('utf-8')) > limits.max_path_bytes:
            raise ObjectLimitExceeded('submodule name byte limit exceeded')
        group = groups.setdefault(name, {})
        if len(groups) > limits.max_modules:raise ObjectLimitExceeded('submodule count exceeded')
        if entry.name in group or entry.value is None:
            raise UnsupportedFormat('ambiguous or missing .gitmodules value')
        group[entry.name] = entry.value
    result = []
    paths = set()
    folded_paths = set()
    for name, group in groups.items():
        if not group.get('path') or not group.get('url'):
            raise UnsupportedFormat('submodule metadata requires path and URL')
        path = portable_path(group['path'].encode('utf-8'))
        if not path or len(path) > limits.max_path_bytes:
            raise UnsupportedFormat('submodule metadata requires a bounded relative path')
        if path in paths or path not in links:
            raise UnsupportedFormat('submodule paths must uniquely name selected tree gitlinks')
        folded = unicodedata.normalize('NFC', group['path']).casefold()
        if folded in folded_paths:
            raise UnsupportedFormat('submodule paths alias under portable case folding')
        paths.add(path)
        folded_paths.add(folded)
        if 'update' in group and group['update'] not in ('checkout', 'rebase', 'merge', 'none'):
            raise UnsupportedFormat('unsupported submodule update metadata')
        if any(ord(c) < 32 or ord(c) == 127 for c in group['url']):
            raise UnsupportedFormat('submodule URL contains control characters')
        options = tuple(sorted((key, value) for key, value in group.items() if key not in ('path', 'url')))
        result.append(SubmoduleMetadata(name, path, group['url'], options))
    return tuple(sorted(result, key=lambda item: item.path))


def inspect_submodules(repo, tree, *, metadata=False, limits=None):
    """Inspect an exact tree without opening modules or interpreting their URLs.

    Gitlink commit IDs are retained even when absent from the superproject's
    store. Metadata, when selected, comes only from this tree's root blob.
    Worktree/index/config/remote metadata is never selected implicitly.
    """
    limits = limits or SubmoduleLimits()
    if type(metadata) is not bool:raise TypeError('metadata selection must be boolean')
    if not isinstance(tree, ObjectId) or tree.format != repo.object_format:
        raise InvalidObject('submodule inspection requires an exact same-format tree ID')
    stack = [(tree, b'', 0)]
    links = []
    count = total = 0
    modules_entry = None
    while stack:
        oid, base, depth = stack.pop()
        if depth > limits.max_depth:raise ObjectLimitExceeded('submodule tree depth exceeded')
        raw = repo.objects.read(oid)
        total += len(raw.data)
        if total > limits.max_bytes:raise ObjectLimitExceeded('submodule inspection byte limit exceeded')
        if raw.kind is not ObjectType.TREE:raise InvalidObject('submodule tree entry must name a tree')
        for entry in Tree.from_bytes(raw.data, repo.object_format).entries:
            count += 1
            if count > limits.max_entries:raise ObjectLimitExceeded('submodule tree entry limit exceeded')
            path = base + (b'/' if base else b'') + entry.name
            if len(path) > limits.max_path_bytes:raise ObjectLimitExceeded('submodule tree path byte limit exceeded')
            if entry.mode == 0o160000:
                links.append(Gitlink(path, entry.oid))
                if len(links) > limits.max_modules:raise ObjectLimitExceeded('gitlink count exceeded')
            elif entry.mode == 0o40000:stack.append((entry.oid, path, depth + 1))
            if not base and entry.name == b'.gitmodules':modules_entry = entry
    present = modules_entry is not None
    modules = ()
    if metadata and present:
        if modules_entry.mode not in (0o100644, 0o100755):
            raise UnsupportedFormat('.gitmodules metadata must be a regular blob')
        raw = repo.objects.read(modules_entry.oid)
        total += len(raw.data)
        if total > limits.max_bytes:raise ObjectLimitExceeded('submodule inspection byte limit exceeded')
        if raw.kind is not ObjectType.BLOB:raise InvalidObject('.gitmodules must name a blob')
        modules = _metadata(raw.data, {link.path for link in links}, limits)
    return SubmoduleInspection(tree, tuple(sorted(links, key=lambda item: item.path)),
                               modules, metadata, present)
