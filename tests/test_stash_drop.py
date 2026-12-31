"""Exact native stash drop and journal preservation tests."""

from hashlib import sha256
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from gitdx import (CheckoutRecoveryRequired, ObjectFormat, RefConflict, Repository,
                   UnsupportedFormat, capability_report)
import gitdx.worktree_transaction as transaction
from test_merge import snapshot
from test_stash import capture_plan, repository, working_state
import test_objects as oracle


def save(repo, head, text, message=b'save\n'):
    (repo.work_tree / 'file').write_bytes(text)
    return repo.capture_stash(capture_plan(repo, head, message)).oid


class StashDropTests(unittest.TestCase):
    def test_drop_exact_duplicate_preserves_dirty_files_and_index(self):
        with TemporaryDirectory() as directory:
            repo, head = repository(Path(directory) / 'repo')
            oid = save(repo, head, b'changed\n')
            self.assertEqual(save(repo, head, b'changed\n'), oid)
            newest, oldest = repo.list_stashes()
            self.assertEqual(newest.oid, oldest.oid)
            self.assertNotEqual(newest.position, oldest.position)
            (repo.work_tree / 'file').write_bytes(b'later staged\n')
            repo.add('file')
            (repo.work_tree / 'file').write_bytes(b'later working\n')
            (repo.work_tree / 'untracked').write_bytes(b'untracked')
            before = snapshot(repo)
            plan = repo.plan_stash_drop(oldest, expected_head=head)
            self.assertEqual(plan.replacement_tip, newest.oid)
            self.assertEqual(snapshot(repo), before)
            repo.drop_stash(plan)
            after = snapshot(repo)
            self.assertEqual({name for name in before if after.get(name) != before[name]}, {'.git/logs/refs/stash'})
            with self.assertRaises(RefConflict):
                repo.drop_stash(plan)
            remaining, = repo.list_stashes()
            self.assertEqual(remaining.oid, newest.oid)
            result = repo.drop_stash(repo.plan_stash_drop(remaining, expected_head=head))
            self.assertEqual((result.oid, result.head), (oid, head))
            self.assertEqual(repo.list_stashes(), ())
            self.assertIsNone(repo.refs.read('refs/stash'))
            self.assertFalse((repo.git_dir / 'logs/refs/stash').exists())
            self.assertEqual(snapshot(repo), {name: value for name, value in before.items()
                if name not in {'.git/logs/refs/stash', '.git/refs/stash'}})

    def test_drop_recovers_partial_log_publication_and_committed_retirement(self):
        for committed in (False, True):
            with self.subTest(committed=committed), TemporaryDirectory() as directory:
                repo, head = repository(Path(directory) / 'repo', ObjectFormat.SHA256)
                first = save(repo, head, b'first\n')
                second = save(repo, head, b'second\n')
                plan = repo.plan_stash_drop(repo.list_stashes()[0], expected_head=head)
                before = snapshot(repo)
                put = transaction._put

                def interrupt(repo, name, data):
                    if name == 'refs/stash':
                        self.assertNotIn(second.hex.encode(), (repo.git_dir / 'logs/refs/stash').read_bytes())
                        raise OSError('interrupted between reflog and ref publication')
                    return put(repo, name, data)

                hook = ('_finalize', OSError('interrupted retirement')) if committed else ('_put', interrupt)
                with patch.object(transaction, hook[0], side_effect=hook[1]), self.assertRaises(CheckoutRecoveryRequired):
                    repo.drop_stash(plan)
                recovered = Repository.open(repo.work_tree).recover_operation()
                self.assertEqual(recovered.rolled_back, not committed)
                self.assertEqual(repo.refs.resolve('refs/stash').oid, first if committed else second)
                self.assertEqual(tuple(entry.oid for entry in repo.list_stashes()), (first,) if committed else (second, first))
                if not committed:
                    self.assertEqual(snapshot(repo), before)

    def test_corrupt_stash_journal_cannot_redirect_metadata(self):
        with TemporaryDirectory() as directory:
            repo, head = repository(Path(directory) / 'repo')
            save(repo, head, b'edit\n')
            plan = repo.plan_stash_drop(repo.list_stashes()[0], expected_head=head)
            with patch.object(transaction, '_write_changes', side_effect=OSError('retained journal')):
                with self.assertRaises(CheckoutRecoveryRequired):
                    repo.drop_stash(plan)
            state = repo.git_dir / 'operation-state'
            record_path = state / 'operation'
            record = json.loads(record_path.read_bytes())
            record['git'][0]['name'] = 'config'
            raw = json.dumps(record, sort_keys=True, separators=(',', ':')).encode('ascii')
            record_path.write_bytes(raw)
            receipt_path = state / 'receipt.json'
            receipt = json.loads(receipt_path.read_bytes())
            receipt['operation']['size'] = len(raw)
            receipt['operation']['sha256'] = sha256(raw).hexdigest()
            receipt_path.write_text(json.dumps(receipt))
            before = snapshot(repo)
            with self.assertRaises(CheckoutRecoveryRequired):
                repo.recover_operation()
            self.assertEqual(snapshot(repo), before)

    def test_local_stash_capability_stays_experimental(self):
        caps = {item['id']: item for item in capability_report()['capabilities']}
        self.assertEqual(caps['worktree.stash-tracked']['state'], 'experimental')


