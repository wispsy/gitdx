"""Bounded, read-only attributes from explicitly selected local source views."""

from dataclasses import dataclass
from enum import StrEnum
import fnmatch
import os
import re

from .errors import InvalidObject, UnsupportedFormat
from .filesystem import read_file
from .ignore import _component
from .index import Index, IndexLimits
from .object_store import ObjectLimitExceeded
from .objects import ObjectId, ObjectType, Tree


class AttributeSource(StrEnum):
    WORKTREE = 'worktree'
    INDEX = 'index'
    TREE = 'tree'


class AttributeState(StrEnum):
    SET = 'set'
    UNSET = 'unset'
    VALUE = 'value'
    UNSPECIFIED = 'unspecified'


@dataclass(frozen=True, slots=True)
class AttributeValue:
    name: bytes
    state: AttributeState
    value: bytes | None = None

    @property
    def native_value(self):
        return self.value if self.state is AttributeState.VALUE else self.state.value.encode('ascii')


@dataclass(frozen=True, slots=True)
class AttributeResult:
    path: bytes
    values: tuple[AttributeValue, ...]


@dataclass(frozen=True, slots=True)
class AttributeLimits:
    max_file_bytes: int = 1024 * 1024
    max_rules: int = 10_000
    max_rule_bytes: int = 4096
    max_source_bytes: int = 64 * 1024 * 1024
    max_paths: int = 10_000
    max_attributes: int = 256
    max_path_bytes: int = 4096
    max_query_bytes: int = 1024 * 1024
    max_depth: int = 128
    max_files: int = 4096
    max_entries: int = 100_000
    max_traversal: int = 200_000
    max_work: int = 4_000_000
    max_results: int = 100_000

    def __post_init__(self):
        if any(type(getattr(self, name)) is not int or getattr(self, name) <= 0 for name in self.__slots__):
            raise ValueError('attribute limits must be positive integers')
        if self.max_file_bytes > 1024 * 1024 or self.max_rules > 10_000 or self.max_rule_bytes > 4096:
            raise ValueError('attribute file/rule limits may only lower the selected profile maxima')


def _name(value):
    if isinstance(value, str):value = value.encode('utf-8')
    if not isinstance(value, bytes) or not re.fullmatch(rb'[A-Za-z0-9_.][A-Za-z0-9_.-]*', value):
        raise UnsupportedFormat('unsupported attribute name')
    if value.startswith(b'builtin_'):
        raise UnsupportedFormat('reserved computed attributes are outside the selected profile')
    return value


def _query_path(value, limits):
    value = os.fsencode(value)
    if len(value) > limits.max_path_bytes:raise ObjectLimitExceeded('attribute query path bytes exceeded')
    path = value.removesuffix(b'/')
    parts = path.split(b'/')
    if (not path or b'\0' in value or
        any(part in (b'', b'.', b'..') or part.lower() == b'.git' for part in parts)):
        raise UnsupportedFormat('attributes require bounded relative byte paths without metadata traversal')
    if len(parts) > limits.max_depth:raise ObjectLimitExceeded('attribute path depth exceeded')
    return value


def _pattern_token(line):
    if not line.startswith(b'"'):
        tokens = line.split(None, 1)
        return tokens[0], tokens[1] if len(tokens) == 2 else b''
    result = bytearray()
    i = 1
    escapes = {97: 7, 98: 8, 116: 9, 110: 10, 118: 11, 102: 12, 114: 13, 92: 92, 34: 34}
    while i < len(line):
        char = line[i]
        i += 1
        if char == 34:
            if i < len(line) and line[i] not in b' \t\r':
                raise UnsupportedFormat('quoted attribute pattern requires a whitespace boundary')
            return bytes(result), line[i:].lstrip()
        if char == 92:
            if i >= len(line):raise UnsupportedFormat('incomplete quoted attribute escape')
            char = line[i]
            i += 1
            if char in escapes:char = escapes[char]
            elif 48 <= char <= 55:
                digits = bytes((char,)) + line[i:i + 2]
                if len(digits) != 3 or any(c < 48 or c > 55 for c in digits) or int(digits, 8) > 255:
                    raise UnsupportedFormat('attribute octal escapes require three byte digits')
                char = int(digits, 8)
                i += 2
            else:raise UnsupportedFormat('unsupported quoted attribute escape')
        result.append(char)
    raise UnsupportedFormat('unterminated quoted attribute pattern')


