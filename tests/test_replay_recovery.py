"""Versioned replay journals preserve work across every publication phase."""

from dataclasses import replace
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from gitdx import (CheckoutConflict, CheckoutRecoveryRequired, ObjectFormat,
                   RefChange, UnsupportedFormat)
from gitdx.merge import _empty_plan
import gitdx.worktree_transaction as transaction
from gitdx.worktree_transaction import MetadataChange, make_mutation, metadata
from test_merge import IDENTITY, commit, fixture, snapshot


def begin(repo, kind, head, source, parent):
    name = "CHERRY_PICK_HEAD" if kind=="cherry-pick" else "REVERT_HEAD"
    return make_mutation(repo, repo.plan_checkout(source), kind+"-begin",
        metadata_changes=(MetadataChange("ORIG_HEAD", metadata(repo,"ORIG_HEAD"), head.hex.encode()+b"\n"),
                          MetadataChange(name, None, source.hex.encode()+b"\n")),
        context={"head":head.hex, "source":source.hex, "parent":parent.hex, "attributes":None})


def finish(repo, kind, oid):
    loaded,record,changes,_ = transaction.load_mutation(repo,state_name="replay-state")
    name = "CHERRY_PICK_HEAD" if kind=="cherry-pick" else "REVERT_HEAD"
    return make_mutation(repo, _empty_plan(repo,loaded,(repo.git_dir/"index").read_bytes()), kind+"-finish",
        metadata_changes=(MetadataChange(name,metadata(repo,name),None),),new_oid=oid,
        context={"replay_token":loaded[0]["token"]})


