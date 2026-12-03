"""Reviewed-tip locking, verified receive and truthful merge recovery outcomes."""

from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from gitdx import (Commit, IngestionProfile, MergeMethod, MergeRefused, ObjectFormat,
                   ReceiveInterrupted, ReceivePolicy, ReceiveRejected, ReceiveState, RefConflict, RefGuard,
                   RefLocked, RefRecoveryRequired, RefTransactionState, UnsupportedFormat)
from gitdx.refs import FilesRefStore
import gitdx.ref_transaction as transactions
import test_bare_merge as fixtures
from test_merge import commit


def publish(repo, prepared, **options):
    return repo.publish_bare_merge(prepared, base_ref="refs/heads/main", head_ref="refs/heads/feature",
        policy=options.pop("policy", ReceivePolicy()), **options)


class BareMergePublicationTests(unittest.TestCase):
    def test_all_policies_publish_expected_targets_and_preserve_source_bytes(self):
        for format in ObjectFormat:
            for divergent in (False, True):
                for method in MergeMethod:
                    if divergent and method is MergeMethod.FF_ONLY:continue
                    with self.subTest(format=format, divergent=divergent, method=method), tempfile.TemporaryDirectory() as temporary:
                        repo, _, base, head = fixtures.fixture(Path(temporary) / "repo.git", format, divergent=divergent)
                        prepared = fixtures.prepare(repo, repo.plan_bare_merge(base, head, method=method))
                        source = (repo.git_dir / "refs/heads/feature").read_bytes()
                        result = publish(repo, prepared)
                        self.assertTrue(result.complete)
                        self.assertEqual(len(result.outcomes), 1)
                        self.assertEqual(result.ref_transaction.changes[0].name, "refs/heads/main")
                        self.assertEqual(len(result.ref_transaction.changes), 1)
                        self.assertEqual(repo.refs.read("refs/heads/main").oid, prepared.target)
                        self.assertEqual((repo.git_dir / "refs/heads/feature").read_bytes(), source)
                        self.assertEqual(repo.refs.read("refs/heads/feature").oid, head)

    def test_stale_reviewed_tips_refuse_before_receive(self):
        for branch in ("main", "feature"):
            with self.subTest(branch=branch), tempfile.TemporaryDirectory() as temporary:
                repo, _, base, head = fixtures.fixture(Path(temporary) / "repo.git", ObjectFormat.SHA256)
                prepared = fixtures.prepare(repo, repo.plan_bare_merge(base, head, method=MergeMethod.SQUASH))
                previous = base if branch == "main" else head
                newer = commit(repo, {b"new": b"changed"}, (previous,))
                repo.refs.update("refs/heads/" + branch, newer, expected=previous)
                before = fixtures.snapshot(repo)
                with self.assertRaises(RefConflict):publish(repo, prepared)
                self.assertEqual(fixtures.snapshot(repo), before)

    def test_race_before_locks_is_rejected_and_during_locks_cannot_move_source(self):
        for branch in ("main", "feature"):
            with self.subTest(branch=branch), tempfile.TemporaryDirectory() as temporary:
                repo, _, base, head = fixtures.fixture(Path(temporary) / "repo.git", ObjectFormat.SHA256)
                prepared = fixtures.prepare(repo, repo.plan_bare_merge(base, head, method=MergeMethod.SQUASH))
                old = base if branch == "main" else head
                newer = commit(repo, {b"new": b"changed"}, (old,))
                @contextmanager
                def race(view, commands):
                    repo.refs.update("refs/heads/" + branch, newer, expected=old)
                    yield
                result = publish(repo, prepared, policy=ReceivePolicy(publication_guard=race))
                self.assertEqual(result.outcomes[0].state, ReceiveState.REJECTED)
                self.assertEqual(repo.refs.read("refs/heads/main").oid, newer if branch == "main" else base)
        with tempfile.TemporaryDirectory() as temporary:
            repo, _, base, head = fixtures.fixture(Path(temporary) / "repo.git", ObjectFormat.SHA256)
            prepared = fixtures.prepare(repo, repo.plan_bare_merge(base, head, method=MergeMethod.SQUASH))
            checked = []
            def policy(view, command):
                if (repo.git_dir / "packed-refs.lock").exists():
                    self.assertTrue((repo.git_dir / "refs/heads/main.lock").exists())
                    self.assertTrue((repo.git_dir / "refs/heads/feature.lock").exists())
                    with self.assertRaises((RefLocked, RefRecoveryRequired)):
                        repo.refs.update("refs/heads/feature", head, expected=head)
                    checked.append(True)
            self.assertTrue(publish(repo, prepared, policy=ReceivePolicy(ref_check=policy)).complete)
            self.assertTrue(checked)

    def test_policy_rejections_and_untrusted_sha1_do_not_publish(self):
        for policy in (ReceivePolicy(object_check=lambda oid, raw: False),
                       ReceivePolicy(ref_check=lambda view, command: b"review required"),
                       ReceivePolicy(ingestion=IngestionProfile.UNTRUSTED)):
            with self.subTest(policy=policy), tempfile.TemporaryDirectory() as temporary:
                repo, _, base, head = fixtures.fixture(Path(temporary) / "repo.git", ObjectFormat.SHA1)
                prepared = fixtures.prepare(repo, repo.plan_bare_merge(base, head, method=MergeMethod.SQUASH))
                try:result = publish(repo, prepared, policy=policy)
                except (ReceiveRejected, UnsupportedFormat):pass
                else:self.assertFalse(result.complete)
                self.assertEqual(repo.refs.read("refs/heads/main").oid, base)
                self.assertEqual(repo.refs.read("refs/heads/feature").oid, head)

    def test_altered_preparation_and_already_integrated_head_are_refused(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo, _, base, head = fixtures.fixture(Path(temporary) / "repo.git", ObjectFormat.SHA256)
            plan = repo.plan_bare_merge(base, head, method=MergeMethod.SQUASH)
            prepared = fixtures.prepare(repo, plan)
            wrong = commit(repo, {b"wrong": b"content"}, (base, head))
            forged = replace(prepared, target=wrong, bundle=repo.pack((wrong,)))
            before = fixtures.snapshot(repo)
            with self.assertRaises(MergeRefused):publish(repo, forged)
            with self.assertRaises(ValueError):
                repo.publish_bare_merge(prepared, base_ref="refs/heads/main", head_ref="refs/heads/main", policy=ReceivePolicy())
            self.assertEqual(fixtures.snapshot(repo), before)
            integrated = fixtures.prepare(repo, repo.plan_bare_merge(base, base))
            with self.assertRaises(MergeRefused):publish(repo, integrated)

    def test_interrupted_publication_rolls_back_or_finalizes_without_touching_source(self):
        for committed in (False, True):
            with self.subTest(committed=committed), tempfile.TemporaryDirectory() as temporary:
                repo, _, base, head = fixtures.fixture(Path(temporary) / "repo.git", ObjectFormat.SHA256)
                prepared = fixtures.prepare(repo, repo.plan_bare_merge(base, head, method=MergeMethod.SQUASH))
                source = (repo.git_dir / "refs/heads/feature").read_bytes()
                original_put, original_save = transactions._put, transactions._save
                def fail_put(store, name, data):
                    original_put(store, name, data)
                    if name == "refs/heads/main":raise OSError("interrupted after destination write")
                def fail_save(path, journal):
                    original_save(path, journal)
                    if journal["phase"] == "committed":raise OSError("interrupted after commit marker")
                with patch.object(transactions, "_save" if committed else "_put", fail_save if committed else fail_put):
                    with self.assertRaises(ReceiveInterrupted) as caught:publish(repo, prepared)
                self.assertEqual(caught.exception.result.outcomes[0].state,
                    ReceiveState.ACCEPTED if committed else ReceiveState.UNKNOWN)
                receipt = repo.recover_receive()
                self.assertEqual(receipt.state, RefTransactionState.COMMITTED if committed else RefTransactionState.ROLLED_BACK)
                self.assertEqual(repo.refs.read("refs/heads/main").oid, prepared.target if committed else base)
                self.assertEqual((repo.git_dir / "refs/heads/feature").read_bytes(), source)

    def test_readonly_guards_validate_before_writes_and_do_not_enter_journal_changes(self):
        from gitdx import RefChange, InvalidRef
        with tempfile.TemporaryDirectory() as temporary:
            repo, _, base, head = fixtures.fixture(Path(temporary) / "repo.git", ObjectFormat.SHA256)
            change = RefChange("refs/heads/main", head, base)
            before = fixtures.snapshot(repo)
            with self.assertRaises(RefConflict):repo.refs.transaction((change,), guards=(RefGuard("refs/heads/feature", base),))
            self.assertEqual(fixtures.snapshot(repo), before)
            for guards in ((RefGuard("refs/heads/main", base),), (RefGuard("refs/heads/FEATURE", head),),
                           (RefGuard("refs/heads/feature", head),) * 257):
                with self.assertRaises((InvalidRef, ValueError)):repo.refs.transaction((change,), guards=guards)
            result = repo.refs.transaction((change,), guards=(RefGuard("refs/heads/feature", head),))
            self.assertEqual(result.changes, (change,))
            self.assertEqual(repo.refs.read("refs/heads/feature").oid, head)


class NativeBarePublicationTests(unittest.TestCase):
    def test_published_graphs_pass_native_fsck_with_packed_source_refs(self):
        oracle = fixtures.NativeBareMergeTests()
        oracle.setUp()
        for format in ObjectFormat:
            for method in (MergeMethod.GIT_DEFAULT, MergeMethod.NO_FF, MergeMethod.SQUASH):
                with self.subTest(format=format, method=method), tempfile.TemporaryDirectory() as temporary:
                    repo, _, base, head = fixtures.fixture(Path(temporary) / "repo.git", format)
                    oracle.git(repo.git_dir, "pack-refs", "--all", "--prune")
                    self.assertFalse((repo.git_dir / "refs/heads/feature").exists())
                    prepared = fixtures.prepare(repo, repo.plan_bare_merge(base, head, method=method))
                    self.assertTrue(publish(repo, prepared).complete)
                    self.assertFalse((repo.git_dir / "refs/heads/feature").exists())
                    self.assertEqual(repo.refs.read("refs/heads/feature").oid, head)
                    oracle.git(repo.git_dir, "fsck", "--strict", "--no-reflogs")


if __name__ == "__main__":unittest.main()
