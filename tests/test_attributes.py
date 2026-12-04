"""Native attribute precedence, byte patterns, source views and refusal budgets."""

from dataclasses import replace
from pathlib import Path
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from gitdx import (AttributeLimits, AttributeState, Blob, GitdxError, IndexEntry, ObjectFormat,
                   ObjectId, ObjectLimitExceeded, Repository, UnsupportedFormat, resolve_attributes)
from test_checkout_plan import commit_tree
from test_linked_worktree import snapshot
import test_objects as oracle
from test_objects import git


def native_records(results):
    return b''.join(result.path + b'\0' + value.name + b'\0' + value.native_value + b'\0'
                    for result in results for value in result.values)


def indexed(repo, files):
    entries = tuple(IndexEntry(path, repo.objects.write(Blob(data).to_raw()), 0o100644)
                    for path, data in files.items())
    with repo.index.transaction() as transaction:
        transaction.replace(entries)
        transaction.commit()


class AttributeTests(unittest.TestCase):
    def test_nul_sources_refuse_in_each_view_and_local_info_without_changes(self):
        for format in ObjectFormat:
            with self.subTest(format=format), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                repo = Repository.init(root, object_format=format)
                for local_info in (False, True):
                    data = b'* value=before\0after\n'
                    regular = b'* value=clean\n' if local_info else data
                    indexed(repo, {b'.gitattributes': regular})
                    (root / '.gitattributes').write_bytes(regular)
                    commit = commit_tree(repo, {b'.gitattributes': regular})
                    tree = repo.resolve(commit.hex + '^{tree}')
                    if local_info:
                        info = repo.git_dir / 'info/attributes'
                        info.parent.mkdir(exist_ok=True)
                        info.write_bytes(data)
                    before = snapshot(root)
                    for source in ('worktree', 'index', 'tree'):
                        with self.subTest(source=source, local_info=local_info), self.assertRaisesRegex(UnsupportedFormat, 'NUL'):
                            repo.resolve_attributes(['file'], ['value'], source=source,
                                                    **({'tree': tree} if source == 'tree' else {}))
                        self.assertEqual(snapshot(root), before)

    def test_separate_empty_path_worker_for_each_selected_view(self):
        for format in ObjectFormat:
            with self.subTest(format=format), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                repo = Repository.init(root, object_format=format)
                data = b'*.bin binary\n'
                indexed(repo, {b'.gitattributes': data})
                (root / '.gitattributes').write_bytes(data)
                commit = commit_tree(repo, {b'.gitattributes': data})
                tree = repo.resolve(commit.hex + '^{tree}')
                info = repo.git_dir / 'info/attributes'
                info.parent.mkdir(exist_ok=True)
                info.write_bytes(b'*.bin !text\n')
                before = snapshot(root)
                code = '''import socket, subprocess, sys
from gitdx import Repository, ObjectId, AttributeState
def blocked(*args, **kwargs): raise AssertionError("unexpected helper or network")
subprocess.Popen = socket.socket = blocked
repo = Repository.open(sys.argv[1])
for source in ("tree", "index", "worktree"):
    options = {"tree": ObjectId(sys.argv[2], repo.object_format)} if source == "tree" else {}
    values = repo.resolve_attributes(["file.bin"], ["binary", "text"], source=source, **options)[0].values
    assert values[0].state is AttributeState.SET and values[1].state is AttributeState.UNSPECIFIED
    values = repo.resolve_attributes(["file.bin"], ["text"], source=source, info=False, **options)[0].values
    assert values[0].state is AttributeState.UNSET
'''
                subprocess.run([sys.executable, '-I', '-c', code, str(root), tree.hex],
                               env=dict(os.environ, PATH=''), capture_output=True, check=True)
                self.assertEqual(snapshot(root), before)

    def test_explicit_four_states_and_inert_transform_attributes(self):
        for format in ObjectFormat:
            with self.subTest(format=format), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                repo = Repository.init(root, object_format=format)
                commit = commit_tree(repo, {b'.gitattributes': b'*.txt a -b c=value !d filter=must-not-run\n'})
                tree = repo.resolve(commit.hex + '^{tree}')
                before = snapshot(root)
                with patch('subprocess.Popen', side_effect=AssertionError('helper executed')), \
                     patch('socket.socket', side_effect=AssertionError('network used')):
                    result = resolve_attributes(repo, [b'raw/\xff\nfile.txt'], ['a', 'b', 'c', 'd', 'absent', 'filter'], source='tree', tree=tree, info=False)
                values = result[0].values
                self.assertEqual([value.state for value in values], [AttributeState.SET, AttributeState.UNSET,
                    AttributeState.VALUE, AttributeState.UNSPECIFIED, AttributeState.UNSPECIFIED, AttributeState.VALUE])
                self.assertEqual(values[2].value, b'value')
                self.assertEqual(values[5].value, b'must-not-run')
                self.assertEqual(result[0].path, b'raw/\xff\nfile.txt')
                self.assertEqual(snapshot(root), before)

    def test_worktree_fallback_index_only_and_info_selection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = Repository.init(root)
            indexed(repo, {b'.gitattributes': b'* source=index a\n', b'dir/.gitattributes': b'* -a nested\n'})
            (root / '.gitattributes').write_bytes(b'* source=worktree a\n')
            info = repo.git_dir / 'info/attributes'
            info.parent.mkdir(exist_ok=True)
            info.write_bytes(b'* source=info !nested\n')
            before = snapshot(root)
            names = ['source', 'a', 'nested']
            self.assertEqual(repo.resolve_attributes(['dir/file'], names, source='worktree', info=False)[0].values[0].value, b'worktree')
            values = repo.resolve_attributes(['dir/file'], names, source='worktree')[0].values
            self.assertEqual(values[0].value, b'info')
            self.assertEqual(values[1].state, AttributeState.UNSET)
            self.assertEqual(values[2].state, AttributeState.UNSPECIFIED)
            self.assertEqual(repo.resolve_attributes(['file'], names, source='index', info=False)[0].values[0].value, b'index')
            self.assertEqual(snapshot(root), before)
            (root / '.gitattributes').unlink()
            self.assertEqual(repo.resolve_attributes(['file'], names, source='worktree', info=False)[0].values[0].value, b'index')

    def test_unsupported_macros_syntax_modes_and_metadata_paths_preserve_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = Repository.init(root)
            variants = (b'[attr]custom -text\n* custom\n', b'!negative a\n', b'"bad\\x" a\n',
                        b'* -a=value\n', b'[[:digit:]] a\n', b'[unfinished a\n', b'* builtin_objectmode\n')
            for data in variants:
                (root / '.gitattributes').write_bytes(data)
                before = snapshot(root)
                with self.subTest(data=data), self.assertRaises(GitdxError):
                    repo.resolve_attributes(['file'], ['a'], source='worktree', info=False)
                self.assertEqual(snapshot(root), before)
            (root / '.gitattributes').write_bytes(b'* text\n')
            before = snapshot(root)
            with self.assertRaises(UnsupportedFormat):repo.add('.gitattributes')
            self.assertEqual(snapshot(root), before)
            for path in ('../escape', '.git/config', '/absolute', 'a//b'):
                with self.subTest(path=path), self.assertRaises(GitdxError):
                    repo.resolve_attributes([path], ['a'], source='worktree')
            for mode in (0o120000, 0o160000):
                oid = repo.objects.write(Blob(b'* a\n').to_raw())
                with repo.index.transaction() as transaction:
                    transaction.replace((IndexEntry(b'.gitattributes', oid, mode),))
                    transaction.commit()
                with self.assertRaises(UnsupportedFormat):repo.resolve_attributes(['file'], ['a'], source='index')
            with repo.index.transaction() as transaction:
                transaction.replace((IndexEntry(b'.gitattributes', oid, 0o100644, stage=2),))
                transaction.commit()
            with self.assertRaises(UnsupportedFormat):repo.resolve_attributes(['file'], ['a'], source='index')

    def test_budget_exhaustion_and_invalid_inputs_have_no_effect(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = Repository.init(root)
            commit = commit_tree(repo, {b'.gitattributes': b'* a=value b\n* -b\n', b'dir/.gitattributes': b'* c\n'})
            tree = repo.resolve(commit.hex + '^{tree}')
            limits = AttributeLimits()
            fields = (('max_file_bytes', 1), ('max_rules', 1), ('max_rule_bytes', 2), ('max_source_bytes', 1),
                      ('max_paths', 1), ('max_attributes', 1), ('max_path_bytes', 2), ('max_query_bytes', 2),
                      ('max_depth', 1), ('max_files', 1), ('max_entries', 1), ('max_traversal', 1),
                      ('max_work', 1), ('max_results', 1))
            for field, value in fields:
                before = snapshot(root)
                with self.subTest(field=field), self.assertRaises(ObjectLimitExceeded):
                    repo.resolve_attributes(['dir/deep/file', 'other'], ['a', 'b'], source='tree', tree=tree,
                                            info=False, limits=replace(limits, **{field: value}))
                self.assertEqual(snapshot(root), before)
            for value in (0, -1, True):
                with self.assertRaises(ValueError):AttributeLimits(max_work=value)
            with self.assertRaises(ValueError):AttributeLimits(max_file_bytes=1024 * 1024 + 1)
            with self.assertRaises(TypeError):repo.resolve_attributes('file', ['a'], source='worktree')
            with self.assertRaises(ValueError):repo.resolve_attributes(['file'], [], source='worktree')
            with self.assertRaises(GitdxError):repo.resolve_attributes(['file'], ['a'], source='tree', tree=ObjectId('1' * 64, ObjectFormat.SHA256))

    def test_no_global_sources_and_changed_config_are_refused_when_unsupported(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = Repository.init(root / 'repo')
            outside = root / 'ambient'
            outside.write_bytes(b'* external\n')
            config = repo.git_dir / 'config'
            config.write_bytes(config.read_bytes() + b'[core]\nattributesFile=' + outside.as_posix().encode('utf-8') + b'\n')
            before = snapshot(root)
            self.assertEqual(repo.resolve_attributes(['file'], ['external'], source='worktree')[0].values[0].state,
                             AttributeState.UNSPECIFIED)
            self.assertEqual(snapshot(root), before)
            config.write_bytes(config.read_bytes() + b'[core]\nignoreCase=true\n')
            with self.assertRaises(UnsupportedFormat):repo.resolve_attributes(['file'], ['a'], source='worktree')


class AttributeNativeTests(unittest.TestCase):
    setUpClass = classmethod(oracle.GitOracleTests.setUpClass.__func__)

    def test_native_patterns_precedence_macros_and_all_source_views(self):
        for format in ObjectFormat:
            with self.subTest(format=format), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                repo = Repository.init(root, object_format=format)
                (root / 'dir/deep').mkdir(parents=True)
                data = (b'* root a=one\n*.txt text kind=plain\n/anchored a=anchored\n'
                        b'dir/** deep\n**/note?.[ch] code\ndir/ directory\n'
                        b'test[0-9].c number\ntest[!0-9].c nonnumber\na/**/b.txt middle\n'
                        b'literal\\*.txt literal\nliteral\\[.txt bracket\n'
                        b'"space name" quoted\n"raw\\377\\nname" raw\n\\#hash hash\n\\!bang bang\n'
                        b'*.bin binary\n*.bin text\nempty.txt empty=\n')
                (root / '.gitattributes').write_bytes(data)
                (root / 'dir/.gitattributes').write_bytes(b'*.txt -text !kind local\nnote* a=child\n')
                (root / 'dir/deep/.gitattributes').write_bytes(b'* a=deep\n')
                info = repo.git_dir / 'info/attributes'
                info.parent.mkdir(exist_ok=True)
                info.write_bytes(b'special.txt info !a\n')
                git(root, 'add', '.')
                tree = ObjectId(git(root, 'write-tree').strip().decode(), format)
                paths = [b'file.txt', b'dir/file.txt', b'dir/deep/file.txt', b'anchored', b'dir/anchored',
                         b'dir/note1.c', b'note9.h', b'space name', b'raw\xff\nname', b'#hash', b'!bang',
                         b'file.bin', b'special.txt', b'empty.txt', b'dir/', b'dir/deep/']
                paths.extend((b'test1.c', b'testx.c', b'a/b.txt', b'a/x/y/b.txt', b'literal*.txt', b'literal[.txt'))
                names = ['root', 'a', 'text', 'kind', 'deep', 'code', 'directory', 'quoted', 'raw', 'hash',
                         'bang', 'binary', 'diff', 'merge', 'local', 'info', 'empty', 'absent']
                names.extend(('number', 'nonnumber', 'middle', 'literal', 'bracket'))
                for source, options in (('worktree', ()), ('index', ('--cached',)), ('tree', ('--source=' + tree.hex,))):
                    expected = git(root, '-c', 'core.attributesFile=' + os.devnull, 'check-attr', *options,
                                   '--stdin', '-z', *names, data=b'\0'.join(paths) + b'\0')
                    before = snapshot(root)
                    actual = repo.resolve_attributes(paths, names, source=source,
                                                     **({'tree': tree} if source == 'tree' else {}))
                    self.assertEqual(native_records(actual), expected)
                    self.assertEqual(snapshot(root), before)
                # Worktree precedence and missing-file index fallback retain
                # the source selection rather than silently selecting a tree.
                (root / '.gitattributes').write_bytes(b'* a=working\n')
                for missing in (False, True):
                    if missing:
                        (root / '.gitattributes').unlink()
                        (root / 'dir/.gitattributes').unlink()
                    for source, options in (('worktree', ()), ('index', ('--cached',))):
                        expected = git(root, '-c', 'core.attributesFile=' + os.devnull, 'check-attr', *options,
                                       '--stdin', '-z', 'a', 'text', 'local', data=b'file.txt\0dir/file.txt\0')
                        actual = repo.resolve_attributes(['file.txt', 'dir/file.txt'], ['a', 'text', 'local'], source=source)
                        self.assertEqual(native_records(actual), expected)
                # A later macro unset/unspecified suppresses earlier expansion.
                for suffix in (b'-binary', b'!binary'):
                    (root / '.gitattributes').write_bytes(b'* binary\n* ' + suffix + b'\n')
                    expected = git(root, '-c', 'core.attributesFile=' + os.devnull, 'check-attr', '--stdin', '-z',
                                   'binary', 'text', 'diff', data=b'file\0')
                    self.assertEqual(native_records(repo.resolve_attributes(['file'], ['binary', 'text', 'diff'],
                                                                           source='worktree')), expected)
