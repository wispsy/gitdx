"""Pure linear rebase plans, exact metadata policy and native tree topology."""

from dataclasses import replace
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from gitdx import (Blob, CheckoutConflict, CheckoutLimits, Commit, Header, IndexEntry,
                   InvalidObject, MergeLimits, ObjectFormat, ObjectLimitExceeded,
                   RebaseLimits, RebaseRefused, RebaseResolution, RefConflict,
                   Repository, UnsupportedFormat)
from gitdx.merge import _Overlay
import test_bare_merge as native_fixtures
from test_merge import IDENTITY, checkout, commit, snapshot

BASE=b"one\ntwo\nthree\nfour\nfive\n"
COMMITTER=b"Rebase Test <rebase@example.invalid> 1800000000 +0100"


def fixture(root, format=ObjectFormat.SHA256, *, conflict=False):
    repo=Repository.init(root,object_format=format)
    base=commit(repo,{b"f":BASE})
    onto=commit(repo,{b"f":BASE.replace(b"one",b"ONTO"),b"onto-only":b"keep\n"},(base,),b"destination\n")
    first=commit(repo,{b"f":BASE.replace(b"one" if conflict else b"five",b"SOURCE")},(base,),b"first\n")
    second=commit(repo,{b"f":BASE.replace(b"one" if conflict else b"five",b"SOURCE"),b"dir/new":b"new\0bytes\n"},(first,),b"second\n")
    checkout(repo,second)
    repo.refs.update("refs/heads/onto",onto,expected=None)
    return repo,base,onto,(first,second)


def plan(repo,upstream,onto,commits,**options):
    values=dict(commits=commits,source_ref="refs/heads/main",expected_source=commits[-1] if commits else repo.refs.resolve().oid,
        target_ref="refs/heads/rebased",committers=(COMMITTER,)*len(commits),
        author_policy="preserve",empty_policy="stop")
    values.update(options)
    return repo.plan_rebase(upstream,onto,**values)


def virtual(repo,selected):
    store=_Overlay(repo.objects)
    for raw in selected.objects:store.write(raw)
    return replace(repo,objects=store)


