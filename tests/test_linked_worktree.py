"""Native linked-layout routing, immutable inspection and conservative refusals."""

from pathlib import Path
import os
import tempfile
import unittest
from unittest.mock import patch

from gitdx import (Blob, GitdxError, LinkedWorktreeReader, ObjectFormat,
                   ObjectLimitExceeded, Repository, UnsupportedFormat)
from test_checkout_plan import commit_tree
import test_objects as oracle
from test_objects import git


def snapshot(root):
    return {p.relative_to(root).as_posix(): (p.stat().st_mode, p.read_bytes())
            for p in root.rglob('*') if p.is_file()}


def fixture(root, format):
    repo = Repository.init(root / 'main', object_format=format)
    first = commit_tree(repo, {b'file': b'first\n'})
    second = commit_tree(repo, {b'file': b'second\n'})
    repo.refs.update('refs/heads/main', second, expected=None)
    linked = root / 'linked'
    linked.mkdir()
    private = repo.git_dir / 'worktrees/linked'
    private.mkdir(parents=True)
    (linked / '.git').write_bytes(b'gitdir: ' + os.fsencode(private) + b'\n')
    (private / 'commondir').write_bytes(b'../..\n')
    (private / 'gitdir').write_bytes(os.fsencode(linked / '.git') + b'\n')
    (private / 'HEAD').write_bytes(str(first).encode() + b'\n')
    return repo, linked, private, first, second


