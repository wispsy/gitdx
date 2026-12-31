"""Tracked-only stash planning, native interoperability and guarded recovery."""

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from gitdx import (CheckoutConflict, CheckoutLimits, CheckoutRecoveryRequired, ObjectFormat,
                   ObjectId, ObjectLimitExceeded, RefConflict, RefLocked, Repository,
                   UnsupportedFormat)
import gitdx.worktree_transaction as transaction
from test_merge import snapshot
from test_objects import IDENTITY
import test_objects as oracle


BASE = {'file': b'base\n', 'erase': b'erase\n', 'stage-delete': b'remove\n',
        'mode': b'unchanged\n', 'binary': b'base\0\xff', 'unrelated': b'base\n',
        '.gitignore': b'ignored\n'}
DIRTY_NAMES = ('file', 'stage-delete', 'added', 'mode', 'binary')


def repository(root, object_format=ObjectFormat.SHA1):
    repo = Repository.init(root, object_format=object_format)
    for name, data in BASE.items():
        (repo.work_tree / name).write_bytes(data)
    repo.add('.')
    tip = repo.commit(author=IDENTITY, committer=IDENTITY, expected_head=None, message=b'base\n')
    return repo, tip


def dirty(root, add, filemode):
    (root / 'file').write_bytes(b'staged\n')
    (root / 'added').write_bytes(b'added staged\n')
    (root / 'stage-delete').unlink()
    (root / 'binary').write_bytes(b'staged\0\xff')
    if filemode:
        (root / 'mode').chmod(0o700)
    add(*DIRTY_NAMES)
    (root / 'file').write_bytes(b'working\n')
    (root / 'added').write_bytes(b'added working\n')
    (root / 'binary').write_bytes(b'working\0\xff')
    (root / 'erase').unlink()
    (root / 'untracked').write_bytes(b'leave this\n')
    (root / 'ignored').write_bytes(b'leave ignored\n')


def capture_plan(repo, head, message=b'save changes\n'):
    return repo.plan_stash_capture(expected_head=head, identity=IDENTITY, message=message)


def working_state(repo):
    return {name: value for name, value in snapshot(repo).items() if not name.startswith('.git/')}


def native_working_state(repo):
    return {name: (stat.S_IFMT(mode) | (mode & stat.S_IXUSR), digest)
            for name, (mode, digest) in working_state(repo).items()}