def _pattern_parts(pattern):
    if not pattern or b'\0' in pattern or pattern.startswith((b'!', b'[attr]')):
        raise UnsupportedFormat('negative attribute patterns and custom macros are unsupported')
    directory = pattern.endswith(b'/')
    pattern = pattern.removesuffix(b'/')
    anchored = pattern.startswith(b'/')
    pattern = pattern.removeprefix(b'/')
    parts = tuple(pattern.split(b'/'))
    if not pattern or any(not part for part in parts):
        raise UnsupportedFormat('empty attribute pattern component')
    for part in parts:
        i = 0
        while i < len(part):
            if part[i] == 92:
                i += 2
                if i > len(part):raise UnsupportedFormat('incomplete attribute pattern escape')
            elif part[i] == 91:
                start = i + 1
                if start < len(part) and part[start] == 33:start += 1
                if start < len(part) and part[start] == 93:start += 1
                end = part.find(b']', start)
                content = part[i + 1:end] if end >= 0 else b''
                if (end < 0 or not content or b'\\' in content or content.startswith(b'^') or
                    any(marker in content for marker in (b'[:', b'[.', b'[='))):
                    raise UnsupportedFormat('unsupported attribute character class')
                i = end + 1
            else:i += 1
        _component(part)
    return parts, not anchored and len(parts) == 1, directory


@dataclass(frozen=True, slots=True)
class _Rule:
    base: bytes
    parts: tuple[bytes, ...]
    basename: bool
    directory: bool
    values: tuple[AttributeValue, ...]

    def matches(self, path, context):
        context.work(1)
        directory = path.endswith(b'/')
        if self.directory and not directory:return False
        path = path.removesuffix(b'/')
        if self.base:
            if not path.startswith(self.base + b'/'):return False
            path = path[len(self.base) + 1:]
        parts = tuple(path.split(b'/'))
        if self.basename:parts = parts[-1:]
        positions = {0}
        for n, pattern in enumerate(self.parts):
            context.work(1)
            if pattern == b'**':
                start = min(positions) if positions else 0
                if n == len(self.parts) - 1 and n > 0:start += 1
                context.work(len(parts) + 1)
                positions = set(range(start, len(parts) + 1)) if positions else set()
            else:
                next_positions = set()
                for position in positions:
                    if position < len(parts):
                        context.work(max(1, len(pattern)) * max(1, len(parts[position])))
                        if fnmatch.fnmatchcase(parts[position], _component(pattern)):
                            next_positions.add(position + 1)
                positions = next_positions
        return len(parts) in positions


