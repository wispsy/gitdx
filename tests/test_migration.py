from contextlib import nullcontext
import os
from pathlib import Path
from stat import S_IMODE
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from gitdx import (Commit, GraphTranslator, Header, ObjectFormat,
                   ObjectId, ObjectType, RefConflict, RefTransactionInterrupted,
                   Repository, Tag, Tree, TreeEntry, UnsupportedFormat,
                   apply_migration, backup_repository, plan_migration, verify_migration)
from gitdx.migration import _BATCH_SIZE
from gitdx import ref_transaction
from test_checkout_plan import commit_tree
from test_objects import IDENTITY, git
import test_objects as oracle


def snapshot(path):
    return {entry.relative_to(path): (S_IMODE(entry.stat().st_mode),
            entry.read_bytes() if entry.is_file() else None)
            for entry in path.rglob('*')}


def fixture(root, source_format=ObjectFormat.SHA1, *, branches=1):
    source = Repository.init(root / 'source.git', bare=True, object_format=source_format)
    first = commit_tree(source, {b'file': b'first\0\xff'})
    tip = commit_tree(source, {b'file': b'next\0\xff'}, parents=(first,))
    tag = source.objects.write(Tag.create(tip, target_type=ObjectType.COMMIT,
                                          name=b'v1', message=b'annotated\n').to_raw())
    refs = {'refs/heads/main': tip, 'refs/tags/v1': tag}
    for index in range(branches - 1):
        refs[f'refs/heads/base-{index:03}'] = first
    for name, oid in refs.items():
        source.refs.update(name, oid, expected=None)
    backup = backup_repository(source, root / 'backup.git', writer_guard=nullcontext())
    target_format = ObjectFormat.SHA256 if source_format == ObjectFormat.SHA1 else ObjectFormat.SHA1
    plan = plan_migration(backup.git_dir, root / 'target.git', object_format=target_format,
                          refs=refs, default_branch='main')
    return source, backup, plan