class LinkedWorktreeTests(unittest.TestCase):
    def test_read_only_interface_and_shared_private_routing_without_helpers(self):
        for format in ObjectFormat:
            with self.subTest(format=format), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                repo, linked, private, first, second = fixture(root, format)
                for base, oid in ((repo.git_dir, second), (private, first)):
                    for name in ('bisect/good', 'worktree/private', 'rewritten/step'):
                        path = base / 'refs' / name
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_bytes(str(oid).encode() + b'\n')
                before = snapshot(root)
                with patch('subprocess.Popen', side_effect=AssertionError('helper executed')):
                    reader = LinkedWorktreeReader.open(linked, common_dir=repo.git_dir)
                    self.assertEqual(reader.refs.resolve().oid, first)
                    self.assertEqual(reader.refs.resolve('refs/heads/main').oid, second)
                    self.assertEqual(reader.resolve('HEAD^{tree}'), repo.resolve(first.hex + '^{tree}'))
                    self.assertEqual(reader.log()[0].oid, first)
                    self.assertEqual(dict(reader.branches())['refs/heads/main'], second)
                    for prefix in ('bisect/good', 'worktree/private', 'rewritten/step'):
                        self.assertEqual(reader.refs.read('refs/' + prefix).oid, first)
                    self.assertEqual(len(reader.refs.snapshot()), 4)
                    self.assertEqual(reader.objects.read(first), repo.objects.read(first))
                    with self.assertRaises(UnsupportedFormat):reader.objects.write(Blob(b'bad').to_raw())
                    with self.assertRaises(UnsupportedFormat):reader.refs.update('refs/heads/main', first, expected=second)
                    with self.assertRaises(UnsupportedFormat):reader.refs.delete('refs/heads/main', expected=second)
                    with self.assertRaises(UnsupportedFormat):reader.index
                    for method in ('commit', 'add', 'receive', 'apply_checkout', 'apply_merge', 'init'):
                        self.assertFalse(hasattr(reader, method))
                self.assertEqual(snapshot(root), before)
                with self.assertRaises(UnsupportedFormat):Repository.open(linked)
                with self.assertRaises(ObjectLimitExceeded):reader.refs.snapshot(max_refs=1)
                with self.assertRaises(GitdxError):reader.refs.read('worktrees/other/HEAD')

    def test_path_relationships_configuration_and_stale_layout_refuse(self):
        for format in ObjectFormat:
            with self.subTest(format=format), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                repo, linked, private, first, second = fixture(root, format)
                variants = ((linked / '.git', b'gitdir: /foreign/worktrees/x\n'),
                            (linked / '.git', b'gitdir: invalid\0path\n'),
                            (linked / '.git', b'x' * 4097),
                            (private / 'commondir', b'../../../foreign\n'),
                            (private / 'gitdir', os.fsencode(root / 'missing/.git') + b'\n'),
                            (private / 'HEAD', b'invalid\n'))
                for path, data in variants:
                    original = path.read_bytes()
                    path.write_bytes(data)
                    before = snapshot(root)
                    with self.subTest(path=path, data=data[:40]), self.assertRaises((GitdxError, OSError)):
                        LinkedWorktreeReader.open(linked, common_dir=repo.git_dir)
                    self.assertEqual(snapshot(root), before)
                    path.write_bytes(original)
                for path in (private / 'config.worktree', repo.git_dir / 'config.worktree',
                             private / 'packed-refs', repo.git_dir / 'shallow'):
                    path.write_bytes(b'unsupported\n')
                    with self.subTest(path=path), self.assertRaises(GitdxError):
                        LinkedWorktreeReader.open(linked, common_dir=repo.git_dir)
                    path.unlink()
                config = repo.git_dir / 'config'
                original = config.read_bytes()
                config.write_bytes(original + b'[extensions]\nworktreeConfig=true\n')
                with self.assertRaises(UnsupportedFormat):LinkedWorktreeReader.open(linked, common_dir=repo.git_dir)
                config.write_bytes(original)
                reader = LinkedWorktreeReader.open(linked, common_dir=repo.git_dir)
                config.write_bytes(original + b'\n# later change\n')
                with self.assertRaises(UnsupportedFormat):reader.objects.read(first)
                config.write_bytes(original)
                (private / 'commondir').write_bytes(os.fsencode(repo.git_dir) + b'\n')
                with self.assertRaises(UnsupportedFormat):reader.refs.resolve()

    def test_relative_gitfile_locked_entry_and_moved_worktree(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, linked, private, first, second = fixture(root, ObjectFormat.SHA1)
            (linked / '.git').write_bytes(b'gitdir: ' + os.fsencode(os.path.relpath(private, linked)) + b'\n')
            (private / 'locked').write_bytes(b'keep this worktree\n')
            before = snapshot(root)
            reader = LinkedWorktreeReader.open(linked, common_dir=repo.git_dir)
            self.assertTrue(reader.locked)
            self.assertEqual(reader.refs.resolve().oid, first)
            self.assertEqual(snapshot(root), before)
            moved = root / 'moved'
            linked.rename(moved)
            with self.assertRaises((GitdxError, OSError)):
                LinkedWorktreeReader.open(moved, common_dir=repo.git_dir)

    def test_foreign_owner_redirects_and_history_replacements_refuse(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, linked, private, first, second = fixture(root, ObjectFormat.SHA1)
            reader = LinkedWorktreeReader.open(linked, common_dir=repo.git_dir)
            grafts = repo.git_dir / 'info/grafts'
            grafts.parent.mkdir(exist_ok=True)
            grafts.write_bytes(b'')
            with self.assertRaises(UnsupportedFormat):reader.log()
            with self.assertRaises(UnsupportedFormat):reader.resolve('HEAD')
            grafts.unlink()
            if hasattr(os, 'geteuid'):
                with patch('gitdx.linked_worktree.os.geteuid', return_value=os.geteuid() + 1):
                    with self.assertRaises(UnsupportedFormat):
                        LinkedWorktreeReader.open(linked, common_dir=repo.git_dir)
            original = (private / 'commondir').read_bytes()
            (private / 'commondir').unlink()
            other = root / 'redirect'
            other.write_bytes(original)
            try:(private / 'commondir').symlink_to(other)
            except OSError:
                (private / 'commondir').write_bytes(original)
            else:
                with self.assertRaises(GitdxError):LinkedWorktreeReader.open(linked, common_dir=repo.git_dir)


class LinkedWorktreeNativeTests(unittest.TestCase):
    setUpClass = classmethod(oracle.GitOracleTests.setUpClass.__func__)

    def test_native_shared_packed_refs_private_heads_and_history(self):
        for format in ObjectFormat:
            with self.subTest(format=format), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                repo = Repository.init(root / 'main', object_format=format)
                first = commit_tree(repo, {b'file': b'one\n'})
                second = commit_tree(repo, {b'file': b'two\n'}, parents=(first,))
                repo.refs.update('refs/heads/main', second, expected=None)
                repo.refs.update('refs/tags/saved', first, expected=None)
                linked = root / 'linked'
                git(repo.work_tree, 'worktree', 'add', '--detach', str(linked), first.hex)
                for name in ('refs/bisect/good', 'refs/worktree/private', 'refs/rewritten/step'):
                    git(linked, 'update-ref', name, first.hex)
                    git(repo.work_tree, 'update-ref', name, second.hex)
                git(repo.work_tree, 'gc', '--prune=now')
                before = snapshot(root)
                reader = LinkedWorktreeReader.open(linked, common_dir=repo.git_dir)
                self.assertEqual(reader.refs.resolve().oid.hex, git(linked, 'rev-parse', 'HEAD').strip().decode())
                expected = git(linked, 'for-each-ref', '--format=%(refname) %(objectname)').decode().splitlines()
                actual = [name + ' ' + value.oid.hex for name, value in reader.refs.snapshot()]
                self.assertEqual(actual, expected)
                self.assertEqual([e.oid.hex for e in reader.log()], git(linked, 'rev-list', 'HEAD').decode().splitlines())
                self.assertEqual(reader.resolve(first.hex[:12]), first)
                self.assertEqual(reader.objects.read(second), repo.objects.read(second))
                self.assertEqual(snapshot(root), before)
                git(linked, 'switch', '-c', 'linked-branch')
                attached = LinkedWorktreeReader.open(linked, common_dir=repo.git_dir)
                self.assertEqual(attached.refs.resolve().name, 'refs/heads/linked-branch')
                self.assertEqual(attached.refs.resolve().oid, first)
