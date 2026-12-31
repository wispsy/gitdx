"""Native SHA-1/SHA-256 rebase graphs, conflict stages and isolated runtime."""

from dataclasses import replace
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from gitdx import (Commit, ObjectFormat, RebaseRefused, Repository, capability_report,
                   QualificationEvidence, implementation_digest, runtime_toolchain)
import test_bare_merge as native_fixtures
from test_merge import checkout, commit
from test_rebase import BASE, COMMITTER, fixture, plan


class NativeRebaseQualificationTests(unittest.TestCase):
    setUp=native_fixtures.NativeBareMergeTests.setUp
    git=native_fixtures.NativeBareMergeTests.git

    def native_rebase(self, path, base, onto):
        env={k:v for k,v in os.environ.items() if not k.startswith('GIT_')}
        env.update(GIT_CONFIG_NOSYSTEM='1',GIT_CONFIG_GLOBAL=os.devnull,GIT_TERMINAL_PROMPT='0',
                   GIT_COMMITTER_NAME='Rebase Test',GIT_COMMITTER_EMAIL='rebase@example.invalid',
                   GIT_COMMITTER_DATE='1800000000 +0100')
        return subprocess.run(['git','-C',str(path),'-c','commit.gpgsign=false',
            'rebase','--onto',onto.hex,base.hex],env=env,capture_output=True)

    def test_native_exact_commit_ids_with_deliberately_identical_metadata(self):
        for format in ObjectFormat:
            with self.subTest(format=format),tempfile.TemporaryDirectory() as tmp:
                root=Path(tmp);repo,base,onto,commits=fixture(root/'source',format)
                native=root/'native';self.git(root,'clone','--no-local',str(repo.work_tree),str(native))
                result=self.native_rebase(native,base,onto);self.assertEqual(result.returncode,0,result.stderr.decode())
                expected=self.git(native,'rev-list','--reverse',onto.hex+'..HEAD').splitlines()
                selected=plan(repo,base,onto,commits)
                self.assertEqual(tuple(target.hex.encode() for _,target in selected.mapping),tuple(expected))
                repo.apply_rebase(selected);repo.finish_rebase(repo.plan_finish_rebase())
                self.git(repo.work_tree,'fsck','--strict','--no-dangling')

    def test_native_binary_mode_symlink_delete_and_nested_tree_results(self):
        for format in ObjectFormat:
            with self.subTest(format=format),tempfile.TemporaryDirectory() as tmp:
                root=Path(tmp);repo=Repository.init(root/'source',object_format=format)
                if os.name=='nt':
                    with (repo.git_dir/'config').open('ab') as stream:stream.write(b'\n[core]\n symlinks = false\n')
                initial={b'f':BASE,b'delete':b'gone\n',b'binary':b'\0old',b'executable':b'script\n'}
                base=commit(repo,initial)
                onto=commit(repo,{**initial,b'f':BASE.replace(b'one',b'ONTO'),b'onto-only':b'keep'},(base,))
                first_files={b'f':BASE.replace(b'five',b'SOURCE'),b'binary':b'\0\xffnew',
                    b'executable':(b'script\n',0o100755),b'link':(b'f',0o120000)}
                first=commit(repo,first_files,(base,))
                second=commit(repo,{**first_files,b'dir/nested':b'\xff\0data'},(first,))
                checkout(repo,second);commits=(first,second)
                repo.refs.update('refs/heads/onto',onto,expected=None)
                native=root/'native';self.git(root,'clone','--no-local',str(repo.work_tree),str(native))
                result=self.native_rebase(native,base,onto);self.assertEqual(result.returncode,0,result.stderr.decode())
                selected=plan(repo,base,onto,commits);repo.apply_rebase(selected)
                repo.finish_rebase(repo.plan_finish_rebase())
                self.assertEqual(self.git(repo.work_tree,'ls-tree','-rz',selected.target.hex),self.git(native,'ls-tree','-rz','HEAD'))
                self.assertEqual(self.git(repo.work_tree,'show',selected.target.hex+':binary'),b'\0\xffnew')
                self.assertEqual(repo.refs.resolve().oid,second)
                self.git(repo.work_tree,'fsck','--strict','--no-dangling')

    def test_native_conflict_stages_and_source_preservation(self):
        cases=(
            ({b'f':BASE},{b'f':b'ours\n'},{b'f':b'theirs\n'}),
            ({b'f':b'\0base'},{b'f':b'\0ours'},{b'f':b'\0theirs'}),
            ({b'f':b'base'},{},{b'f':b'changed'}),
        )
        for format in ObjectFormat:
            for original,ours,theirs in cases:
                with self.subTest(format=format,original=original,ours=ours),tempfile.TemporaryDirectory() as tmp:
                    root=Path(tmp);repo=Repository.init(root/'source',object_format=format)
                    base=commit(repo,original);onto=commit(repo,ours,(base,));source=commit(repo,theirs,(base,))
                    repo.refs.update('refs/heads/onto',onto,expected=None)
                    checkout(repo,source);native=root/'native'
                    self.git(root,'clone','--no-local',str(repo.work_tree),str(native))
                    result=self.native_rebase(native,base,onto);self.assertEqual(result.returncode,1,result.stderr.decode())
                    expected=[]
                    for raw in self.git(native,'ls-files','--stage','-z').split(b'\0'):
                        if not raw:continue
                        metadata,path=raw.split(b'\t',1);mode,oid,stage=metadata.split()
                        expected.append((path,int(mode,8),oid.decode(),int(stage)))
                    selected=plan(repo,base,onto,(source,))
                    actual=[(e.path,e.mode,e.oid.hex,e.stage) for e in selected.steps[0].index.entries]
                    self.assertEqual(sorted(actual),sorted(expected))
                    repo.apply_rebase(selected);repo.abort_rebase(repo.plan_abort_rebase())
                    self.assertEqual(repo.refs.resolve().oid,source)


