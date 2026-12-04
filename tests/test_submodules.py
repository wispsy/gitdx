"""Read-only gitlink inspection never opens a child repository or URL."""

from dataclasses import replace
from pathlib import Path
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from gitdx import (Blob, GitdxError, ObjectFormat, ObjectId, ObjectLimitExceeded,
                   Repository, SubmoduleLimits, Tree, TreeEntry, UnsupportedFormat, inspect_submodules)
from test_checkout_plan import commit_tree
from test_linked_worktree import snapshot
import test_objects as oracle
from test_objects import git


def make_tree(repo, links, modules=None, mode=0o100644):
    directories = {b'': {}}
    for path, oid in links.items():
        parts = path.split(b'/')
        for n in range(len(parts) - 1):
            base, child = b'/'.join(parts[:n]), b'/'.join(parts[:n + 1])
            directories.setdefault(child, {})
            directories[base][parts[n]] = child
        directories[b'/'.join(parts[:-1])][parts[-1]] = (0o160000, oid)
    if modules is not None:directories[b''][b'.gitmodules'] = (mode, repo.objects.write(Blob(modules).to_raw()))
    trees = {}
    for path in sorted(directories, key=lambda p: len(p), reverse=True):
        entries = [TreeEntry(0o40000, name, trees[value]) if isinstance(value, bytes)
                   else TreeEntry(value[0], name, value[1]) for name, value in directories[path].items()]
        trees[path] = repo.objects.write(Tree(tuple(entries), repo.object_format).to_raw())
    return trees[b'']


class SubmoduleTests(unittest.TestCase):
    def test_separate_empty_path_worker_opens_no_children_or_urls(self):
        for format in ObjectFormat:
            with self.subTest(format=format), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                repo = Repository.init(root, object_format=format)
                missing = ObjectId('1' * format.hex_size, format)
                tree = make_tree(repo, {b'lib': missing}, b'[submodule "lib"]\npath=lib\nurl=../remote\n')
                before = snapshot(root)
                code = '''import socket, subprocess, sys
from gitdx import Repository, ObjectId
def blocked(*args, **kwargs): raise AssertionError("unexpected helper, network or child open")
subprocess.Popen = socket.socket = blocked
repo = Repository.open(sys.argv[1])
Repository.open = blocked
result = repo.inspect_submodules(ObjectId(sys.argv[2], repo.object_format), metadata=True)
assert result.gitlinks[0].path == b"lib" and result.modules[0].url == "../remote"
'''
                subprocess.run([sys.executable, '-I', '-c', code, str(root), tree.hex],
                               env=dict(os.environ, PATH=''), capture_output=True, check=True)
                self.assertEqual(snapshot(root), before)

    def test_raw_missing_gitlinks_and_explicit_metadata_without_helpers(self):
        for format in ObjectFormat:
            with self.subTest(format=format), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                repo = Repository.init(root / 'repo', object_format=format)
                missing = ObjectId('1' * format.hex_size, format)
                modules = b'[submodule "library"]\npath=vendor/lib\nurl=https://user:example-password@example.invalid/lib\nbranch=main\n'
                tree = make_tree(repo, {b'vendor/lib': missing, b'raw/\xff\nname': missing}, modules)
                before = snapshot(root)
                with patch('subprocess.Popen', side_effect=AssertionError('helper executed')), \
                     patch('socket.socket', side_effect=AssertionError('network used')), \
                     patch('gitdx.repository.Repository.open', side_effect=AssertionError('child opened')):
                    raw = repo.inspect_submodules(tree)
                    self.assertEqual(raw.modules, ())
                    self.assertFalse(raw.metadata_selected)
                    selected = inspect_submodules(repo, tree, metadata=True)
                    self.assertEqual({link.path for link in selected.gitlinks}, {b'vendor/lib', b'raw/\xff\nname'})
                    self.assertTrue(all(link.oid == missing for link in selected.gitlinks))
                    self.assertEqual(selected.modules[0].name, 'library')
                    self.assertEqual(selected.modules[0].path, b'vendor/lib')
                    self.assertIn('example-password', selected.modules[0].url)
                    self.assertNotIn('example-password', repr(selected))
                    self.assertEqual(selected.modules[0].options, (('branch', 'main'),))
                self.assertEqual(snapshot(root), before)
                absent = repo.inspect_submodules(make_tree(repo, {b'vendor/lib': missing}), metadata=True)
                self.assertTrue(absent.metadata_selected)
                self.assertFalse(absent.metadata_present)
                self.assertEqual(absent.modules, ())

    def test_hostile_ambiguous_and_escaping_metadata_refuse_without_changes(self):
        for format in ObjectFormat:
            with self.subTest(format=format), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                repo = Repository.init(root, object_format=format)
                missing = ObjectId('1' * format.hex_size, format)
                variants = (b'[include]\npath=../outside\n', b'\xff',
                    b'[submodule "a"]\npath=../outside\nurl=../remote\n',
                    b'[submodule "../name"]\npath=lib\nurl=../remote\n',
                    b'[submodule "."]\npath=lib\nurl=../remote\n',
                    b'[submodule "a"]\npath=.git/modules/lib\nurl=../remote\n',
                    b'[submodule "a"]\npath=absent\nurl=../remote\n',
                    b'[submodule "a"]\npath=lib\npath=lib\nurl=../remote\n',
                    b'[submodule "a"]\npath=lib\nurl=../remote\n[submodule "b"]\npath=lib\nurl=../remote\n',
                    b'[submodule "a"]\npath=lib\nurl=../remote\nupdate=!execute\n',
                    b'[submodule "a"]\npath=lib\nurl="https://example.invalid/\\n"\n',
                    b'[submodule "a"]\npath=lib\n')
                for data in variants:
                    tree = make_tree(repo, {b'lib': missing}, data)
                    before = snapshot(root)
                    with self.subTest(data=data), self.assertRaises(GitdxError):
                        repo.inspect_submodules(tree, metadata=True)
                    self.assertEqual(snapshot(root), before)
                for mode in (0o120000, 0o160000):
                    tree = make_tree(repo, {b'lib': missing}, b'irrelevant', mode=mode)
                    with self.assertRaises(UnsupportedFormat):repo.inspect_submodules(tree, metadata=True)

    def test_budgets_formats_and_non_tree_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = Repository.init(root)
            missing = ObjectId('1' * 40)
            data = b'[submodule "a"]\npath=a/b/c\nurl=../remote\n'
            tree = make_tree(repo, {b'a/b/c': missing, b'd': missing}, data)
            limits = SubmoduleLimits()
            for field, value in (('max_entries', 1), ('max_depth', 1), ('max_path_bytes', 2),
                                 ('max_bytes', 1), ('max_metadata_bytes', 1), ('max_modules', 1)):
                before = snapshot(root)
                with self.subTest(field=field), self.assertRaises(ObjectLimitExceeded):
                    repo.inspect_submodules(tree, metadata=True, limits=replace(limits, **{field: value}))
                self.assertEqual(snapshot(root), before)
            for target in (repo.objects.write(Blob(b'not a tree').to_raw()), ObjectId('1' * 64, ObjectFormat.SHA256)):
                with self.assertRaises(GitdxError):repo.inspect_submodules(target)
            with self.assertRaises(TypeError):repo.inspect_submodules(tree, metadata='yes')
            for value in (0, -1, True):
                with self.assertRaises(ValueError):SubmoduleLimits(max_entries=value)


