# Developer previews

## 0.1.0a5

This developer preview adds four deliberately bounded local operation profiles
to the standard-library Python 3.14 engine:

- [Linear rebase](rebasing.md): pure plans and resumable replay onto a new branch,
  with explicit conflict choices and guarded publication. Existing-branch
  rewrites, merge commits and empty results remain outside the profile.
- [Tracked-only stash](stash.md): native two-parent snapshots, separate staged
  and working state, clean-checkout application and exact reflog-entry drop;
  untracked files are preserved.
- [Repository migration](migration.md): experimental verified translation from
  a bare backup to a fresh private destination, with exact-plan recovery.
- [Local translated push](translated-transfer.md): experimental one-ref,
  create-only publication to an explicitly selected Gitdx peer. This is not
  cross-format stock Git or HTTP interoperability.

Source and independently installed wheel/sdist qualification select native
SHA-1 and SHA-256 fixtures, refusal and interruption recovery controls, and
separate no-helper workers. Qualification reports are specific to the tested
runtime and artifact. Hosted writes remain SHA-256-only on qualified Linux
storage; production readiness and sparse checkout are not asserted.

## 0.1.0a4

Maintenance release with verified package metadata, Evok Build adoption and
private qualification. See the [release](https://github.com/wispsy/gitdx/releases/tag/v0.1.0a4)
for the published artifact history.

## 0.1.0a3

This developer preview packages the qualified bare-merge backend required by
[Gitcx checked merges](https://github.com/wispsy/gitcx/issues/11). It retains the
standard-library runtime and Python 3.14 minimum. Creating the release tag,
publishing a GitHub prerelease and uploading packages require explicit owner
authorization after preparation passes its checks. See the
[release history](https://github.com/wispsy/gitdx/releases) for publication status.

- Pure [bare merge plans](bare-merges.md) select Git-default, fast-forward-only,
  no-fast-forward and squash methods. Plans bind exact base/head commits,
  ancestor, tree, conflicts and intended parents without creating a worktree or
  changing objects/refs. Squash preserves independent base changes; no-ff
  creates a two-parent commit even when fast-forwarding is possible.
- Preparation shares the existing bounded content rules and produces a complete
  verified native pack. Guarded publication reuses receive validation, checks
  both reviewed refs under locks and preserves the source branch. The caller
  retains authorization through publication and owns review/protection checks.
- Native Git comparisons cover trees and exact parent topology in both formats,
  with conflict/resource refusals, stale refs and explicit interrupted recovery.
  Source, wheel and sdist qualification include separate no-Git workers.
- Windows metadata publication retries only bounded transient access/sharing
  failures while retaining its lock and the same flushed temporary file.
  Source qualification runs the full regression suite once while checking that
  every mandatory qualification case passed; installed artifacts retain their
  independent qualification.

The release workflow validates the selected version/tag, records wheel/sdist
SHA-256 identities and qualifies those exact artifacts before PyPI upload. A
version label on main does not establish publication. Gitcx must adopt the
verified published backend and its actual PyPI artifact identities separately
before enabling checked merges.

Hosted writes remain SHA-256-only on qualified Linux descriptor storage. Trusted
local operations and read serving retain both native hashes. Conflicts,
unrelated histories, submodules, custom drivers, merge attributes and unsupported
strategies refuse this bare-merge profile; rebase-and-merge remains separate.
Atomic files-ref visibility, global quotas, destructive packed-object expiry,
complete hosting backup, production qualification and deployment remain outside
this preview. See [hosting-api.md](hosting-api.md) for the selected API and limits.

## 0.1.0a2

This developer preview packages the integrated native hosting API baseline.
Production qualification is unfinished. Hosted writes remain SHA-256-only on
qualified Linux descriptor storage. SHA-1 remains available for trusted local
work and read serving.

- Quarantined receive and coordinated files-ref publication guards, including
  stock-Git receive capability parsing and explicit unknown-outcome recovery.
- Bounded upload-pack, native reftable reading and explicitly selected local
  reftable transactions/compaction/recovery.
- Conservative retain-all maintenance, recoverable loose-duplicate pruning and
  verified bare backups under caller-owned exclusion of all writers.
- Experimental unsigned graph translation between isolated SHA-1/SHA-256 stores.
- The documented hosting-native/1 public API, hard budgets and source/wheel/sdist
  qualification with native Git as an oracle and separate no-helper workers.

The integrated baseline passed 307 tests and source/installed checks on Linux,
macOS and Windows. Release artifacts pass their own identity and installed
qualification gates before PyPI upload. Qualification is bound to the recorded
runtime/profile; it does not establish production serving.

Untrusted SHA-1, unqualified-platform hosted writes, atomic files-ref visibility,
global quotas, destructive packed-object expiry, complete hosting backup and
public deployment remain outside this preview. Repository migration and
cross-format transport retain separate policy gates. Existing capability/API
limits are described in [hosting-api.md](hosting-api.md).

The hosting preview, published as `gittycat` 0.1.0a2 and renamed Gitcx in
0.1.0a3, selects the published `gitdx==0.1.0a2` package. Repository
browsing, collaboration/reviews and durable jobs can follow the paired preview.

## 0.1.0a1

Initial published preview. Its immutable release and artifact history remain
available in the [release](https://github.com/wispsy/gitdx/releases/tag/v0.1.0a1).