class RebaseCapabilityTests(unittest.TestCase):
    def test_scope_requires_all_exact_checks_and_rewrite_remains_unsupported(self):
        checks=('rebase-native','rebase-conflicts','rebase-policy','rebase-recovery','rebase-no-git')
        selected=QualificationEvidence(implementation_digest(),'source',
            dict(runtime_toolchain(),git='git version fixture',uv='uv fixture'),checks,('history.rebase-new-branch',))
        report=capability_report(selected);states={r['id']:r['state'] for r in report['capabilities']}
        self.assertEqual(states['history.rebase-new-branch'],'tested')
        self.assertEqual(states['history.rebase-rewrite'],'unsupported')
        for missing in checks:
            with self.subTest(missing=missing),self.assertRaises(ValueError):
                replace(selected,checks=tuple(c for c in checks if c!=missing))
        with self.assertRaises(ValueError):replace(selected,capabilities=('history.rebase-rewrite',))

    def test_separate_empty_path_worker_blocks_executable_and_network_helpers(self):
        script=Path(__file__).resolve().parents[1]/'scripts/qualify_repository.py'
        code="""import importlib.util,os,socket,subprocess,sys
from pathlib import Path
import gitdx
assert os.environ['PATH']==''
spec=importlib.util.spec_from_file_location('qualification',sys.argv[1]);driver=importlib.util.module_from_spec(spec);spec.loader.exec_module(driver)
def forbidden(*a,**k):raise AssertionError('unexpected executable or network helper')
subprocess.run=forbidden;subprocess.Popen=forbidden;os.system=forbidden;socket.socket=forbidden;socket.create_connection=forbidden
for format in gitdx.ObjectFormat:driver.runtime_rebase(Path(sys.argv[2])/format.value,format)
print('rebase-no-git: sha1 sha256')
"""
        with tempfile.TemporaryDirectory() as tmp:
            result=subprocess.run([sys.executable,'-I','-c',code,str(script),tmp],cwd=tmp,
                env=dict(os.environ,PATH=''),capture_output=True,text=True)
            self.assertEqual(result.returncode,0,result.stderr)
            self.assertEqual(result.stdout.strip(),'rebase-no-git: sha1 sha256')


if __name__=='__main__':unittest.main()