class ReplayRecoveryTests(unittest.TestCase):
    def test_begin_rollback_and_committed_activation_for_both_hashes(self):
        for kind in ("cherry-pick","revert"):
            for format in ObjectFormat:
                for committed in (False,True):
                    with self.subTest(kind=kind,format=format,committed=committed),tempfile.TemporaryDirectory() as temporary:
                        repo,parent,head,source=fixture(Path(temporary)/"repo",format,{b"f":b"base"},{b"f":b"ours"},{b"f":b"theirs"})
                        plan=begin(repo,kind,head,source,parent);before=snapshot(repo)
                        save=transaction._save
                        def interrupt(root,receipt):
                            if receipt["phase"]=="committed":raise OSError("marker failure")
                            return save(root,receipt)
                        with patch.object(transaction,"_finalize" if committed else "_save",side_effect=OSError("cleanup failure") if committed else interrupt):
                            with self.assertRaises(CheckoutRecoveryRequired):transaction.apply_mutation(repo,plan,validate=lambda:None)
                        record=json.loads((repo.git_dir/"operation-state/operation").read_bytes())
                        self.assertEqual(record["version"],2)
                        result=repo.recover_operation()
                        self.assertEqual(result.rolled_back,not committed)
                        self.assertEqual(repo.refs.resolve().oid,head)
                        self.assertEqual((repo.work_tree/"f").read_bytes(),b"theirs" if committed else b"ours")
                        self.assertEqual((repo.git_dir/"replay-state").exists(),committed)
                        if not committed:self.assertEqual(snapshot(repo),before)

    def test_completion_rollback_retains_active_replay_and_committed_cleanup_retires_it(self):
        for kind in ("cherry-pick","revert"):
            for phase in ("finish","abort"):
                for committed in (False,True):
                    with self.subTest(kind=kind,phase=phase,committed=committed),tempfile.TemporaryDirectory() as temporary:
                        repo,parent,head,source=fixture(Path(temporary)/"repo",ObjectFormat.SHA256,{b"f":b"base"},{b"f":b"ours"},{b"f":b"theirs"})
                        plan=begin(repo,kind,head,source,parent)
                        transaction.apply_mutation(repo,plan,validate=lambda:None)
                        oid=commit(repo,{b"f":b"theirs"},(head,))
                        if phase=="finish":ending=finish(repo,kind,oid)
                        else:
                            loaded,_,changes,_=transaction.load_mutation(repo,state_name="replay-state")
                            reverse=replace(plan.checkout,changes=tuple(replace(c,before_mode=c.after_mode,after_mode=c.before_mode,before_oid=c.after_oid,after_oid=c.before_oid) for c in plan.changes),
                                before=plan.checkout.after,after=plan.checkout.before,old_index=plan.checkout.new_index,new_index=plan.checkout.old_index)
                            ending=make_mutation(repo,reverse,kind+"-abort",metadata_changes=tuple(MetadataChange(c.name,c.after,c.before) for c in changes),
                                context={"replay_token":loaded[0]["token"],"discard_tracked":False})
                        before=snapshot(repo);save=transaction._save
                        def interrupt(root,receipt):
                            if receipt["phase"]=="committed":raise OSError("marker failure")
                            return save(root,receipt)
                        with patch.object(transaction,"_finalize" if committed else "_save",side_effect=OSError("cleanup failure") if committed else interrupt):
                            with self.assertRaises(CheckoutRecoveryRequired):transaction.apply_mutation(repo,ending,validate=lambda:None)
                        self.assertEqual(repo.recover_operation().rolled_back,not committed)
                        self.assertEqual((repo.git_dir/"replay-state").exists(),not committed)
                        self.assertEqual(repo.refs.resolve().oid,oid if phase=="finish" and committed else head)
                        if not committed:self.assertEqual(snapshot(repo),before)

    def test_pending_replay_blocks_competing_writers_but_allows_resolution_staging(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo,parent,head,source=fixture(Path(temporary)/"repo",ObjectFormat.SHA1,{b"f":b"base"},{b"f":b"ours"},{b"f":b"theirs"})
            transaction.apply_mutation(repo,begin(repo,"cherry-pick",head,source,parent),validate=lambda:None)
            # The private state must guard even when native metadata was removed.
            (repo.git_dir/"CHERRY_PICK_HEAD").unlink()
            for action in (lambda:repo.plan_checkout(source),lambda:repo.plan_merge(source),
                           lambda:repo.plan_reset(source,mode="hard",expected_head=head),lambda:repo.plan_restore("f"),
                           lambda:repo.commit(author=IDENTITY,committer=IDENTITY,message=b"wrong",expected_head=head),
                           lambda:repo.refs.update("refs/heads/main",source,expected=head),
                           lambda:repo.refs.transaction((RefChange("refs/heads/main",source,head),))):
                before=snapshot(repo)
                with self.assertRaises(UnsupportedFormat):action()
                self.assertEqual(snapshot(repo),before)
            (repo.work_tree/"f").write_bytes(b"resolution");repo.add("f")
            self.assertEqual(repo.objects.read(repo.index.read().entries[0].oid).data,b"resolution")

    def test_unknown_version_operation_and_metadata_refuse_without_losing_evidence(self):
        for field,value in (("version",1),("version",True),("name","cherry-pick-unknown"),("git",[{"name":"config","before":None,"after":None}]),
                            ("context",{"replay_token":"wrong"})):
            with self.subTest(field=field,value=value),tempfile.TemporaryDirectory() as temporary:
                repo,parent,head,source=fixture(Path(temporary)/"repo",ObjectFormat.SHA256,{b"f":b"base"},{b"f":b"ours"},{b"f":b"theirs"})
                with patch.object(transaction,"_finalize",side_effect=OSError("fault")),self.assertRaises(CheckoutRecoveryRequired):
                    transaction.apply_mutation(repo,begin(repo,"cherry-pick",head,source,parent),validate=lambda:None)
                state=repo.git_dir/"operation-state";record=json.loads((state/"operation").read_bytes());record[field]=value
                data=json.dumps(record).encode();(state/"operation").write_bytes(data)
                receipt=json.loads((state/"receipt.json").read_bytes())
                receipt["operation"]["sha256"]=hashlib.sha256(data).hexdigest()
                receipt["operation"]["size"]=len(data)
                (state/"receipt.json").write_text(json.dumps(receipt))
                before=snapshot(repo)
                with self.assertRaises(CheckoutRecoveryRequired):repo.recover_operation()
                self.assertEqual(snapshot(repo),before)

    def test_external_metadata_edit_or_foreign_active_token_preserves_both_journals(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo,parent,head,source=fixture(Path(temporary)/"repo",ObjectFormat.SHA1,{b"f":b"base"},{b"f":b"ours"},{b"f":b"theirs"})
            transaction.apply_mutation(repo,begin(repo,"cherry-pick",head,source,parent),validate=lambda:None)
            ending=finish(repo,"cherry-pick",source)
            with patch.object(transaction,"_finalize",side_effect=OSError("fault")),self.assertRaises(CheckoutRecoveryRequired):
                transaction.apply_mutation(repo,ending,validate=lambda:None)
            (repo.git_dir/"CHERRY_PICK_HEAD").write_bytes(b"external")
            before=snapshot(repo)
            with self.assertRaises(CheckoutConflict):repo.recover_operation()
            self.assertEqual(snapshot(repo),before)
            (repo.git_dir/"CHERRY_PICK_HEAD").unlink()
            path=repo.git_dir/"replay-state/receipt.json";receipt=json.loads(path.read_bytes());receipt["token"]="a"*32;path.write_text(json.dumps(receipt))
            before=snapshot(repo)
            with self.assertRaises(CheckoutConflict):repo.recover_operation()
            self.assertEqual(snapshot(repo),before)
