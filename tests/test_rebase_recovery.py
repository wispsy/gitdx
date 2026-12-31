"""Rebase checkpoints, explicit resolutions and one-ref publication recovery."""

from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from gitdx import (Blob, CheckoutConflict, IndexEntry, ObjectFormat, ObjectLimitExceeded,
                   RebaseLimits, RebaseRecoveryRequired, RebaseRefused, RebaseResolution,
                   RefChange, RefLocked, Repository, UnsupportedFormat)
import gitdx.rebase as rebase
from test_merge import snapshot
from test_rebase import BASE, fixture, plan


def checkout_snapshot(repo):
    return {str(p.relative_to(repo.work_tree)):p.read_bytes()
            for p in repo.work_tree.rglob("*") if p.is_file() and not p.is_relative_to(repo.git_dir)}


class RebaseExecutionTests(unittest.TestCase):
    def test_apply_finish_preserves_original_checkout_and_creates_only_selected_branch(self):
        for format in ObjectFormat:
            with self.subTest(format=format),tempfile.TemporaryDirectory() as tmp:
                repo,base,onto,commits=fixture(Path(tmp)/"repo",format)
                (repo.work_tree/"untracked").write_bytes(b"keep me")
                before=checkout_snapshot(repo);index=(repo.git_dir/"index").read_bytes();head=(repo.git_dir/"HEAD").read_bytes()
                selected=plan(repo,base,onto,commits)
                with patch("subprocess.Popen",side_effect=AssertionError("runtime helper")):
                    result=repo.apply_rebase(selected)
                    self.assertEqual(result.state,"ready");self.assertEqual(result.completed,2)
                    self.assertIsNone(repo.refs.read(selected.target_ref))
                    reviewed=repo.plan_finish_rebase();self.assertEqual(reviewed.plan.mapping,selected.mapping)
                    result=repo.finish_rebase(reviewed)
                self.assertEqual(result.state,"committed")
                self.assertEqual(repo.refs.read(selected.target_ref).oid,selected.target)
                self.assertEqual(repo.refs.resolve().oid,commits[-1])
                self.assertEqual(checkout_snapshot(repo),before)
                self.assertEqual((repo.git_dir/"index").read_bytes(),index)
                self.assertEqual((repo.git_dir/"HEAD").read_bytes(),head)
                self.assertFalse((repo.git_dir/"rebase-state").exists())

    def test_conflict_resolution_is_explicit_and_survives_reopen_without_staging(self):
        for format in ObjectFormat:
            with self.subTest(format=format),tempfile.TemporaryDirectory() as tmp:
                repo,base,onto,commits=fixture(Path(tmp)/"repo",format,conflict=True)
                before=checkout_snapshot(repo);selected=plan(repo,base,onto,commits)
                result=repo.apply_rebase(selected);self.assertEqual(result.state,"conflicted")
                self.assertEqual(repo.recover_rebase().completed,0)
                with self.assertRaises(RebaseRefused):repo.plan_finish_rebase()
                with self.assertRaises(RebaseRefused):repo.plan_continue_rebase()
                oid=repo.objects.write(Blob(b"resolved\n").to_raw())
                resolution=RebaseResolution(commits[0],(IndexEntry(b"f",oid,0o100644),))
                reviewed=repo.plan_continue_rebase(resolution=resolution)
                self.assertEqual(checkout_snapshot(repo),before)
                reopened=Repository.open(repo.work_tree)
                result=reopened.continue_rebase(reviewed);self.assertEqual(result.state,"ready")
                reopened.finish_rebase(reopened.plan_finish_rebase())
                self.assertEqual(checkout_snapshot(repo),before)
                self.assertEqual(reopened.refs.resolve().oid,commits[-1])

    def test_abort_retires_only_exact_state_and_keeps_original_objects_and_refs(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo,base,onto,commits=fixture(Path(tmp)/"repo",conflict=True)
            before=checkout_snapshot(repo);refs=repo.refs.snapshot();original=tuple(repo.objects.read(o) for o in commits)
            repo.apply_rebase(plan(repo,base,onto,commits));reviewed=repo.plan_abort_rebase()
            result=repo.abort_rebase(reviewed);self.assertEqual(result.state,"aborted")
            self.assertEqual(repo.refs.snapshot(),refs);self.assertEqual(checkout_snapshot(repo),before)
            self.assertEqual(tuple(repo.objects.read(o) for o in commits),original)
            repo.apply_rebase(plan(repo,base,onto,commits))
            with self.assertRaises(RebaseRefused):repo.abort_rebase(reviewed)
            self.assertTrue((repo.git_dir/"rebase-state").exists())

    def test_active_state_blocks_ordinary_writers_but_readers_remain_available(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo,base,onto,commits=fixture(Path(tmp)/"repo")
            repo.apply_rebase(plan(repo,base,onto,commits))
            for action in (lambda:repo.add("f"),lambda:repo.remove("f"),
                lambda:repo.refs.update("refs/heads/new",onto,expected=None),
                lambda:repo.refs.transaction((RefChange("refs/heads/new",onto,None),)),
                lambda:repo.plan_checkout(onto),lambda:repo.plan_reset(onto,mode="hard",expected_head=commits[-1]),
                lambda:repo.plan_merge(onto),lambda:repo.plan_cherry_pick(commits[0],expected_head=commits[-1]),
                lambda:repo.commit(author=b"",committer=b"",message=b"",expected_head=commits[-1])):
                before=snapshot(repo)
                with self.assertRaises(UnsupportedFormat):action()
                self.assertEqual(snapshot(repo),before)
            self.assertEqual(repo.log(max_count=1)[0].oid,commits[-1])
            self.assertEqual(repo.status(),())

    def test_writer_plans_from_before_rebase_cannot_apply_while_it_is_active(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo,base,onto,commits=fixture(Path(tmp)/"repo")
            checkout=repo.plan_checkout(onto)
            reset=repo.plan_reset(onto,mode="hard",expected_head=commits[-1])
            merge=repo.plan_merge(onto)
            replay=repo.plan_cherry_pick(onto,expected_head=commits[-1])
            repo.apply_rebase(plan(repo,base,onto,commits))
            for action in (lambda:repo.apply_checkout(checkout),lambda:repo.apply_reset(reset),
                           lambda:repo.apply_merge(merge),lambda:repo.apply_cherry_pick(replay)):
                before=snapshot(repo)
                with self.assertRaises(UnsupportedFormat):action()
                self.assertEqual(snapshot(repo),before)

    def test_stale_apply_and_each_action_refuse_changed_working_inputs(self):
        for action in ("apply","continue","finish","abort","recover"):
            with self.subTest(action=action),tempfile.TemporaryDirectory() as tmp:
                repo,base,onto,commits=fixture(Path(tmp)/"repo",conflict=action=="continue")
                selected=plan(repo,base,onto,commits)
                if action!="apply":repo.apply_rebase(selected)
                if action=="continue":
                    oid=repo.objects.write(Blob(b"resolved\n").to_raw())
                    reviewed=repo.plan_continue_rebase(resolution=RebaseResolution(commits[0],(IndexEntry(b"f",oid,0o100644),)))
                    mutate=lambda:repo.continue_rebase(reviewed)
                elif action=="finish":
                    reviewed=repo.plan_finish_rebase();mutate=lambda:repo.finish_rebase(reviewed)
                elif action=="abort":
                    reviewed=repo.plan_abort_rebase();mutate=lambda:repo.abort_rebase(reviewed)
                elif action=="recover":mutate=repo.recover_rebase
                else:mutate=lambda:repo.apply_rebase(selected)
                (repo.work_tree/"f").write_bytes(b"later edits")
                before=snapshot(repo)
                with self.assertRaises((CheckoutConflict,RebaseRefused,UnsupportedFormat)):mutate()
                self.assertEqual(snapshot(repo),before)

    def test_empty_resolution_stays_pending_and_unrelated_resolution_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo,base,onto,commits=fixture(Path(tmp)/"repo",conflict=True)
            selected=plan(repo,base,onto,commits);repo.apply_rebase(selected)
            ours=next(e for e in selected.conflicts[0].stages if e.stage==2)
            before=snapshot(repo)
            with self.assertRaises(RebaseRefused):
                repo.plan_continue_rebase(resolution=RebaseResolution(commits[0],(IndexEntry(b"f",ours.oid,ours.mode),)))
            self.assertEqual(snapshot(repo),before)
            repo.abort_rebase(repo.plan_abort_rebase())

    def test_contending_locks_and_changed_action_plans_preserve_state(self):
        for name in ("index.lock","HEAD.lock","packed-refs.lock","refs/heads/main.lock","refs/heads/rebased.lock","rebase-state.lock"):
            with self.subTest(name=name),tempfile.TemporaryDirectory() as tmp:
                repo,base,onto,commits=fixture(Path(tmp)/"repo");selected=plan(repo,base,onto,commits)
                path=repo.git_dir/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(b"foreign")
                before=snapshot(repo)
                with self.assertRaises(RefLocked):repo.apply_rebase(selected)
                self.assertEqual(snapshot(repo),before)
                self.assertEqual(path.read_bytes(),b"foreign")
        with tempfile.TemporaryDirectory() as tmp:
            repo,base,onto,commits=fixture(Path(tmp)/"repo");repo.apply_rebase(plan(repo,base,onto,commits))
            reviewed=repo.plan_finish_rebase();before=snapshot(repo)
            with self.assertRaises(RebaseRefused):repo.finish_rebase(replace(reviewed,completed=0))
            with self.assertRaises(RebaseRefused):repo.finish_rebase(replace(reviewed,plan=replace(reviewed.plan,target_ref="refs/heads/other")))
            self.assertEqual(snapshot(repo),before)

    def test_durable_metadata_budget_refuses_before_state_or_object_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo,base,onto,commits=fixture(Path(tmp)/"repo")
            selected=plan(repo,base,onto,commits,limits=RebaseLimits(max_state_bytes=100))
            before=snapshot(repo)
            with self.assertRaises(ObjectLimitExceeded):repo.apply_rebase(selected)
            self.assertEqual(snapshot(repo),before)

    def test_large_committer_metadata_refuses_without_creating_state_or_objects(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo,base,onto,commits=fixture(Path(tmp)/"repo")
            identity=b"Name"+b"x"*65536+b" <name@example.invalid> 1800000000 +0000"
            selected=plan(repo,base,onto,commits,committers=(identity,)*len(commits),
                          limits=RebaseLimits(max_state_bytes=4096))
            before=snapshot(repo)
            with self.assertRaises(ObjectLimitExceeded):repo.apply_rebase(selected)
            self.assertEqual(snapshot(repo),before)


class RebaseRecoveryTests(unittest.TestCase):
    def test_resolution_checkpoint_interruption_retains_selected_bytes_and_mapping(self):
        for after in (False,True):
            with self.subTest(after=after),tempfile.TemporaryDirectory() as tmp:
                repo,base,onto,commits=fixture(Path(tmp)/"repo",conflict=True)
                repo.apply_rebase(plan(repo,base,onto,commits))
                oid=repo.objects.write(Blob(b"resolved\n").to_raw())
                selected=repo.plan_continue_rebase(resolution=RebaseResolution(commits[0],(IndexEntry(b"f",oid,0o100644),)))
                save=rebase._save;stopped=[False]
                def stop(repo,state):
                    if state["request"]["resolutions"] and not stopped[0]:
                        stopped[0]=True
                        if after:save(repo,state)
                        raise OSError("resolution checkpoint")
                    save(repo,state)
                with patch.object(rebase,"_save",side_effect=stop),self.assertRaises(OSError):repo.continue_rebase(selected)
                self.assertEqual(repo.recover_rebase().completed,0)
                reviewed=repo.plan_continue_rebase() if after else selected
                result=repo.continue_rebase(reviewed)
                self.assertEqual(result.mapping,selected.plan.mapping)

    def test_abort_interruption_preserves_the_source_and_unknown_later_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo,base,onto,commits=fixture(Path(tmp)/"repo",conflict=True)
            repo.apply_rebase(plan(repo,base,onto,commits));selected=repo.plan_abort_rebase()
            with patch.object(rebase,"storage_unlink",side_effect=OSError("abort cleanup")),self.assertRaises(OSError):repo.abort_rebase(selected)
            self.assertEqual(repo.recover_rebase().state,"conflicted")
            repo.abort_rebase(selected)
            self.assertEqual(repo.refs.resolve().oid,commits[-1])

    def test_each_step_checkpoint_is_idempotent_after_prepared_or_saved_interruption(self):
        for format in ObjectFormat:
            for after in (False,True):
                for count in (0,1,2):
                    with self.subTest(format=format,after=after,count=count),tempfile.TemporaryDirectory() as tmp:
                        repo,base,onto,commits=fixture(Path(tmp)/"repo",format);selected=plan(repo,base,onto,commits)
                        save=rebase._save;stopped=[False]
                        def stop(repo,state):
                            if state["phase"]=="active" and len(state["completed"])==count and not stopped[0]:
                                stopped[0]=True
                                if after:save(repo,state)
                                raise OSError("checkpoint interruption")
                            save(repo,state)
                        with patch.object(rebase,"_save",side_effect=stop),self.assertRaises(OSError):repo.apply_rebase(selected)
                        exists=(repo.git_dir/"rebase-state").exists()
                        if not exists:
                            result=repo.apply_rebase(selected)
                        else:
                            progress=repo.recover_rebase()
                            if progress.state!="ready":result=repo.continue_rebase(repo.plan_continue_rebase())
                            else:result=progress
                        self.assertEqual(result.mapping,selected.mapping)
                        repo.finish_rebase(repo.plan_finish_rebase())
                        self.assertEqual(repo.refs.resolve().oid,commits[-1])

    def test_final_publication_prepared_rolls_back_and_committed_retires(self):
        for format in ObjectFormat:
            for boundary in ("before-ref","after-ref","before-commit","after-commit","cleanup"):
                with self.subTest(format=format,boundary=boundary),tempfile.TemporaryDirectory() as tmp:
                    repo,base,onto,commits=fixture(Path(tmp)/"repo",format);selected=plan(repo,base,onto,commits)
                    repo.apply_rebase(selected);reviewed=repo.plan_finish_rebase()
                    save=rebase._save;put=rebase.replace_file
                    def stop_save(repo,state):
                        if state["phase"]=="committed":
                            if boundary=="before-commit":raise OSError("commit marker")
                            save(repo,state)
                            if boundary=="after-commit":raise OSError("committed interruption")
                        else:save(repo,state)
                    def stop_ref(root,path,data):
                        if path==repo.git_dir/selected.target_ref:
                            if boundary=="before-ref":raise OSError("before ref")
                            put(root,path,data)
                            if boundary=="after-ref":raise OSError("after ref")
                        else:put(root,path,data)
                    with patch.object(rebase,"_save",side_effect=stop_save),patch.object(rebase,"replace_file",side_effect=stop_ref):
                        if boundary=="cleanup":
                            with patch.object(rebase,"_retire",side_effect=OSError("cleanup")),self.assertRaises(OSError):repo.finish_rebase(reviewed)
                        else:
                            with self.assertRaises(OSError):repo.finish_rebase(reviewed)
                    result=repo.recover_rebase()
                    if boundary in ("after-commit","cleanup"):
                        self.assertEqual(result.state,"committed");self.assertFalse((repo.git_dir/"rebase-state").exists())
                    else:
                        self.assertEqual(result.state,"ready");self.assertIsNone(repo.refs.read(selected.target_ref))
                        repo.finish_rebase(repo.plan_finish_rebase())
                    self.assertEqual(repo.refs.read(selected.target_ref).oid,selected.target)
                    self.assertEqual(repo.refs.resolve().oid,commits[-1])

    def test_corrupt_foreign_missing_and_changed_state_preserves_evidence(self):
        for mutation in ("checksum","version","unknown","duplicate","token","repository","mapping","missing-object","source","index","config","attributes","target","foreign-journal"):
            with self.subTest(mutation=mutation),tempfile.TemporaryDirectory() as tmp:
                repo,base,onto,commits=fixture(Path(tmp)/"repo");selected=plan(repo,base,onto,commits)
                repo.apply_rebase(selected);state=repo.git_dir/"rebase-state"
                raw=state.read_bytes();value=json.loads(raw)
                if mutation=="checksum":state.write_bytes(raw.replace(b'"active"',b'"broken"'))
                elif mutation=="duplicate":state.write_bytes(raw[:-1]+b',"version":1}')
                elif mutation in ("version","unknown","token","repository","mapping"):
                    if mutation=="version":value["version"]=2
                    elif mutation=="unknown":value["extra"]=None
                    elif mutation=="token":value["token"]="bad"
                    elif mutation=="repository":value["repository"]=[0,0]
                    else:value["completed"][0][1]=onto.hex
                    value.pop("checksum");state.write_bytes(rebase._canonical(dict(value,checksum=rebase._digest(rebase._canonical(value)))))
                elif mutation=="missing-object":repo.objects.object_path(selected.target).unlink()
                elif mutation=="source":(repo.git_dir/"refs/heads/main").write_bytes(onto.hex.encode()+b"\n")
                elif mutation=="index":(repo.git_dir/"index").write_bytes(b"changed")
                elif mutation=="config":
                    with (repo.git_dir/"config").open("ab") as stream:stream.write(b"\n[core]\n filemode = false\n")
                elif mutation=="attributes":
                    (repo.git_dir/"info").mkdir(exist_ok=True);(repo.git_dir/"info/attributes").write_bytes(b"# changed\n")
                elif mutation=="target":(repo.git_dir/selected.target_ref).write_bytes(onto.hex.encode()+b"\n")
                else:(repo.git_dir/"operation-state").mkdir()
                before=snapshot(repo)
                with self.assertRaises((RebaseRecoveryRequired,UnsupportedFormat)):repo.recover_rebase()
                self.assertEqual(snapshot(repo),before)

    def test_real_process_exit_after_checkpoint_retains_exact_progress(self):
        for format in ObjectFormat:
            with self.subTest(format=format),tempfile.TemporaryDirectory() as tmp:
                root=Path(tmp);repo,base,onto,commits=fixture(root/"repo",format);selected=plan(repo,base,onto,commits)
                code="""import os,sys
from gitdx import Repository,ObjectId
import gitdx.rebase as r
repo=Repository.open(sys.argv[1]);options=r._options(repo,__import__('json').loads(sys.argv[2]));plan=repo.plan_rebase(**options)
save=r._save
def stop(repo,state):
 save(repo,state)
 if len(state['completed'])==1:os._exit(73)
r._save=stop
repo.apply_rebase(plan)
"""
                run=subprocess.run([sys.executable,"-c",code,str(repo.work_tree),json.dumps(rebase._request(selected))],capture_output=True)
                self.assertEqual(run.returncode,73,run.stderr.decode())
                # This fixture owns the terminated writer; remove only its exact
                # known empty locks. Production callers must establish ownership.
                for name in ("rebase-state","HEAD","index","packed-refs","refs/heads/main","refs/heads/rebased"):
                    lock=repo.git_dir/(name+".lock");self.assertEqual(lock.read_bytes(),b"");lock.unlink()
                self.assertEqual(repo.recover_rebase().completed,1)
                result=repo.continue_rebase(repo.plan_continue_rebase());self.assertEqual(result.mapping,selected.mapping)
                repo.finish_rebase(repo.plan_finish_rebase())


if __name__=="__main__":unittest.main()