class _Context:
    def __init__(self, repo, source, tree, info, limits):
        self.repo, self.source, self.tree, self.info, self.limits = repo, source, tree, info, limits
        self.bytes = self.rules = self.files = self.entries = self.steps = self.work_done = 0
        self.cache = {}
        self.trees = {}
        self.index = None

    def charge(self, size):
        self.bytes += size
        if self.bytes > self.limits.max_source_bytes:raise ObjectLimitExceeded('attribute aggregate source bytes exceeded')

    def step(self, count=1):
        self.steps += count
        if self.steps > self.limits.max_traversal:raise ObjectLimitExceeded('attribute traversal budget exceeded')

    def work(self, count):
        self.work_done += count
        if self.work_done > self.limits.max_work:raise ObjectLimitExceeded('attribute match-work budget exceeded')

    def read_tree(self, oid):
        if oid not in self.trees:
            raw = self.repo.objects.read(oid)
            self.charge(len(raw.data))
            if raw.kind is not ObjectType.TREE:raise InvalidObject('attribute source requires tree objects')
            tree = Tree.from_bytes(raw.data, self.repo.object_format)
            self.entries += len(tree.entries)
            if self.entries > self.limits.max_entries:raise ObjectLimitExceeded('attribute tree entry budget exceeded')
            self.trees[oid] = {entry.name: entry for entry in tree.entries}
        return self.trees[oid]

    def read_index(self):
        if self.index is None:
            file = self.repo.index
            file._profile()
            limits = IndexLimits(max_bytes=min(64 * 1024 * 1024, self.limits.max_source_bytes),
                                 max_entries=self.limits.max_entries, max_path_bytes=self.limits.max_path_bytes)
            try:data = read_file(file.git_dir, file.path, limits.max_bytes, limit_error=ObjectLimitExceeded)
            except FileNotFoundError:index = Index(format=self.repo.object_format)
            else:
                self.charge(len(data))
                index = Index.from_bytes(data, self.repo.object_format, limits=limits)
            self.index = {}
            for entry in index.entries:
                self.step()
                if entry.path.split(b'/')[-1] == b'.gitattributes':
                    self.index.setdefault(entry.path, []).append(entry)
        return self.index

    def blob(self, entry):
        if entry.mode not in (0o100644, 0o100755):
            raise UnsupportedFormat('attribute source must be a regular blob')
        raw = self.repo.objects.read(entry.oid)
        self.charge(len(raw.data))
        if raw.kind is not ObjectType.BLOB:raise InvalidObject('attribute source must name a blob')
        return raw.data

    def source_file(self, base):
        path = base + (b'/' if base else b'') + b'.gitattributes'
        if self.source is AttributeSource.TREE:
            tree = self.read_tree(self.tree)
            for component in base.split(b'/') if base else ():
                self.step()
                entry = tree.get(component)
                if entry is None or entry.mode != 0o40000:return None
                tree = self.read_tree(entry.oid)
            entry = tree.get(b'.gitattributes')
            return self.blob(entry) if entry is not None else None
        if self.source is AttributeSource.WORKTREE:
            if self.repo.work_tree is None:raise UnsupportedFormat('worktree attribute source requires a working tree')
            if os.name == 'nt':
                from .working_tree import portable_path
                portable_path(path)
            try:
                data = read_file(self.repo.work_tree, self.repo.work_tree / os.fsdecode(path), self.limits.max_file_bytes,
                                 limit_error=ObjectLimitExceeded)
            except FileNotFoundError:pass
            else:
                self.charge(len(data))
                return data
        entries = self.read_index().get(path, ())
        if not entries:return None
        if len(entries) != 1 or entries[0].stage:
            raise UnsupportedFormat('unmerged attribute source requires an explicit resolution')
        return self.blob(entries[0])

    def rules_for(self, base, *, info=False):
        key = (base, info)
        if key not in self.cache:
            self.files += 1
            self.step()
            if self.files > self.limits.max_files:raise ObjectLimitExceeded('attribute source file budget exceeded')
            if info:
                root = getattr(self.repo, 'common_dir', self.repo.git_dir)
                try:data = read_file(root, root / 'info/attributes', self.limits.max_file_bytes, limit_error=ObjectLimitExceeded)
                except FileNotFoundError:data = None
                if data is not None:self.charge(len(data))
            else:data = self.source_file(base)
            self.cache[key] = self.parse(data, base) if data is not None else ()
        return self.cache[key]

    def parse(self, data, base):
        if len(data) > self.limits.max_file_bytes:raise ObjectLimitExceeded('attribute source file byte budget exceeded')
        if b'\0' in data:raise UnsupportedFormat('NUL in attribute source')
        result = []
        for line in data.removeprefix(b'\xef\xbb\xbf').split(b'\n'):
            line = line.strip(b' \t\r')
            if not line or line.startswith(b'#'):continue
            self.rules += 1
            if self.rules > self.limits.max_rules or len(line) > self.limits.max_rule_bytes:
                raise ObjectLimitExceeded('attribute rule budget exceeded')
            pattern, rest = _pattern_token(line)
            parts, basename, directory = _pattern_parts(pattern)
            values = []
            for token in rest.split():
                state = AttributeState.SET
                value = None
                if token.startswith((b'-', b'!')):
                    state = AttributeState.UNSET if token[:1] == b'-' else AttributeState.UNSPECIFIED
                    token = token[1:]
                elif b'=' in token:
                    token, value = token.split(b'=', 1)
                    state = AttributeState.VALUE
                values.append(AttributeValue(_name(token), state, value))
            result.append(_Rule(base, parts, basename, directory, tuple(values)))
        return tuple(result)