class SubmoduleNativeTests(unittest.TestCase):
    setUpClass = classmethod(oracle.GitOracleTests.setUpClass.__func__)

    def test_native_nested_uninitialized_and_old_form_layouts_stay_untouched(self):
        for format in ObjectFormat:
            with self.subTest(format=format), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                library = Repository.init(root / 'library', object_format=format)
                tip = commit_tree(library, {b'file': b'native library\n'})
                library.refs.update('refs/heads/main', tip, expected=None)
                repo = Repository.init(root / 'super', object_format=format)
                git(repo.work_tree, '-c', 'protocol.file.allow=always', 'submodule', 'add', str(library.work_tree), 'vendor/library')
                tree = ObjectId(git(repo.work_tree, 'write-tree').strip().decode(), format)
                native = git(repo.work_tree, 'ls-tree', '-rz', tree.hex).split(b'\0')
                expected = []
                for record in filter(None, native):
                    header, path = record.split(b'\t')
                    mode, kind, oid = header.split()
                    if mode == b'160000':expected.append((path, oid.decode()))
                before = snapshot(root)
                result = repo.inspect_submodules(tree, metadata=True)
                self.assertEqual([(link.path, link.oid.hex) for link in result.gitlinks], expected)
                self.assertEqual(result.modules[0].url, git(repo.work_tree, 'config', '--blob', tree.hex + ':.gitmodules', '--get', 'submodule.vendor/library.url').strip().decode())
                self.assertEqual(snapshot(root), before)
                # Old-form child metadata is deliberately never opened.
                marker = repo.work_tree / 'vendor/library/.git'
                child_git = Path(git(marker.parent, 'rev-parse', '--absolute-git-dir').strip().decode())
                marker.unlink()
                shutil.move(str(child_git), str(marker))
                git(root, 'config', '--file', str(marker / 'config'), '--unset', 'core.worktree')
                self.assertEqual(git(marker.parent, 'rev-parse', 'HEAD').strip().decode(), tip.hex)
                before = snapshot(root)
                self.assertEqual(repo.inspect_submodules(tree, metadata=True), result)
                self.assertEqual(snapshot(root), before)
                (marker / 'config').write_bytes(b'hostile child config\n')
                before = snapshot(root)
                self.assertEqual(repo.inspect_submodules(tree, metadata=True), result)
                self.assertEqual(snapshot(root), before)
                shutil.rmtree(repo.work_tree / 'vendor/library')
                before = snapshot(root)
                self.assertEqual(repo.inspect_submodules(tree, metadata=True), result)
                self.assertEqual(snapshot(root), before)
