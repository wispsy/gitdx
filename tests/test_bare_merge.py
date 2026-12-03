"""Bare merge policy topology, pure planning and native Git tree equivalence."""

from dataclasses import replace
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from gitdx import (BareMergeLimits, Blob, CheckoutLimits, Commit, MergeLimits, MergeMethod,
                   MergeRefused, ObjectFormat, ObjectLimitExceeded, PackFile, PackIndex,
                   PackWriteLimits, Repository, Tree, UnsupportedFormat)
from test_merge import IDENTITY, commit


def fixture(path, format, *, divergent=True, conflict=False):
    repo = Repository.init(path, bare=True, object_format=format)
    data = b"one\ntwo\nthree\nfour\nfive\n"
    ancestor = commit(repo, {b"f": data})
    base = commit(repo, {b"f": data.replace(b"one", b"OURS"), b"base-only": b"retain\n"},
                  (ancestor,), b"base\n") if divergent else ancestor
    head = commit(repo, {b"f": data.replace(b"one" if conflict else b"five", b"THEIRS"),
                         b"head-only": b"include\n"}, (ancestor,), b"head\n")
    repo.refs.update("refs/heads/main", base, expected=None)
    repo.refs.update("refs/heads/feature", head, expected=None)
    return repo, ancestor, base, head