class MigrationTests(unittest.TestCase):
    def test_exact_selection_and_existing_destination_refuse_without_writes(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            _, backup, plan = fixture(root)
            self.assertFalse(plan.destination.exists())
            with self.assertRaises(RefConflict):
                plan_migration(backup.git_dir, plan.destination, object_format=plan.target_format,
                               refs={'refs/heads/main': ObjectId('1' * 40)}, default_branch='main')
            foreign = Repository.init(plan.destination, bare=True, object_format=plan.target_format)
            before = snapshot(foreign.git_dir)
            with self.assertRaises(FileNotFoundError):
                apply_migration(plan)
            self.assertEqual(snapshot(foreign.git_dir), before)

    def test_reuses_durable_batches_after_interruption(self):
        with TemporaryDirectory() as tmp:
            _, backup, plan = fixture(Path(tmp).resolve(), branches=_BATCH_SIZE)
            before = snapshot(backup.git_dir)
            translate = GraphTranslator.translate
            calls = []

            def interrupt(translator, roots, **kwargs):
                calls.append(roots)
                if len(calls) == 2:
                    raise RuntimeError('second batch interrupted')
                return translate(translator, roots, **kwargs)

            with patch.object(GraphTranslator, 'translate', interrupt), self.assertRaisesRegex(RuntimeError, 'second batch'):
                apply_migration(plan)
            self.assertEqual(Repository.open(plan.destination).refs.snapshot(), ())
            self.assertEqual(snapshot(backup.git_dir), before)
            expected = calls.pop()
            with patch.object(GraphTranslator, 'translate', interrupt):
                calls.clear()
                result = apply_migration(plan)
            self.assertEqual(calls, [expected])
            self.assertEqual(verify_migration(plan), result)
            self.assertEqual(snapshot(backup.git_dir), before)

    def test_recovers_prepared_and_committed_publication(self):
        for committed in (False, True):
            with self.subTest(committed=committed), TemporaryDirectory() as tmp:
                _, backup, plan = fixture(Path(tmp).resolve())
                before = snapshot(backup.git_dir)
                if committed:
                    fault = patch.object(ref_transaction, '_retire', side_effect=OSError('interrupted'))
                else:
                    save = ref_transaction._save

                    def before_commit(path, journal):
                        if journal['phase'] == 'committed':
                            raise OSError('interrupted')
                        return save(path, journal)

                    fault = patch.object(ref_transaction, '_save', before_commit)
                with fault, self.assertRaises(RefTransactionInterrupted):
                    apply_migration(plan)
                with self.assertRaises(RefConflict):
                    verify_migration(plan)
                self.assertEqual(apply_migration(plan), verify_migration(plan))
                self.assertEqual(snapshot(backup.git_dir), before)

    def test_signed_history_and_gitlinks_refuse_before_reserving_destination(self):
        for is_signed in (False, True):
            with self.subTest(signed=is_signed), TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                source = Repository.init(root / 'source.git', bare=True)
                entries = () if is_signed else (TreeEntry(0o160000, b'submodule', ObjectId('1' * 40)),)
                tree = source.objects.write(Tree(entries).to_raw())
                headers = (Header(b'gpgsig', b'signature'),) if is_signed else ()
                tip = source.objects.write(Commit.create(tree, author=IDENTITY, committer=IDENTITY,
                    message=b'fixture\n', extra_headers=headers).to_raw())
                source.refs.update('refs/heads/main', tip, expected=None)
                backup = backup_repository(source, root / 'backup.git', writer_guard=nullcontext())
                before = snapshot(backup.git_dir)
                with self.assertRaises(UnsupportedFormat):
                    plan_migration(backup.git_dir, root / 'target.git', object_format=ObjectFormat.SHA256,
                                   refs={'refs/heads/main': tip}, default_branch='main')
                self.assertFalse((root / 'target.git').exists())
                self.assertEqual(snapshot(backup.git_dir), before)

    def test_changed_receipt_and_extra_refs_refuse(self):
        with TemporaryDirectory() as tmp:
            _, backup, plan = fixture(Path(tmp).resolve())
            apply_migration(plan)
            target = Repository.open(plan.destination)
            tip = target.refs.resolve('refs/heads/main').oid
            target.refs.update('refs/heads/foreign', tip, expected=None)
            before = snapshot(plan.destination)
            with self.assertRaises(RefConflict):
                verify_migration(plan)
            self.assertEqual(snapshot(plan.destination), before)
            receipt = backup.git_dir / 'backup.json'
            receipt.write_bytes(receipt.read_bytes() + b' ')
            with self.assertRaises(RefConflict):
                apply_migration(plan)
            self.assertEqual(snapshot(plan.destination), before)


class MigrationNativeTests(unittest.TestCase):
    setUpClass = classmethod(oracle.GitOracleTests.setUpClass.__func__)

    def test_independent_native_graph_both_directions(self):
        for source_format in ObjectFormat:
            with self.subTest(format=source_format), TemporaryDirectory() as tmp:
                source, backup, plan = fixture(Path(tmp).resolve(), source_format, branches=2)
                before = snapshot(source.git_dir), snapshot(backup.git_dir)
                worker = '''
import os, socket, subprocess, sys
from gitdx import ObjectFormat, ObjectId, apply_migration, plan_migration

def forbidden(*args, **kwargs):
    raise AssertionError('unexpected runtime helper')

assert os.environ['PATH'] == ''
subprocess.Popen = socket.socket = socket.create_connection = forbidden
source, target, source_format, target_format, *refs = sys.argv[1:]
roots = {name: ObjectId(oid, ObjectFormat(source_format))
         for name, oid in (ref.split('=', 1) for ref in refs)}
apply_migration(plan_migration(source, target, object_format=target_format,
                               refs=roots, default_branch='main'))
'''
                run = subprocess.run([sys.executable, '-I', '-c', worker, str(plan.snapshot),
                                      str(plan.destination), source_format.value, plan.target_format.value,
                                      *(f'{name}={oid.hex}' for name, oid in plan.refs)],
                                     env=dict(os.environ, PATH=''), capture_output=True, timeout=30)
                self.assertEqual(run.returncode, 0, run.stderr.decode(errors='replace'))
                result = verify_migration(plan)
                self.assertEqual(apply_migration(plan), result)
                self.assertEqual(git(plan.destination, 'show', 'refs/heads/main:file'), b'next\0\xff')
                git(plan.destination, 'fsck', '--strict', '--no-dangling')
                target = Repository.open(plan.destination)
                reverse = Repository.init(Path(tmp).resolve() / 'reverse.git', bare=True, object_format=source_format)
                self.assertEqual(GraphTranslator(target, reverse).translate(new for _, _, new in result.refs).roots,
                                 tuple(old for _, old, _ in result.refs))
                self.assertEqual((snapshot(source.git_dir), snapshot(backup.git_dir)), before)
