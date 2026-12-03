"""Pure single-commit replay, native conflict stages and guarded completion."""

from dataclasses import replace
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from gitdx import (CheckoutConflict, CheckoutLimits, CheckoutRecoveryRequired,
                   Commit, Header, Index, MergeLimits, ObjectFormat, ObjectLimitExceeded,
                   RefConflict, RefLocked, Repository, UnsupportedFormat)
from gitdx.history import HistoryLimits
import gitdx.worktree_transaction as transaction
from test_merge import IDENTITY, checkout, commit, snapshot
import test_merge as merge_fixtures

BASE=b"one\ntwo\nthree\nfour\nfive\n"


def fixture(root, format, base, ours, theirs, operation="cherry-pick"):
    repo=Repository.init(root,object_format=format)
    if os.name=="nt":
        with (repo.git_dir/"config").open("ab") as stream:stream.write(b"\n[core]\n symlinks = false\n")
    parent=commit(repo,base if operation=="cherry-pick" else theirs)
    source=commit(repo,theirs if operation=="cherry-pick" else base,(parent,),b"source\n")
    head=commit(repo,ours,(parent if operation=="cherry-pick" else source,),b"destination\n")
    checkout(repo,head);repo.refs.update("refs/heads/source",source,expected=None)
    return repo,parent,head,source