def snapshot(repo):
    return {str(p.relative_to(repo.git_dir)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in repo.git_dir.rglob("*") if p.is_file()}


def prepared_commit(prepared):
    bundle = prepared.bundle
    pack = PackFile(bundle.pack, PackIndex.from_bytes(bundle.index, bundle.format))
    return pack, Commit.from_bytes(pack.read(prepared.target).data, bundle.format)


def prepare(repo, plan):
    return repo.prepare_bare_merge(plan, author=IDENTITY, committer=IDENTITY, message=b"integrated\n")


class BareMergeTests(unittest.TestCase):
    def test_policies_preserve_both_sides_and_have_explicit_parent_topology(self):
        for format in ObjectFormat:
            for divergent in (False, True):
                for method in MergeMethod:
                    with self.subTest(format=format, divergent=divergent, method=method), tempfile.TemporaryDirectory() as temporary:
                        repo, _, base, head = fixture(Path(temporary) / "repo.git", format, divergent=divergent)
                        before = snapshot(repo)
                        if divergent and method is MergeMethod.FF_ONLY:
                            with self.assertRaises(MergeRefused):repo.plan_bare_merge(base, head, method=method)
                            self.assertEqual(snapshot(repo), before)
                            continue
                        with patch("subprocess.Popen", side_effect=AssertionError("runtime invoked a helper")):
                            plan = repo.plan_bare_merge(base, head, method=method)
                            prepared = prepare(repo, plan)
                        self.assertEqual(snapshot(repo), before)
                        self.assertFalse((repo.git_dir / "index").exists())
                        pack, result = prepared_commit(prepared)
                        if not divergent and method in (MergeMethod.GIT_DEFAULT, MergeMethod.FF_ONLY):
                            self.assertEqual(plan.state, "fast-forward")
                            self.assertEqual(prepared.target, head)
                        else:
                            self.assertEqual(plan.state, "ready")
                            self.assertEqual(result.parents, (base,) if method is MergeMethod.SQUASH else (base, head))
                        tree = Tree.from_bytes(pack.read(result.tree).data, format)
                        files = {e.name: pack.read(e.oid).data for e in tree.entries}
                        self.assertEqual(files[b"head-only"], b"include\n")
                        if divergent:
                            self.assertEqual(files[b"base-only"], b"retain\n")
                            self.assertEqual(files[b"f"], b"OURS\ntwo\nthree\nfour\nTHEIRS\n")
                        self.assertEqual(repo.refs.read("refs/heads/feature").oid, head)
                        self.assertEqual(repo.refs.read("refs/heads/main").oid, base)

    def test_already_integrated_and_identical_heads_are_noops_for_every_policy(self):
        for format in ObjectFormat:
            with self.subTest(format=format), tempfile.TemporaryDirectory() as temporary:
                repo, _, base, head = fixture(Path(temporary) / "repo.git", format, divergent=False)
                for method in MergeMethod:
                    for selected in (base, head):
                        plan = repo.plan_bare_merge(head, selected, method=method)
                        self.assertEqual(plan.state, "up-to-date")
                        self.assertEqual(prepare(repo, plan).target, head)

    def test_conflicts_remain_explicit_and_cannot_be_prepared(self):
        for format in ObjectFormat:
            with self.subTest(format=format), tempfile.TemporaryDirectory() as temporary:
                repo, _, base, head = fixture(Path(temporary) / "repo.git", format, conflict=True)
                before = snapshot(repo)
                for method in (MergeMethod.GIT_DEFAULT, MergeMethod.NO_FF, MergeMethod.SQUASH):
                    plan = repo.plan_bare_merge(base, head, method=method)
                    self.assertEqual(plan.state, "conflicted")
                    self.assertIsNone(plan.tree)
                    self.assertEqual(plan.conflicts[0].path, b"f")
                    self.assertEqual(tuple(e.stage for e in plan.conflicts[0].stages), (1, 2, 3))
                    with self.assertRaises(MergeRefused):prepare(repo, plan)
                self.assertEqual(snapshot(repo), before)

    def test_stale_config_or_modified_plan_is_refused_without_mutation(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo, _, base, head = fixture(Path(temporary) / "repo.git", ObjectFormat.SHA256)
            plan = repo.plan_bare_merge(base, head, method=MergeMethod.SQUASH)
            with self.assertRaises(MergeRefused):prepare(repo, replace(plan, parents=(base, head)))
            with self.assertRaises(MergeRefused):prepare(repo, replace(plan, tree=plan.base))
            config = repo.git_dir / "config"
            config.write_bytes(config.read_bytes() + b"\n[merge]\n\tff = false\n")
            before = snapshot(repo)
            with self.assertRaises(MergeRefused):prepare(repo, plan)
            self.assertEqual(snapshot(repo), before)

    def test_unrelated_histories_worktrees_and_merge_attributes_are_refused(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            repo, _, base, head = fixture(root / "repo.git", ObjectFormat.SHA1)
            other = commit(repo, {b"unrelated": b"x"})
            with self.assertRaises(UnsupportedFormat):repo.plan_bare_merge(base, other)
            local = Repository.init(root / "working")
            with self.assertRaises(UnsupportedFormat):local.plan_bare_merge(base, head)
            for data in (b"* merge=custom\n", b"* -merge\n", b"* binary\n"):
                selected = commit(repo, {b".gitattributes": data, b"f": b"new\n"}, (base,))
                with self.assertRaises(UnsupportedFormat):repo.plan_bare_merge(base, selected, method=MergeMethod.SQUASH)
            (repo.git_dir / "config").write_bytes((repo.git_dir / "config").read_bytes() + b'[merge "custom"]\n\tdriver = execute-me\n')
            with self.assertRaises(UnsupportedFormat):repo.plan_bare_merge(base, head)

    def test_multiple_bases_require_an_explicit_verified_selection(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo = Repository.init(Path(temporary) / "repo.git", bare=True)
            root = commit(repo, {})
            a = commit(repo, {b"f": b"same"}, (root,))
            b = commit(repo, {b"f": b"same"}, (root,), b"other")
            left = commit(repo, {b"f": b"same"}, (a, b))
            right = commit(repo, {b"f": b"same"}, (b, a))
            with self.assertRaises(UnsupportedFormat):repo.plan_bare_merge(left, right)
            self.assertFalse(repo.plan_bare_merge(left, right, ancestor=a).conflicts)
            with self.assertRaises(ValueError):repo.plan_bare_merge(left, right, ancestor=root)

    def test_limits_and_invalid_policy_refuse_before_storage_changes(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo, _, base, head = fixture(Path(temporary) / "repo.git", ObjectFormat.SHA256)
            before = snapshot(repo)
            limits = BareMergeLimits(merge=MergeLimits(max_text_work=1))
            with self.assertRaises(ObjectLimitExceeded):repo.plan_bare_merge(base, head, limits=limits)
            limits = BareMergeLimits(merge=MergeLimits(checkout=CheckoutLimits(max_paths=1)))
            with self.assertRaises(ObjectLimitExceeded):repo.plan_bare_merge(base, head, limits=limits)
            limits = BareMergeLimits(pack=PackWriteLimits(max_objects=1))
            plan = repo.plan_bare_merge(base, head, limits=limits)
            with self.assertRaises(ObjectLimitExceeded):prepare(repo, plan)
            with self.assertRaises(ValueError):repo.plan_bare_merge(base, head, method="rebase")
            self.assertEqual(snapshot(repo), before)


class NativeBareMergeTests(unittest.TestCase):
    def setUp(self):
        if not shutil.which("git"):
            if os.environ.get("GITDX_REQUIRE_GIT") == "1":self.fail("native Git is required")
            self.skipTest("development Git oracle unavailable")

    def git(self, path, *args):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")
        return subprocess.run(["git", "-C", str(path), "-c", "user.name=Merge Test", "-c",
            "user.email=merge@example.invalid", "-c", "commit.gpgsign=false", *args],
            capture_output=True, env=env, check=True).stdout

    def test_native_merge_trees_and_parent_counts_in_both_formats(self):
        for format in ObjectFormat:
            for divergent in (False, True):
                for method in MergeMethod:
                    if divergent and method is MergeMethod.FF_ONLY:continue
                    with self.subTest(format=format, divergent=divergent, method=method), tempfile.TemporaryDirectory() as temporary:
                        root = Path(temporary)
                        repo, _, base, head = fixture(root / "repo.git", format, divergent=divergent)
                        native = root / "native"
                        self.git(root, "clone", "--no-local", str(repo.git_dir), str(native))
                        options = {MergeMethod.GIT_DEFAULT: (), MergeMethod.FF_ONLY: ("--ff-only",),
                                   MergeMethod.NO_FF: ("--no-ff",), MergeMethod.SQUASH: ("--squash",)}
                        self.git(native, "merge", *options[method], head.hex)
                        if method is MergeMethod.SQUASH:self.git(native, "commit", "-m", "squashed")
                        expected_tree = self.git(native, "rev-parse", "HEAD^{tree}").strip().decode()
                        parents = self.git(native, "show", "-s", "--format=%P", "HEAD").strip().split()
                        plan = repo.plan_bare_merge(base, head, method=method)
                        _, actual = prepared_commit(prepare(repo, plan))
                        self.assertEqual(actual.tree.hex, expected_tree)
                        self.assertEqual(tuple(p.hex for p in actual.parents), tuple(p.decode() for p in parents))


if __name__ == "__main__":unittest.main()