def resolve_attributes(repo, paths, names, *, source, tree=None, info=True, limits=None):
    """Resolve only selected local sources; never convert bytes or invoke helpers.

    Worktree sources fall back to the index when a local file is absent. Index
    and exact-tree sources have no worktree fallback. Optional local info rules
    have highest precedence. Ambient/system/global attributes are never read.
    """
    limits = limits or AttributeLimits()
    source = AttributeSource(source)
    if type(info) is not bool:raise TypeError('info selection must be boolean')
    if source is AttributeSource.TREE:
        if not isinstance(tree, ObjectId) or tree.format != repo.object_format:
            raise InvalidObject('tree attributes require an exact same-format tree ID')
    elif tree is not None:raise ValueError('tree ID is only valid with the tree source')
    from .linked_worktree import LinkedWorktreeReader
    if isinstance(repo, LinkedWorktreeReader):
        repo._check()
        if source is not AttributeSource.TREE:
            raise UnsupportedFormat('linked-worktree inspection selects exact-tree attributes only')
        config = repo.config
    else:
        from .config import parse_config
        from .repository_profile import check_repository_features
        config = parse_config(read_file(repo.git_dir, repo.git_dir / 'config', 1024 * 1024))
        check_repository_features(repo.git_dir, config)
        if config.object_format != repo.object_format or config.ref_storage != repo.config.ref_storage:
            raise UnsupportedFormat('attribute repository format changed; explicitly reopen it')
    if config.values.boolean('core', 'ignorecase'):
        raise UnsupportedFormat('attribute inspection currently selects case-sensitive byte matching')
    if isinstance(paths, (str, bytes)) or isinstance(names, (str, bytes)):
        raise TypeError('select explicit path and attribute-name sequences')
    selected_names = []
    query_bytes = 0
    for name in names:
        if len(selected_names) >= limits.max_attributes:raise ObjectLimitExceeded('requested attribute count exceeded')
        name = _name(name)
        query_bytes += len(name)
        if query_bytes > limits.max_query_bytes:raise ObjectLimitExceeded('attribute query bytes exceeded')
        selected_names.append(name)
    if not selected_names:raise ValueError('select at least one attribute name')
    selected_paths = []
    for path in paths:
        if len(selected_paths) >= limits.max_paths:raise ObjectLimitExceeded('attribute query path count exceeded')
        path = _query_path(path, limits)
        query_bytes += len(path)
        if query_bytes > limits.max_query_bytes:raise ObjectLimitExceeded('attribute query bytes exceeded')
        selected_paths.append(path)
    if len(selected_paths) * len(selected_names) > limits.max_results:
        raise ObjectLimitExceeded('attribute result count exceeded')
    context = _Context(repo, source, tree, info, limits)
    results = []
    for path in selected_paths:
        parent = path.removesuffix(b'/').rpartition(b'/')[0]
        bases = [b'']
        if parent:
            components = parent.split(b'/')
            bases.extend(b'/'.join(components[:n]) for n in range(1, len(components) + 1))
        groups = [context.rules_for(base) for base in bases]
        if info:groups.append(context.rules_for(b'', info=True))
        found = {}
        for rules in reversed(groups):
            for rule in reversed(rules):
                if not rule.matches(path, context):continue
                for value in reversed(rule.values):
                    context.work(1)
                    if value.name in found:continue
                    found[value.name] = value
                    if value.name == b'binary' and value.state is AttributeState.SET:
                        for name in (b'diff', b'merge', b'text'):
                            found.setdefault(name, AttributeValue(name, AttributeState.UNSET))
        results.append(AttributeResult(path, tuple(found.get(name, AttributeValue(name, AttributeState.UNSPECIFIED))
                                                  for name in selected_names)))
    return tuple(results)