class StashTests(unittest.TestCase):
    def test_capture_inspect_apply_plans_are_pure_and_validate_inputs(self):
        for object_format in ObjectFormat:
            with self.subTest(format=object_format), TemporaryDirectory() as directory:
                repo, head = repository(Path(directory) / 'repo', object_format)
                dirty(repo.work_tree, repo.add, repo.config.filemode)
                before = snapshot(repo)
                with self.assertRaises(RefConflict):
                    capture_plan(repo, ObjectId('1' * object_format.hex_size, object_format))
                with self.assertRaises(ObjectLimitExceeded):
                    repo.plan_stash_capture(expected_head=head, identity=IDENTITY, message=b'budget',
                                            limits=CheckoutLimits(max_file_bytes=1))
                plan = capture_plan(repo, head)
                self.assertEqual(snapshot(repo), before)
                with repo.refs._lock(repo.git_dir / 'logs/refs/stash'):
                    with self.assertRaises(RefLocked):
                        repo.capture_stash(plan)
                self.assertEqual(snapshot(repo), before)
                (repo.work_tree / 'file').write_bytes(b'edited after review\n')
                with self.assertRaises(CheckoutConflict):
                    repo.capture_stash(plan)
                (repo.work_tree / 'file').write_bytes(b'working\n')
                result = repo.capture_stash(capture_plan(repo, head))
                entry, = repo.list_stashes()
                self.assertEqual((result.oid, result.head), (entry.oid, head))
                self.assertEqual((repo.work_tree / 'untracked').read_bytes(), b'leave this\n')
                self.assertEqual((repo.work_tree / 'ignored').read_bytes(), b'leave ignored\n')
                self.assertFalse((repo.work_tree / 'added').exists())
                clean = snapshot(repo)
                inspected = repo.inspect_stash(entry)
                self.assertEqual(inspected.base, head)
                self.assertIn(b'stage-delete', {change.path for change in inspected.staged_changes})
                self.assertIn(b'erase', {change.path for change in inspected.unstaged_changes})
                apply = repo.plan_stash_apply(entry, expected_head=head, restore_index=True)
                self.assertEqual(snapshot(repo), clean)
                self.assertTrue(apply.index_changes)
                self.assertTrue(apply.worktree_changes)
                repo.apply_stash(apply)
                self.assertEqual(repo.list_stashes(), (entry,))
                self.assertEqual((repo.work_tree / 'file').read_bytes(), b'working\n')
                indexed = next(e for e in repo.index.read().entries if e.path == b'file')
                self.assertEqual(repo.objects.read(indexed.oid).data, b'staged\n')

    def test_capture_never_removes_a_staged_deletion_recreated_as_untracked(self):
        with TemporaryDirectory() as directory:
            repo, head = repository(Path(directory) / 'repo')
            (repo.work_tree / 'file').unlink()
            repo.add('file')
            (repo.work_tree / 'file').write_bytes(b'untracked replacement\n')
            before = snapshot(repo)
            with self.assertRaises(CheckoutConflict):
                capture_plan(repo, head)
            self.assertEqual(snapshot(repo), before)
            self.assertEqual(repo.list_stashes(), ())

    def test_apply_protects_staged_working_and_untracked_inputs(self):
        with TemporaryDirectory() as directory:
            repo, head = repository(Path(directory) / 'repo')
            dirty(repo.work_tree, repo.add, repo.config.filemode)
            repo.capture_stash(capture_plan(repo, head))
            entry, = repo.list_stashes()
            reviewed = repo.plan_stash_apply(entry, expected_head=head, restore_index=False)
            obstruction = repo.work_tree / 'added'
            obstruction.write_bytes(b'untracked obstruction\n')
            before = snapshot(repo)
            with self.assertRaises(CheckoutConflict):
                repo.apply_stash(reviewed)
            self.assertEqual(snapshot(repo), before)
            obstruction.unlink()
            path = repo.work_tree / 'unrelated'
            path.write_bytes(b'working edit\n')
            before = snapshot(repo)
            with self.assertRaises(CheckoutConflict):
                repo.plan_stash_apply(entry, expected_head=head, restore_index=False)
            self.assertEqual(snapshot(repo), before)
            repo.add('unrelated')
            before = snapshot(repo)
            with self.assertRaises(CheckoutConflict):
                repo.plan_stash_apply(entry, expected_head=head, restore_index=True)
            self.assertEqual(snapshot(repo), before)
            self.assertEqual(repo.list_stashes(), (entry,))

    def test_apply_merges_independent_head_changes_and_previews_conflicts(self):
        for conflict in (False, True):
            with self.subTest(conflict=conflict), TemporaryDirectory() as directory:
                repo, head = repository(Path(directory) / 'repo')
                (repo.work_tree / 'file').write_bytes(b'stashed\n')
                repo.capture_stash(capture_plan(repo, head))
                entry, = repo.list_stashes()
                name = 'file' if conflict else 'unrelated'
                (repo.work_tree / name).write_bytes(b'current branch change\n')
                repo.add(name)
                current = repo.commit(author=IDENTITY, committer=IDENTITY, expected_head=head, message=b'new head\n')
                before = snapshot(repo)
                plan = repo.plan_stash_apply(entry, expected_head=current, restore_index=True)
                self.assertEqual(snapshot(repo), before)
                self.assertEqual(bool(plan.conflicts), conflict)
                if conflict:
                    with self.assertRaises(CheckoutConflict):
                        repo.apply_stash(plan)
                    self.assertEqual(snapshot(repo), before)
                else:
                    repo.apply_stash(plan)
                    self.assertEqual((repo.work_tree / 'file').read_bytes(), b'stashed\n')
                    self.assertEqual((repo.work_tree / 'unrelated').read_bytes(), b'current branch change\n')
                self.assertEqual(repo.list_stashes(), (entry,))

    def test_capture_recovers_each_publication_boundary(self):
        for boundary in ('ref', 'cleanup', 'commit', 'retire'):
            with self.subTest(boundary=boundary), TemporaryDirectory() as directory:
                repo, head = repository(Path(directory) / 'repo', ObjectFormat.SHA256)
                dirty(repo.work_tree, repo.add, repo.config.filemode)
                original_files = working_state(repo)
                original_index = (repo.git_dir / 'index').read_bytes()
                plan = capture_plan(repo, head)
                put, save = transaction._put, transaction._save

                def interrupt_ref(repository, name, data):
                    if name == 'refs/stash':
                        self.assertTrue((repo.git_dir / 'logs/refs/stash').exists())
                        self.assertEqual(working_state(repo), original_files)
                        raise OSError('interrupted ref')
                    return put(repository, name, data)

                def interrupt_cleanup(repository, before, after, desired, limits):
                    self.assertEqual(repo.refs.resolve('refs/stash').oid, plan.oid)
                    self.assertIn(plan.oid.hex.encode(), (repo.git_dir / 'logs/refs/stash').read_bytes())
                    self.assertEqual(working_state(repo), original_files)
                    raise OSError('interrupted cleanup')

                def interrupt_commit(root, receipt):
                    if receipt['phase'] == 'committed':
                        raise OSError('interrupted commit')
                    return save(root, receipt)

                changes = {'ref': ('_put', interrupt_ref), 'cleanup': ('_install', interrupt_cleanup),
                           'commit': ('_save', interrupt_commit), 'retire': ('_finalize', OSError('interrupted retire'))}
                name, fault = changes[boundary]
                with patch.object(transaction, name, side_effect=fault), self.assertRaises(CheckoutRecoveryRequired):
                    repo.capture_stash(plan)
                state = repo.git_dir / 'operation-state'
                self.assertEqual(json.loads((state / 'operation').read_bytes())['version'], 3)
                with self.assertRaises(CheckoutRecoveryRequired):
                    repo.plan_reset(head, mode='hard', expected_head=head)
                result = Repository.open(repo.work_tree).recover_operation()
                self.assertEqual(result.rolled_back, boundary != 'retire')
                self.assertFalse(state.exists())
                if boundary == 'retire':
                    self.assertEqual(repo.list_stashes()[0].oid, plan.oid)
                    self.assertEqual((repo.work_tree / 'file').read_bytes(), BASE['file'])
                else:
                    self.assertEqual(repo.list_stashes(), ())
                    self.assertEqual(working_state(repo), original_files)
                    self.assertEqual((repo.git_dir / 'index').read_bytes(), original_index)

    def test_apply_recovery_refuses_later_edits_then_preserves_the_stash(self):
        with TemporaryDirectory() as directory:
            repo, head = repository(Path(directory) / 'repo')
            dirty(repo.work_tree, repo.add, repo.config.filemode)
            repo.capture_stash(capture_plan(repo, head))
            entry, = repo.list_stashes()
            clean_files = working_state(repo)
            clean_index = (repo.git_dir / 'index').read_bytes()
            plan = repo.plan_stash_apply(entry, expected_head=head, restore_index=True)
            save = transaction._save

            def interrupted(root, receipt):
                if receipt['phase'] == 'committed':
                    raise OSError('interrupted apply')
                return save(root, receipt)

            with patch.object(transaction, '_save', side_effect=interrupted), self.assertRaises(CheckoutRecoveryRequired):
                repo.apply_stash(plan)
            path = repo.work_tree / 'file'
            path.write_bytes(b'unknown later edit\n')
            before = snapshot(repo)
            with self.assertRaises(CheckoutConflict):
                repo.recover_operation()
            self.assertEqual(snapshot(repo), before)
            path.write_bytes(b'working\n')
            self.assertTrue(repo.recover_operation().rolled_back)
            self.assertEqual(working_state(repo), clean_files)
            self.assertEqual((repo.git_dir / 'index').read_bytes(), clean_index)
            self.assertEqual(repo.list_stashes(), (entry,))

    def test_no_helpers_in_separate_worker(self):
        with TemporaryDirectory() as directory:
            repo, head = repository(Path(directory) / 'repo')
            (repo.work_tree / 'file').write_bytes(b'changed\n')
            worker = r'''
import os, socket, subprocess, sys
from gitdx import ObjectId, Repository

def forbidden(*args, **kwargs):
    raise AssertionError('unexpected helper')

assert os.environ['PATH'] == ''
subprocess.Popen = socket.socket = socket.create_connection = forbidden
root, value = sys.argv[1:]
repo = Repository.open(root)
head = ObjectId(value, repo.object_format)
identity = b'User <user@example.invalid> 1700000000 +0000'
repo.capture_stash(repo.plan_stash_capture(expected_head=head, identity=identity, message=b'save\n'))
entry, = repo.list_stashes()
repo.apply_stash(repo.plan_stash_apply(entry, expected_head=head, restore_index=True))
'''
            run = subprocess.run([sys.executable, '-I', '-c', worker, str(repo.work_tree), head.hex],
                                 env=dict(os.environ, PATH=''), capture_output=True, timeout=30)
            self.assertEqual(run.returncode, 0, run.stderr.decode(errors='replace'))
            self.assertEqual((repo.work_tree / 'file').read_bytes(), b'changed\n')

    def test_actual_process_exit_leaves_the_stash_and_ownership_locks(self):
        with TemporaryDirectory() as directory:
            repo, head = repository(Path(directory) / 'repo')
            (repo.work_tree / 'file').write_bytes(b'important edit\n')
            before = working_state(repo)
            worker = r'''
import os, sys
from gitdx import ObjectId, Repository
import gitdx.worktree_transaction as transaction

repo = Repository.open(sys.argv[1])
head = ObjectId(sys.argv[2], repo.object_format)
plan = repo.plan_stash_capture(expected_head=head, identity=b'User <user@example.invalid> 1700000000 +0000',
                               message=b'exit fixture\n')
transaction._install = lambda *args: os._exit(47)
repo.capture_stash(plan)
'''
            result = subprocess.run([sys.executable, '-I', '-c', worker, str(repo.work_tree), head.hex],
                                    capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 47, result.stderr.decode(errors='replace'))
            self.assertEqual(working_state(repo), before)
            stash = repo.refs.resolve('refs/stash').oid
            self.assertIn(stash.hex.encode(), (repo.git_dir / 'logs/refs/stash').read_bytes())
            with self.assertRaises(RefLocked):
                repo.recover_operation()
            owned_locks = ('index.lock', 'packed-refs.lock', 'HEAD.lock', 'refs/heads/main.lock',
                           'refs/stash.lock', 'logs/refs/stash.lock')
            self.assertEqual({path.relative_to(repo.git_dir).as_posix() for path in repo.git_dir.rglob('*.lock')},
                             set(owned_locks))
            for name in owned_locks:
                (repo.git_dir / name).unlink()
            self.assertTrue(repo.recover_operation().rolled_back)
            self.assertEqual(working_state(repo), before)
            self.assertEqual(repo.list_stashes(), ())