class ReplayCases:
    operation="cherry-pick"

    def setup_repo(self,root,format=ObjectFormat.SHA256,base=None,ours=None,theirs=None):
        return fixture(root,format,base or {b"f":BASE},ours or {b"f":BASE.replace(b"one",b"OURS")},
                       theirs or {b"f":BASE.replace(b"five",b"THEIRS")},self.operation)

    def method(self,repo,verb):return getattr(repo,verb+"_"+self.operation.replace("-","_"))

    def plan(self,repo,source,head,**options):return self.method(repo,"plan")(source,expected_head=head,**options)

    def finish(self,repo,head,source,**options):
        return self.method(repo,"finish")(author=IDENTITY,committer=IDENTITY,message=b"replayed\n",
            expected_head=head,expected_source=source,resolved=True,**options)

    def test_plan_is_pure_and_finish_creates_one_parent_preserving_source_and_untracked_data(self):
        for format in ObjectFormat:
            with self.subTest(format=format),tempfile.TemporaryDirectory() as temporary:
                repo,parent,head,source=self.setup_repo(Path(temporary)/"repo",format)
                (repo.work_tree/"untracked").write_bytes(b"keep me")
                before=snapshot(repo)
                with patch("subprocess.Popen",side_effect=AssertionError("external helper")):
                    plan=self.plan(repo,"source",head)
                    self.assertEqual(snapshot(repo),before)
                    self.assertEqual((plan.source,plan.parent),(source,parent));self.assertFalse(plan.conflicts)
                    result=self.method(repo,"apply")(plan)
                    self.assertEqual(result.state,"ready");self.assertEqual(repo.refs.resolve().oid,head)
                    with self.assertRaises(CheckoutConflict):
                        self.method(repo,"finish")(author=IDENTITY,committer=IDENTITY,message=b"replayed",expected_head=head,expected_source=source)
                    oid=self.finish(repo,head,source)
                selected=Commit.from_bytes(repo.objects.read(oid).data,format)
                self.assertEqual(selected.parents,(head,));self.assertEqual(next(h.value for h in selected.headers if h.name==b"author"),IDENTITY)
                self.assertEqual(selected.message,b"replayed\n");self.assertEqual(repo.refs.resolve("refs/heads/source").oid,source)
                self.assertEqual((repo.work_tree/"f").read_bytes(),BASE.replace(b"one",b"OURS").replace(b"five",b"THEIRS"))
                self.assertEqual((repo.work_tree/"untracked").read_bytes(),b"keep me")
                self.assertFalse((repo.git_dir/"replay-state").exists())
                self.assertEqual(repo.refs.resolve().oid,oid)

    def test_conflicts_need_stage_zero_and_matching_explicit_heads(self):
        for format in ObjectFormat:
            with self.subTest(format=format),tempfile.TemporaryDirectory() as temporary:
                repo,_,head,source=self.setup_repo(Path(temporary)/"repo",format,theirs={b"f":BASE.replace(b"one",b"THEIRS")})
                plan=self.plan(repo,source,head);self.assertEqual(plan.conflicts[0].kind,"content")
                self.method(repo,"apply")(plan)
                self.assertEqual({e.stage for e in repo.index.read().entries},{1,2,3})
                label=b"CHERRY_PICK_HEAD" if self.operation=="cherry-pick" else b"REVERT_HEAD"
                self.assertIn(b">>>>>>> "+label+b"\n",(repo.work_tree/"f").read_bytes())
                with self.assertRaises(RefConflict):self.finish(repo,source,source)
                with self.assertRaises(CheckoutConflict):self.finish(repo,head,source)
                (repo.work_tree/"f").write_bytes(b"resolved\n");repo.add("f")
                oid=self.finish(repo,head,source)
                self.assertEqual(Commit.from_bytes(repo.objects.read(oid).data,format).parents,(head,))

    def test_abort_requires_reviewed_discard_and_preserves_unaffected_edits(self):
        with tempfile.TemporaryDirectory() as temporary:
            shared={b"f":BASE,b"keep":b"keep"}
            repo,_,head,source=self.setup_repo(Path(temporary)/"repo",base=shared,
                ours={**shared,b"f":b"ours"},theirs={**shared,b"f":b"theirs"})
            (repo.git_dir/"ORIG_HEAD").write_bytes(b"previous origin\n")
            self.method(repo,"apply")(self.plan(repo,source,head))
            (repo.work_tree/"f").write_bytes(b"manual");repo.add("f")
            (repo.work_tree/"keep").write_bytes(b"unaffected edit")
            with self.assertRaises(CheckoutConflict):self.method(repo,"plan_abort")()
            repo.add("keep")
            with self.assertRaises(CheckoutConflict):self.method(repo,"plan_abort")(discard_tracked=True)
            # Restore just the unrelated staged entry without discarding its worktree edit.
            with repo.index.transaction() as index:
                original=next(e for e in Index.from_bytes((repo.git_dir/"replay-state/index-after").read_bytes(),repo.object_format).entries if e.path==b"keep")
                index.replace(original if e.path==b"keep" else e for e in index.index.entries);index.commit()
            plan=self.method(repo,"plan_abort")(discard_tracked=True)
            before=snapshot(repo);self.assertEqual(plan.operation,self.operation+"-abort");self.assertEqual(snapshot(repo),before)
            self.method(repo,"abort")(plan)
            self.assertEqual((repo.work_tree/"f").read_bytes(),b"ours")
            self.assertEqual((repo.work_tree/"keep").read_bytes(),b"unaffected edit")
            self.assertEqual((repo.git_dir/"ORIG_HEAD").read_bytes(),b"previous origin\n")
            self.assertEqual(repo.refs.resolve().oid,head)

    def test_detached_completion_preserves_all_branch_tips(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo,_,head,source=self.setup_repo(Path(temporary)/"repo")
            repo.apply_checkout(repo.plan_checkout(head))
            self.method(repo,"apply")(self.plan(repo,source,head));oid=self.finish(repo,head,source)
            self.assertEqual(repo.refs.read("HEAD").oid,oid)
            self.assertEqual(repo.refs.resolve("refs/heads/main").oid,head)
            self.assertEqual(repo.refs.resolve("refs/heads/source").oid,source)

    def test_empty_root_merge_and_redundant_inputs_leave_no_state(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo,parent,head,source=self.setup_repo(Path(temporary)/"repo")
            root=commit(repo,{b"root":b"root"})
            empty=commit(repo,{b"root":b"root"},(root,))
            merge=commit(repo,{b"root":b"root"},(head,source))
            # Select a change already present at the destination.
            redundant=commit(repo,{b"f":BASE.replace(b"one",b"OURS")},(parent,)) if self.operation=="cherry-pick" else commit(repo,{b"f":BASE},(head,))
            for revision in (root,empty,merge,redundant):
                before=snapshot(repo)
                with self.assertRaises(UnsupportedFormat):self.plan(repo,revision,head)
                self.assertEqual(snapshot(repo),before)

    def test_dirty_staging_worktree_untracked_obstructions_and_stale_plans_refuse(self):
        for change in ("worktree","index","config","attributes","source-ref","head","untracked"):
            with self.subTest(change=change),tempfile.TemporaryDirectory() as temporary:
                repo,parent,head,source=self.setup_repo(Path(temporary)/"repo",theirs={b"f":BASE.replace(b"five",b"THEIRS"),b"new":b"incoming"})
                plan=self.plan(repo,"source",head)
                if change=="worktree":(repo.work_tree/"f").write_bytes(b"dirty")
                elif change=="index":(repo.work_tree/"f").write_bytes(b"staged");repo.add("f")
                elif change=="config":
                    with (repo.git_dir/"config").open("ab") as stream:stream.write(b"\n[core]\n filemode = false\n")
                elif change=="attributes":
                    (repo.git_dir/"info").mkdir(exist_ok=True);(repo.git_dir/"info/attributes").write_bytes(b"# new policy snapshot\n")
                elif change=="source-ref":repo.refs.update("refs/heads/source",parent,expected=source)
                elif change=="head":repo.refs.update("refs/heads/main",parent,expected=head)
                else:(repo.work_tree/"new").write_bytes(b"untracked obstruction")
                before=snapshot(repo)
                with self.assertRaises((CheckoutConflict,RefConflict,UnsupportedFormat)):self.method(repo,"apply")(plan)
                self.assertEqual(snapshot(repo),before)

    def test_budget_and_helper_profiles_refuse_before_writes(self):
        for limits in (MergeLimits(checkout=CheckoutLimits(max_paths=1)),MergeLimits(max_text_lines=2),
                       MergeLimits(max_text_work=1),MergeLimits(checkout=CheckoutLimits(max_file_bytes=4))):
            with self.subTest(limits=limits),tempfile.TemporaryDirectory() as temporary:
                repo,_,head,source=self.setup_repo(Path(temporary)/"repo")
                (repo.work_tree/"budget-path").write_bytes(b"")
                before=snapshot(repo)
                with self.assertRaises((ObjectLimitExceeded,UnsupportedFormat)):self.plan(repo,source,head,limits=limits)
                self.assertEqual(snapshot(repo),before)
        with tempfile.TemporaryDirectory() as temporary:
            repo,_,head,source=self.setup_repo(Path(temporary)/"repo")
            (repo.git_dir/"info").mkdir(exist_ok=True);(repo.git_dir/"info/attributes").write_bytes(b"* filter=external\n")
            before=snapshot(repo)
            with patch("subprocess.Popen",side_effect=AssertionError("external helper")),self.assertRaises(UnsupportedFormat):self.plan(repo,source,head)
            self.assertEqual(snapshot(repo),before)

    def test_resolved_empty_stays_pending_and_invalid_completion_has_no_writes(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo,_,head,source=self.setup_repo(Path(temporary)/"repo",theirs={b"f":BASE.replace(b"one",b"THEIRS")})
            self.method(repo,"apply")(self.plan(repo,source,head))
            (repo.work_tree/"f").write_bytes(BASE.replace(b"one",b"OURS"));repo.add("f")
            before=snapshot(repo)
            with self.assertRaises(CheckoutConflict):self.finish(repo,head,source)
            self.assertEqual(snapshot(repo),before);self.assertTrue((repo.git_dir/"replay-state").exists())
            self.method(repo,"abort")(self.method(repo,"plan_abort")(discard_tracked=True))

    def test_metadata_and_config_changes_block_completion_without_object_writes(self):
        for change in ("metadata","attributes","config","empty-message-budget"):
            with self.subTest(change=change),tempfile.TemporaryDirectory() as temporary:
                repo,_,head,source=self.setup_repo(Path(temporary)/"repo")
                self.method(repo,"apply")(self.plan(repo,source,head))
                if change=="metadata":(repo.git_dir/("CHERRY_PICK_HEAD" if self.operation=="cherry-pick" else "REVERT_HEAD")).write_bytes(head.hex.encode()+b"\n")
                elif change=="attributes":
                    (repo.git_dir/"info").mkdir(exist_ok=True);(repo.git_dir/"info/attributes").write_bytes(b"# changed\n")
                elif change=="config":
                    with (repo.git_dir/"config").open("ab") as stream:stream.write(b"\n[core]\n filemode = false\n")
                before=snapshot(repo)
                with self.assertRaises((CheckoutConflict,ObjectLimitExceeded)):
                    self.finish(repo,head,source,**({"limits":HistoryLimits(max_bytes=1)} if change=="empty-message-budget" else {}))
                self.assertEqual(snapshot(repo),before)

    def test_begin_finish_and_abort_recover_prepared_and_committed_interruptions(self):
        for phase in ("begin","finish","abort"):
            for committed in (False,True):
                for format in ObjectFormat:
                    with self.subTest(phase=phase,committed=committed,format=format),tempfile.TemporaryDirectory() as temporary:
                        repo,_,head,source=self.setup_repo(Path(temporary)/"repo",format)
                        plan=self.plan(repo,source,head)
                        if phase!="begin":self.method(repo,"apply")(plan)
                        if phase=="abort":
                            (repo.work_tree/"f").write_bytes(b"manual resolution")
                            ending=self.method(repo,"plan_abort")(discard_tracked=True)
                        before=snapshot(repo);save=transaction._save
                        def interrupt(root,receipt):
                            if receipt["phase"]=="committed":raise OSError("marker failure")
                            return save(root,receipt)
                        with patch.object(transaction,"_finalize" if committed else "_save",side_effect=OSError("cleanup failure") if committed else interrupt),self.assertRaises(CheckoutRecoveryRequired):
                            if phase=="begin":self.method(repo,"apply")(plan)
                            elif phase=="finish":self.finish(repo,head,source)
                            else:self.method(repo,"abort")(ending)
                        self.assertEqual(repo.recover_replay().rolled_back,not committed)
                        active=(repo.git_dir/"replay-state").exists()
                        self.assertEqual(active,committed if phase=="begin" else not committed)
                        if phase!="finish" or not committed:self.assertEqual(repo.refs.resolve().oid,head)
                        if not committed:
                            # Failed finish can retain verified unreachable objects.
                            after=snapshot(repo)
                            self.assertEqual({p:v for p,v in after.items() if Path(p).parts[:2]!=(".git","objects")},
                                             {p:v for p,v in before.items() if Path(p).parts[:2]!=(".git","objects")})

    def test_existing_locks_and_changed_abort_inputs_preserve_data(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo,_,head,source=self.setup_repo(Path(temporary)/"repo")
            plan=self.plan(repo,source,head);(repo.git_dir/"index.lock").write_bytes(b"foreign lock")
            before=snapshot(repo)
            with self.assertRaises(RefLocked):self.method(repo,"apply")(plan)
            self.assertEqual(snapshot(repo),before);(repo.git_dir/"index.lock").unlink()
            self.method(repo,"apply")(plan);abort=self.method(repo,"plan_abort")()
            (repo.work_tree/"f").write_bytes(b"later resolution");before=snapshot(repo)
            with self.assertRaises(CheckoutConflict):self.method(repo,"abort")(abort)
            self.assertEqual(snapshot(repo),before)

    def test_source_signatures_are_preserved_and_never_copied_to_the_new_commit(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo,_,head,source=self.setup_repo(Path(temporary)/"repo")
            original=Commit.from_bytes(repo.objects.read(source).data,repo.object_format)
            signed=replace(original,headers=original.headers+(Header(b"gpgsig",b"signature\n continuation"),)).to_raw()
            source=repo.objects.write(signed);before=repo.objects.read(source)
            self.method(repo,"apply")(self.plan(repo,source,head));oid=self.finish(repo,head,source)
            self.assertEqual(repo.objects.read(source),before)
            self.assertFalse(any(h.name==b"gpgsig" for h in Commit.from_bytes(repo.objects.read(oid).data,repo.object_format).headers))

    def test_abort_restores_absent_index_and_added_paths(self):
        for format in ObjectFormat:
            with self.subTest(format=format),tempfile.TemporaryDirectory() as temporary:
                repo=Repository.init(Path(temporary)/"repo",object_format=format)
                head=commit(repo,{})
                if self.operation=="cherry-pick":source=commit(repo,{b"nested/name":b"new"},(head,))
                else:
                    parent=commit(repo,{b"nested/name":b"new"});source=commit(repo,{},(parent,))
                repo.refs.update("refs/heads/main",head,expected=None)
                self.method(repo,"apply")(self.plan(repo,source,head))
                self.method(repo,"abort")(self.method(repo,"plan_abort")())
                self.assertFalse((repo.git_dir/"index").exists());self.assertFalse((repo.work_tree/"nested").exists())

    def test_foreign_operation_state_and_untracked_abort_obstructions_preserve_evidence(self):
        for name in ("merge-state","sequencer","MERGE_HEAD"):
            with self.subTest(name=name),tempfile.TemporaryDirectory() as temporary:
                repo,_,head,source=self.setup_repo(Path(temporary)/"repo")
                self.method(repo,"apply")(self.plan(repo,source,head))
                (repo.git_dir/name).write_bytes(b"foreign operation")
                before=snapshot(repo)
                with self.assertRaises(CheckoutRecoveryRequired):self.finish(repo,head,source)
                self.assertEqual(snapshot(repo),before)
        with tempfile.TemporaryDirectory() as temporary:
            repo,_,head,source=self.setup_repo(Path(temporary)/"repo",theirs={b"f":BASE.replace(b"five",b"THEIRS"),b"nested/new":b"new"})
            self.method(repo,"apply")(self.plan(repo,source,head))
            (repo.work_tree/"nested/untracked").write_bytes(b"keep")
            before=snapshot(repo)
            with self.assertRaises(CheckoutConflict):
                self.method(repo,"abort")(self.method(repo,"plan_abort")())
            self.assertEqual(snapshot(repo),before)


class CherryPickTests(ReplayCases,unittest.TestCase):pass


class NativeCherryPickTests(unittest.TestCase):
    setUp=merge_fixtures.NativeMergeTests.setUp
    git=merge_fixtures.NativeMergeTests.git

    def test_native_clean_trees_modes_binary_data_and_single_parent_topology(self):
        for format in ObjectFormat:
            with self.subTest(format=format),tempfile.TemporaryDirectory() as temporary:
                root=Path(temporary)
                base={b"f":BASE,b"binary":b"old\0\xff",b"removed":b"gone",b"mode":b"script",b"nested/name":b"old"}
                ours={**base,b"f":BASE.replace(b"one",b"OURS"),b"destination":b"preserved"}
                theirs={**base,b"f":BASE.replace(b"five",b"THEIRS"),b"binary":b"new\0\xfe",b"mode":(b"script",0o100755),b"nested/name":b"new",b"added":b"added"};del theirs[b"removed"]
                repo,_,head,source=fixture(root/"repo",format,base,ours,theirs)
                self.git(root,"clone","--no-local",str(repo.work_tree),str(root/"native"));native=root/"native"
                self.git(native,"cherry-pick","--no-commit",source.hex)
                repo.apply_cherry_pick(repo.plan_cherry_pick(source,expected_head=head))
                self.assertEqual(self.git(repo.work_tree,"ls-files","--stage").stdout,self.git(native,"ls-files","--stage").stdout)
                oid=repo.finish_cherry_pick(author=IDENTITY,committer=IDENTITY,message=b"picked",expected_head=head,expected_source=source,resolved=True)
                selected=Commit.from_bytes(repo.objects.read(oid).data,format)
                self.assertEqual(selected.tree.hex,self.git(native,"write-tree").stdout.strip().decode())
                self.assertEqual(selected.parents,(head,));self.git(repo.work_tree,"fsck","--no-reflogs")

    def test_native_conflict_stages_cover_text_binary_delete_type_and_directory_cases(self):
        cases=(({b"f":BASE},{b"f":b"ours"},{b"f":b"theirs"}),
               ({b"f":b"base\0"},{b"f":b"ours\0"},{b"f":b"theirs\0"}),
               ({b"f":b"base"},{},{b"f":b"changed"}),
               ({},{b"f":b"ours"},{b"f":b"theirs"}),
               ({b"f":b"base"},{b"f":(b"target",0o120000)},{b"f":b"changed"}),
               ({},{b"p":b"file"},{b"p/q":b"child"}))
        for format in ObjectFormat:
            for base,ours,theirs in cases:
                with self.subTest(format=format,base=base,ours=ours,theirs=theirs),tempfile.TemporaryDirectory() as temporary:
                    root=Path(temporary);repo,_,head,source=fixture(root/"repo",format,base,ours,theirs)
                    self.git(root,"clone","--no-local",str(repo.work_tree),str(root/"native"));native=root/"native"
                    result=self.git(native,"-c","merge.directoryRenames=false","cherry-pick","--no-commit",source.hex,check=False)
                    self.assertEqual(result.returncode,1,result.stderr)
                    plan=repo.plan_cherry_pick(source,expected_head=head);self.assertTrue(plan.conflicts)
                    repo.apply_cherry_pick(plan)
                    if plan.conflicts[0].kind=="type":
                        # Native Git relocates type-conflict paths. Compare the
                        # exact available modes/OIDs/stages independent of labels.
                        stages=lambda output:sorted(line.split(b"\t",1)[0] for line in output.splitlines())
                        self.assertEqual(stages(self.git(repo.work_tree,"ls-files","-u").stdout),stages(self.git(native,"ls-files","-u").stdout))
                    elif b"p" not in ours:
                        self.assertEqual(self.git(repo.work_tree,"ls-files","-u").stdout,self.git(native,"ls-files","-u").stdout)
                    else:
                        # Native rename-conflict worktree paths vary; the bounded
                        # profile retains all original paths and conflict stages.
                        self.assertEqual({e.path for e in repo.index.read().entries},{b"p",b"p/q"})
                    repo.abort_cherry_pick(repo.plan_abort_cherry_pick())
                    self.assertEqual(repo.refs.resolve().oid,head)
