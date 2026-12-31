from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

from gitdx import (InvalidObject, LocalTranslatedPeer, LocalTransport, MissingObject,
                   ObjectFormat, ObjectFormatMismatch, ObjectLimitExceeded, PushUpdate,
                   ReceiveLimits, RefChange, RefConflict, RefLocked, RefTransactionInterrupted,
                   Repository, TransferCancelled,
                   TranslatedPushRejected, TranslatedPushUncertain, UnsupportedFormat,
                   apply_migration, plan_translated_push, push_translated, reachable_objects,
                   verify_translated_push, write_pack)
from gitdx import ref_transaction
import gitdx.translated_push as transfer
from test_migration import fixture, snapshot
import test_objects as oracle


_BRANCH = 'refs/heads/main'
_TAG = 'refs/tags/v1'


def make_pair(root, source_format=ObjectFormat.SHA1):
    source, backup, migration = fixture(root, source_format, branches=2)
    apply_migration(migration)
    target = Repository.init(root / 'peer.git', bare=True, object_format=migration.target_format)
    peer = LocalTranslatedPeer(target.git_dir, source_format)
    return source, backup, migration, target, peer


class TranslatedPushTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        _, _, self.migration, self.target, self.peer = make_pair(self.root)
        self.plan = plan_translated_push(self.migration, self.peer, ref=_BRANCH)
        self.mapping_path = transfer._receipt_path(self.target, self.plan.mapping)

    def test_plan_is_read_only_and_refuses_unsupported_or_changed_peers(self):
        before = snapshot(self.target.git_dir)
        self.assertEqual(plan_translated_push(self.migration, self.peer, ref=_BRANCH), self.plan)
        self.assertEqual(snapshot(self.target.git_dir), before)
        class UnsupportedPeer(LocalTranslatedPeer):
            profile = 'gitdx-translated-push/2'

        for peer in (LocalTransport(self.target), UnsupportedPeer(self.target.git_dir, ObjectFormat.SHA1),
                     LocalTranslatedPeer(self.target.git_dir, ObjectFormat.SHA256),
                     LocalTranslatedPeer(self.migration.destination, ObjectFormat.SHA1)):
            with self.subTest(peer=peer), self.assertRaises(UnsupportedFormat):
                plan_translated_push(self.migration, peer, ref=_BRANCH)
        with self.assertRaises(RefConflict):
            plan_translated_push(self.migration, self.peer, ref='refs/heads/unselected')
        event = threading.Event()
        event.set()
        with self.assertRaises(TransferCancelled):
            push_translated(self.plan, self.peer, cancel=event)
        small = ReceiveLimits(transfer=replace(ReceiveLimits().transfer, max_wire_bytes=13))
        with self.assertRaises(ObjectLimitExceeded):
            push_translated(self.plan, self.peer, limits=small)
        self.assertEqual(snapshot(self.target.git_dir), before)
        self.target.git_dir.rename(self.root / 'previous-peer.git')
        Repository.init(self.target.git_dir, bare=True, object_format=self.target.object_format)
        with self.assertRaises(RefConflict):
            push_translated(self.plan, self.peer)
        self.assertEqual(snapshot(self.target.git_dir), before)

    def test_changed_migration_and_competing_peer_lock_preserve_receiver(self):
        before = snapshot(self.target.git_dir)
        with self.target.refs._lock(self.target.git_dir / 'translated-push'):
            with self.assertRaises(RefLocked):
                push_translated(self.plan, self.peer)
        migrated = Repository.open(self.migration.destination)
        other = migrated.refs.resolve('refs/heads/base-000').oid
        migrated.refs.update(_BRANCH, other, expected=self.plan.mapping.translated)
        with self.assertRaises(RefConflict):
            push_translated(self.plan, self.peer)
        self.assertEqual(snapshot(self.target.git_dir), before)

    def test_rejected_packs_retire_mapping_before_any_ref_publication(self):
        migrated = Repository.open(self.migration.destination)
        tag = migrated.refs.resolve(_TAG).oid
        with_extra_graph = write_pack(migrated.objects, (tag,)).pack
        for replacement in (b'corrupt pack', with_extra_graph):
            with self.subTest(payload=len(replacement)):
                class BadDelivery(LocalTranslatedPeer):
                    def _deliver(self, plan, pack, limits, control):
                        return super()._deliver(plan, replacement, limits, control)

                with self.assertRaises(TranslatedPushRejected):
                    push_translated(self.plan, BadDelivery(self.peer.path, self.peer.source_format))
                self.assertIsNone(self.target.refs.read(_BRANCH))
                self.assertFalse(self.mapping_path.exists())
                with self.assertRaises(MissingObject):
                    self.target.objects.read(self.plan.mapping.translated)
        self.assertEqual(push_translated(self.plan, self.peer), self.plan.mapping)

    def test_lost_acknowledgment_retries_with_one_durable_mapping(self):
        class LostAcknowledgment(LocalTranslatedPeer):
            def _deliver(self, plan, pack, limits, control):
                super()._deliver(plan, pack, limits, control)
                raise OSError('peer response interrupted')

        disconnected = LostAcknowledgment(self.peer.path, self.peer.source_format)
        with self.assertRaises(TranslatedPushUncertain):
            push_translated(self.plan, disconnected)
        state = snapshot(self.target.git_dir)
        reopened = LocalTranslatedPeer(self.peer.path, self.peer.source_format)
        self.assertEqual(verify_translated_push(self.plan, reopened), self.plan.mapping)
        with patch.object(transfer, 'receive', side_effect=AssertionError('already delivered')):
            self.assertEqual(push_translated(self.plan, reopened), self.plan.mapping)
        self.assertEqual(snapshot(self.target.git_dir), state)
        receipt = json.loads(self.mapping_path.read_text())['state']
        self.assertEqual(receipt['original'], self.plan.mapping.original.hex)
        self.assertEqual(receipt['translated'], self.plan.mapping.translated.hex)
        self.assertEqual(receipt['backup_receipt'], self.migration.snapshot_receipt)
        self.assertEqual(receipt['graph_sha256'], self.plan.mapping.graph_sha256)

    def test_verified_ref_survives_receipt_interruption_and_reconciles(self):
        save = transfer._save

        def interrupt(repo, path, plan, phase):
            if phase == 'complete':
                raise OSError('interrupted before completion receipt')
            return save(repo, path, plan, phase)

        with patch.object(transfer, '_save', interrupt), self.assertRaises(TranslatedPushUncertain):
            push_translated(self.plan, self.peer)
        self.assertEqual(self.target.refs.resolve(_BRANCH).oid, self.plan.mapping.translated)
        with self.assertRaises(TranslatedPushUncertain):
            verify_translated_push(self.plan, self.peer)
        with patch.object(transfer, 'receive', side_effect=AssertionError('already published')):
            self.assertEqual(push_translated(self.plan, self.peer), self.plan.mapping)
        self.assertEqual(verify_translated_push(self.plan, self.peer), self.plan.mapping)

    def test_unsubmitted_mapping_refuses_a_later_ref_even_at_the_exact_tip(self):
        with patch.object(transfer, 'receive', side_effect=OSError('disconnected before upload')):
            with self.assertRaises(TranslatedPushUncertain):
                push_translated(self.plan, self.peer)
        migrated = Repository.open(self.migration.destination)
        for _, raw in reachable_objects(migrated.objects, (self.plan.mapping.translated,)):
            self.target.objects.write(raw)
        self.target.refs.update(_BRANCH, self.plan.mapping.translated, expected=None)
        before = snapshot(self.target.git_dir)
        with self.assertRaises(RefConflict):
            push_translated(self.plan, self.peer)
        with self.assertRaises(TranslatedPushUncertain):
            verify_translated_push(self.plan, self.peer)
        self.assertEqual(snapshot(self.target.git_dir), before)

    def test_recovers_prepared_or_committed_ref_journal(self):
        for committed in (False, True):
            with self.subTest(committed=committed), TemporaryDirectory() as tmp:
                _, _, migration, target, peer = make_pair(Path(tmp).resolve())
                plan = plan_translated_push(migration, peer, ref=_BRANCH)
                save = ref_transaction._save

                def before_commit(path, journal):
                    if journal['phase'] == 'committed':
                        raise OSError('interrupted before commit marker')
                    return save(path, journal)

                fault = (patch.object(ref_transaction, '_retire', side_effect=OSError('interrupted after commit'))
                         if committed else patch.object(ref_transaction, '_save', before_commit))
                with fault, self.assertRaises(TranslatedPushUncertain):
                    push_translated(plan, peer)
                self.assertTrue((target.git_dir / ref_transaction.STATE_NAME).exists())
                with self.assertRaises(TranslatedPushUncertain):
                    verify_translated_push(plan, peer)
                self.assertEqual(push_translated(plan, peer), verify_translated_push(plan, peer))
                self.assertFalse((target.git_dir / ref_transaction.STATE_NAME).exists())

    def test_pending_mapping_does_not_recover_a_separate_ref_transaction(self):
        with patch.object(transfer, 'receive', side_effect=OSError('disconnected before upload')):
            with self.assertRaises(TranslatedPushUncertain):
                push_translated(self.plan, self.peer)
        migrated = Repository.open(self.migration.destination)
        for _, raw in reachable_objects(migrated.objects, (self.plan.mapping.translated,)):
            self.target.objects.write(raw)
        change = RefChange(_BRANCH, new=self.plan.mapping.translated, expected=None)
        with patch.object(ref_transaction, '_retire', side_effect=OSError('foreign interruption')):
            with self.assertRaises(RefTransactionInterrupted):
                self.target.refs.transaction((change,))
        before = snapshot(self.target.git_dir)
        with self.assertRaises(RefConflict):
            push_translated(self.plan, self.peer)
        self.assertEqual(snapshot(self.target.git_dir), before)

    def test_corrupt_mapping_keeps_existing_ref_and_receipt(self):
        push_translated(self.plan, self.peer)
        self.mapping_path.write_bytes(self.mapping_path.read_bytes() + b' ')
        before = snapshot(self.target.git_dir)
        with self.assertRaises(InvalidObject):
            verify_translated_push(self.plan, self.peer)
        with self.assertRaises(InvalidObject):
            push_translated(self.plan, self.peer)
        self.assertEqual(snapshot(self.target.git_dir), before)