class NativeStashTests(unittest.TestCase):
    setUpClass = classmethod(oracle.GitOracleTests.setUpClass.__func__)

    def test_native_topology_and_both_apply_modes_in_both_formats(self):
        for object_format in ObjectFormat:
            for restore_index in (False, True):
                with self.subTest(format=object_format, restore_index=restore_index), TemporaryDirectory() as directory:
                    root = Path(directory)
                    repo, head = repository(root / 'gitdx', object_format)
                    native = root / 'native'
                    oracle.git(root, 'clone', '--no-local', str(repo.work_tree), str(native))
                    dirty(repo.work_tree, repo.add, repo.config.filemode)
                    dirty(native, lambda *names: oracle.git(native, 'add', '--', *names), repo.config.filemode)
                    stash = repo.capture_stash(capture_plan(repo, head)).oid
                    oracle.git(native, '-c', 'user.name=Oracle', '-c', 'user.email=oracle@example.invalid',
                               'stash', 'push', '-m', 'native fixture')
                    for revision in ('refs/stash^1', 'refs/stash^2^1', 'refs/stash^2^{tree}', 'refs/stash^{tree}'):
                        self.assertEqual(oracle.git(repo.work_tree, 'rev-parse', revision),
                                         oracle.git(native, 'rev-parse', revision))
                    oracle.git(repo.work_tree, 'fsck', '--strict', '--no-dangling')
                    self.assertEqual(oracle.git(repo.work_tree, 'stash', 'list', '--format=%H').strip(), stash.hex.encode())
                    native_repo = Repository.open(native)
                    entry, = repo.list_stashes()
                    native_entry, = native_repo.list_stashes()
                    self.assertEqual(repo.inspect_stash(entry).worktree_tree,
                                     native_repo.inspect_stash(native_entry).worktree_tree)
                    repo.apply_stash(repo.plan_stash_apply(entry, expected_head=head, restore_index=restore_index))
                    oracle.git(native, 'stash', 'apply', *(['--index'] if restore_index else []))
                    self.assertEqual(oracle.git(repo.work_tree, 'ls-files', '--stage'),
                                     oracle.git(native, 'ls-files', '--stage'))
                    self.assertEqual(native_working_state(repo), native_working_state(native_repo))
                    self.assertEqual(repo.list_stashes(), (entry,))