class RebasePlanTests(unittest.TestCase):
    def test_full_mapping_is_pure_and_preserves_source_metadata_and_checkout(self):
        for format in ObjectFormat:
            with self.subTest(format=format),tempfile.TemporaryDirectory() as tmp:
                repo,base,onto,commits=fixture(Path(tmp)/"repo",format)
                (repo.work_tree/"untracked").write_bytes(b"keep")
                before=snapshot(repo)
                with patch("subprocess.Popen",side_effect=AssertionError("runtime helper")):
                    selected=plan(repo,base,onto,commits)
                self.assertEqual(snapshot(repo),before)
                self.assertEqual(selected.state,"ready")
                self.assertEqual(tuple(old for old,_ in selected.mapping),commits)
                view=virtual(repo,selected);parent=onto
                for source,target in selected.mapping:
                    old=Commit.from_bytes(repo.objects.read(source).data,format)
                    new=Commit.from_bytes(view.objects.read(target).data,format)
                    self.assertEqual(new.parents,(parent,));self.assertEqual(new.message,old.message)
                    self.assertEqual(next(h.value for h in new.headers if h.name==b"author"),IDENTITY)
                    self.assertEqual(next(h.value for h in new.headers if h.name==b"committer"),COMMITTER)
                    parent=target
                self.assertEqual(repo.refs.resolve().oid,commits[-1])
                self.assertIsNone(repo.refs.read(selected.target_ref))

    def test_signature_headers_are_removed_only_from_new_commits(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo,base,onto,commits=fixture(Path(tmp)/"repo")
            old=Commit.from_bytes(repo.objects.read(commits[0]).data,repo.object_format)
            signed=repo.objects.write(Commit.create(old.tree,author=IDENTITY,committer=IDENTITY,
                parents=(base,),message=b"message\xff\n",extra_headers=(Header(b"encoding",b"ISO-8859-1"),
                Header(b"x-opaque",b"raw\xff\n continuation"),Header(b"gpgsig",b"signature\n bytes"),
                Header(b"gpgsig-sha256",b"other"),Header(b"mergetag",b"opaque"))).to_raw())
            checkout(repo,signed);before=repo.objects.read(signed)
            selected=plan(repo,base,onto,(signed,));new=virtual(repo,selected).objects.read(selected.target)
            result=Commit.from_bytes(new.data,repo.object_format)
            self.assertEqual(result.message,b"message\xff\n")
            self.assertEqual(tuple(h for h in result.headers if h.name.startswith((b"encoding",b"x-"))),
                (Header(b"encoding",b"ISO-8859-1"),Header(b"x-opaque",b"raw\xff\n continuation")))
            self.assertFalse(any(h.name in (b"gpgsig",b"gpgsig-sha256",b"mergetag") for h in result.headers))
            self.assertEqual(repo.objects.read(signed),before)

    def test_conflict_exposes_stages_and_leaves_later_mapping_pending(self):
        for format in ObjectFormat:
            with self.subTest(format=format),tempfile.TemporaryDirectory() as tmp:
                repo,base,onto,commits=fixture(Path(tmp)/"repo",format,conflict=True)
                selected=plan(repo,base,onto,commits)
                self.assertEqual(selected.state,"conflicted");self.assertIsNone(selected.target)
                self.assertEqual(selected.steps[0].parent,onto)
                self.assertEqual(selected.steps[0].conflicts[0].path,b"f")
                self.assertEqual(tuple(e.stage for e in selected.conflicts[0].stages),(1,2,3))
                self.assertIsNone(selected.steps[1].parent)
                resolved=repo.objects.write(Blob(b"chosen\n").to_raw())
                resolution=RebaseResolution(commits[0],(IndexEntry(b"f",resolved,0o100644),))
                completed=plan(repo,base,onto,commits,resolutions=(resolution,))
                self.assertEqual(completed.state,"ready")
                unrelated=RebaseResolution(commits[0],(IndexEntry(b"unrelated",resolved,0o100644),))
                with self.assertRaises(RebaseRefused):plan(repo,base,onto,commits,resolutions=(unrelated,))

    def test_sequence_policy_target_and_empty_refusals_preserve_storage(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo,base,onto,commits=fixture(Path(tmp)/"repo")
            merge=commit(repo,{b"f":b"merge"},(commits[-1],onto))
            empty=commit(repo,{b"f":BASE},(base,))
            cases=({"commits":()}, {"commits":commits[::-1]}, {"commits":(commits[-1],)},
                   {"commits":(merge,),"expected_source":merge}, {"upstream":commits[0]},
                   {"target_ref":"refs/heads/main"}, {"target_ref":"refs/heads/onto"},
                   {"author_policy":"reset"}, {"empty_policy":"drop"}, {"committers":()},
                   {"committers":(b"implicit",COMMITTER)})
            for changes in cases:
                with self.subTest(changes=changes):
                    values=dict(upstream=base,onto=onto,commits=commits);values.update(changes)
                    before=snapshot(repo)
                    with self.assertRaises((RebaseRefused,UnsupportedFormat,ObjectLimitExceeded,ValueError,InvalidObject,RefConflict)):
                        plan(repo,**values)
                    self.assertEqual(snapshot(repo),before)
            checkout(repo,empty)
            with self.assertRaises(RebaseRefused):plan(repo,base,onto,(empty,))
            checkout(repo,commits[-1])
            with self.assertRaises(RebaseRefused):plan(repo,base,commits[-1],commits)

    def test_aggregate_limits_refuse(self):
        for limits in (RebaseLimits(max_commits=1),RebaseLimits(max_objects=1),
                       RebaseLimits(merge=MergeLimits(max_text_work=1)),
                       RebaseLimits(merge=MergeLimits(checkout=CheckoutLimits(max_paths=1))),
                       RebaseLimits(merge=MergeLimits(checkout=CheckoutLimits(max_bytes=200)))):
            with self.subTest(limits=limits),tempfile.TemporaryDirectory() as tmp:
                repo,base,onto,commits=fixture(Path(tmp)/"repo");before=snapshot(repo)
                with self.assertRaises(ObjectLimitExceeded):plan(repo,base,onto,commits,limits=limits)
                self.assertEqual(snapshot(repo),before)

    def test_text_work_budget_is_shared_across_commits(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo,base,onto,commits=fixture(Path(tmp)/"repo")
            second=commit(repo,{b"f":BASE.replace(b"five",b"SOURCE").replace(b"four",b"NEXT")},(commits[0],))
            checkout(repo,second)
            with self.assertRaises(ObjectLimitExceeded):
                plan(repo,base,onto,(commits[0],second),limits=RebaseLimits(merge=MergeLimits(max_text_work=80)))

    def test_dirty_profile_and_foreign_operations_refuse(self):
        for mutation in ("worktree","index","foreign","replacement","attributes"):
            with self.subTest(mutation=mutation),tempfile.TemporaryDirectory() as tmp:
                repo,base,onto,commits=fixture(Path(tmp)/"repo")
                if mutation in ("worktree","index"):
                    (repo.work_tree/"f").write_bytes(b"dirty")
                    if mutation=="index":repo.add("f")
                elif mutation=="foreign":(repo.git_dir/"rebase-merge").mkdir()
                elif mutation=="replacement":repo.refs.update("refs/replace/"+base.hex,onto,expected=None)
                else:
                    (repo.git_dir/"info").mkdir(exist_ok=True)
                    (repo.git_dir/"info/attributes").write_bytes(b"* filter=external\n")
                before=snapshot(repo)
                with self.assertRaises((CheckoutConflict,UnsupportedFormat)):plan(repo,base,onto,commits)
                self.assertEqual(snapshot(repo),before)


class NativeRebasePlanTests(unittest.TestCase):
    setUp=native_fixtures.NativeBareMergeTests.setUp
    git=native_fixtures.NativeBareMergeTests.git

    def test_native_rebase_trees_authors_messages_and_single_parent_mapping(self):
        for format in ObjectFormat:
            with self.subTest(format=format),tempfile.TemporaryDirectory() as tmp:
                root=Path(tmp);repo,base,onto,commits=fixture(root/"source",format)
                native=root/"native"
                self.git(root,"clone","--no-local",str(repo.work_tree),str(native))
                self.git(native,"rebase","--onto",onto.hex,base.hex)
                targets=self.git(native,"rev-list","--reverse",onto.hex+"..HEAD").splitlines()
                selected=plan(repo,base,onto,commits);view=virtual(repo,selected)
                for (_,target),expected in zip(selected.mapping,targets,strict=True):
                    new=Commit.from_bytes(view.objects.read(target).data,format)
                    native_data=self.git(native,"cat-file","commit",expected.decode())
                    expected_commit=Commit.from_bytes(native_data,format)
                    self.assertEqual(new.tree,expected_commit.tree)
                    self.assertEqual(new.message,expected_commit.message)
                    self.assertEqual(tuple(h for h in new.headers if h.name==b"author"),
                                     tuple(h for h in expected_commit.headers if h.name==b"author"))


if __name__=="__main__":unittest.main()