class TranslatedPushNativeTests(unittest.TestCase):
    setUpClass = classmethod(oracle.GitOracleTests.setUpClass.__func__)

    def test_selected_peer_and_stock_git_matrix_in_both_directions(self):
        for source_format in ObjectFormat:
            with self.subTest(source_format=source_format), TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                source, backup, migration, target, peer = make_pair(root, source_format)
                before = tuple(snapshot(path) for path in (source.git_dir, backup.git_dir, migration.destination))
                native_peer = Repository.init(root / 'native.git', bare=True, object_format=target.object_format)
                old = source.refs.resolve(_BRANCH).oid
                with self.assertRaises(ObjectFormatMismatch):
                    source.push(LocalTransport(native_peer), (PushUpdate(_BRANCH, old, expected_old=None),))
                with self.assertRaises(subprocess.CalledProcessError) as refusal:
                    oracle.git(source.git_dir, 'push', str(native_peer.git_dir), _BRANCH)
                self.assertRegex(refusal.exception.stderr.lower(), rb'object[ -]format|hash algorithm')
                self.assertEqual(native_peer.refs.snapshot(), ())
                with patch.dict(os.environ, {'PATH': ''}), \
                        patch('subprocess.Popen', side_effect=AssertionError('unexpected runtime helper')), \
                        patch('socket.socket', side_effect=AssertionError('unexpected network use')):
                    for name in (_BRANCH, _TAG):
                        plan = plan_translated_push(migration, peer, ref=name)
                        self.assertEqual(push_translated(plan, peer), verify_translated_push(plan, peer))
                self.assertEqual(tuple(name for name, _ in target.refs.snapshot()), (_BRANCH, _TAG))
                oracle.git(target.git_dir, 'fsck', '--strict', '--no-dangling')
                self.assertEqual(oracle.git(target.git_dir, 'show', _BRANCH + ':file'), b'next\0\xff')
                oracle.git(migration.destination, 'push', str(native_peer.git_dir), _BRANCH, _TAG)
                self.assertEqual(native_peer.refs.snapshot(), target.refs.snapshot())
                self.assertEqual(tuple(snapshot(path) for path in (source.git_dir, backup.git_dir, migration.destination)),
                                 before)