class NativeStashDropTests(unittest.TestCase):
    setUpClass = classmethod(oracle.GitOracleTests.setUpClass.__func__)

    def test_drop_matches_native_reflog_rewriting_in_both_formats(self):
        for object_format in ObjectFormat:
            with self.subTest(format=object_format), TemporaryDirectory() as directory:
                root = Path(directory)
                repo, head = repository(root / 'repo', object_format)
                for text in (b'first\n', b'second\n', b'third\n', b'fourth\n'):
                    save(repo, head, text, message=text)
                native = root / 'native'
                shutil.copytree(repo.work_tree, native)
                worktree = working_state(repo)
                index = (repo.git_dir / 'index').read_bytes()
                for position in (1, 2, 0, 0):
                    entry = repo.list_stashes()[position]
                    repo.drop_stash(repo.plan_stash_drop(entry, expected_head=head))
                    oracle.git(native, 'stash', 'drop', '--quiet', f'stash@{{{position}}}')
                    self.assertEqual(oracle.git(repo.work_tree, 'stash', 'list', '--format=%H'),
                                     oracle.git(native, 'stash', 'list', '--format=%H'))
                    for name in ('refs/stash', 'logs/refs/stash'):
                        ours, expected = repo.git_dir / name, native / '.git' / name
                        self.assertEqual(ours.exists(), expected.exists())
                        if ours.exists():
                            self.assertEqual(ours.read_bytes(), expected.read_bytes())
                    self.assertEqual(working_state(repo), worktree)
                    self.assertEqual((repo.git_dir / 'index').read_bytes(), index)

    def test_native_untracked_stash_is_refused_without_changes(self):
        with TemporaryDirectory() as directory:
            repo, head = repository(Path(directory) / 'repo')
            (repo.work_tree / 'file').write_bytes(b'modified\n')
            (repo.work_tree / 'untracked').write_bytes(b'important!')
            oracle.git(repo.work_tree, '-c', 'user.name=Oracle', '-c', 'user.email=oracle@example.invalid',
                       'stash', 'push', '-u', '-m', 'untracked fixture')
            entry, = repo.list_stashes()
            before = snapshot(repo)
            for action in (lambda: repo.inspect_stash(entry),
                           lambda: repo.plan_stash_apply(entry, expected_head=head, restore_index=True),
                           lambda: repo.plan_stash_drop(entry, expected_head=head)):
                with self.assertRaises(UnsupportedFormat):
                    action()
            self.assertEqual(snapshot(repo), before)
