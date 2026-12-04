"""Single-commit reversal preserves later history and qualified replay recovery."""

from pathlib import Path
import tempfile
import unittest

from gitdx import CheckoutRecoveryRequired, Commit, ObjectFormat, Repository, UnsupportedFormat
import test_merge as merge_fixtures
from test_merge import IDENTITY, checkout, commit, snapshot
from test_cherry_pick import BASE, ReplayCases, fixture


class RevertTests(ReplayCases,unittest.TestCase):
    operation="revert"

    def test_replay_kinds_and_abort_plans_cannot_be_interchanged(self):
        for operation in ("cherry-pick","revert"):
            with self.subTest(operation=operation),tempfile.TemporaryDirectory() as temporary:
                repo,_,head,source=fixture(Path(temporary)/"repo",ObjectFormat.SHA256,
                    {b"f":BASE},{b"f":BASE.replace(b"one",b"OURS")},{b"f":BASE.replace(b"five",b"THEIRS")},operation)
                selected=operation.replace("-","_");other="revert" if operation=="cherry-pick" else "cherry_pick"
                plan=getattr(repo,"plan_"+selected)(source,expected_head=head)
                before=snapshot(repo)
                with self.assertRaises(TypeError):getattr(repo,"apply_"+other)(plan)
                self.assertEqual(snapshot(repo),before)
                getattr(repo,"apply_"+selected)(plan);abort=getattr(repo,"plan_abort_"+selected)()
                before=snapshot(repo)
                with self.assertRaises(TypeError):getattr(repo,"abort_"+other)(abort)
                with self.assertRaises(CheckoutRecoveryRequired):
                    getattr(repo,"finish_"+other)(author=IDENTITY,committer=IDENTITY,message=b"wrong kind",expected_head=head,expected_source=source,resolved=True)
                self.assertEqual(snapshot(repo),before)


class NativeRevertTests(unittest.TestCase):
    setUp=merge_fixtures.NativeMergeTests.setUp
    git=merge_fixtures.NativeMergeTests.git

    def test_native_tip_and_older_reverts_keep_later_changes_and_add_one_commit(self):
        for format in ObjectFormat:
            for later in (False,True):
                with self.subTest(format=format,later=later),tempfile.TemporaryDirectory() as temporary:
                    root=Path(temporary);repo=Repository.init(root/"repo",object_format=format)
                    base={b"f":b"old\n",b"binary":b"old\0\xff",b"removed":b"restore",b"mode":b"script"}
                    parent=commit(repo,base)
                    changed={b"f":b"new\n",b"binary":b"new\0\xfe",b"added":b"remove",b"mode":(b"script",0o100755)}
                    source=commit(repo,changed,(parent,),b"selected change\n")
                    head=commit(repo,{**changed,b"later":b"preserve later"},(source,),b"later change\n") if later else source
                    checkout(repo,head);repo.refs.update("refs/heads/selected",source,expected=None)
                    source_bytes=repo.objects.read(source)
                    self.git(root,"clone","--no-local",str(repo.work_tree),str(root/"native"));native=root/"native"
                    self.git(native,"revert","--no-commit",source.hex)
                    plan=repo.plan_revert(source,expected_head=head)
                    repo.apply_revert(plan)
                    self.assertEqual(self.git(repo.work_tree,"ls-files","--stage").stdout,self.git(native,"ls-files","--stage").stdout)
                    oid=repo.finish_revert(author=IDENTITY,committer=IDENTITY,message=b"reverse selected change\n",expected_head=head,expected_source=source,resolved=True)
                    selected=Commit.from_bytes(repo.objects.read(oid).data,format)
                    self.assertEqual(selected.parents,(head,));self.assertNotEqual(oid,parent)
                    self.assertEqual(selected.tree.hex,self.git(native,"write-tree").stdout.strip().decode())
                    self.assertEqual(repo.objects.read(source),source_bytes)
                    self.assertEqual(repo.refs.resolve("refs/heads/selected").oid,source)
                    if later:self.assertEqual((repo.work_tree/"later").read_bytes(),b"preserve later")
                    self.git(repo.work_tree,"fsck","--no-reflogs")
                    before=snapshot(repo)
                    with self.assertRaises(UnsupportedFormat):repo.plan_revert(source,expected_head=oid)
                    self.assertEqual(snapshot(repo),before)

    def test_native_reverse_text_binary_delete_and_type_conflict_stages(self):
        cases=(({b"f":b"selected"},{b"f":b"later"},{b"f":b"original"}),
               ({b"f":b"selected\0"},{b"f":b"later\0"},{b"f":b"original\0"}),
               ({b"f":b"selected"},{},{b"f":b"original"}),
               ({},{b"f":b"later"},{b"f":b"original"}),
               ({b"f":b"selected"},{b"f":(b"target",0o120000)},{b"f":b"original"}),
               ({},{b"p":b"file"},{b"p/q":b"child"}))
        for format in ObjectFormat:
            for base,ours,theirs in cases:
                with self.subTest(format=format,base=base,ours=ours,theirs=theirs),tempfile.TemporaryDirectory() as temporary:
                    root=Path(temporary);repo,_,head,source=fixture(root/"repo",format,base,ours,theirs,"revert")
                    self.git(root,"clone","--no-local",str(repo.work_tree),str(root/"native"));native=root/"native"
                    result=self.git(native,"-c","merge.directoryRenames=false","revert","--no-commit",source.hex,check=False)
                    self.assertEqual(result.returncode,1,result.stderr)
                    plan=repo.plan_revert(source,expected_head=head);self.assertTrue(plan.conflicts)
                    repo.apply_revert(plan)
                    stages=lambda output:sorted(line.split(b"\t",1)[0] for line in output.splitlines())
                    if plan.conflicts[0].kind=="type":
                        self.assertEqual(stages(self.git(repo.work_tree,"ls-files","-u").stdout),stages(self.git(native,"ls-files","-u").stdout))
                    elif b"p" not in ours:
                        self.assertEqual(self.git(repo.work_tree,"ls-files","-u").stdout,self.git(native,"ls-files","-u").stdout)
                    else:self.assertEqual({e.path for e in repo.index.read().entries},{b"p",b"p/q"})
                    repo.abort_revert(repo.plan_abort_revert())
                    self.assertEqual(repo.refs.resolve().oid,head)
