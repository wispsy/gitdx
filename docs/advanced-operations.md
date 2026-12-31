# Advanced local operation contracts

DX-32 separates the advanced roadmap into independently selectable features.
The unimplemented follow-ups are contracts, not supported capabilities.
The current [capability registry](../src/gitdx/capabilities.py), installed
qualification and existing refusal behavior remain authoritative. The first
selected implementations include [single-commit cherry-pick and revert](replay.md)
and [new-branch linear rebase](rebasing.md), plus read-only [linked-worktree](linked-worktrees.md), [gitlink](submodules.md)
and [attribute](attributes.md) inspection.
Other workstreams require their own selection before implementation.

## Existing foundation and common requirements

The owning implementation currently provides immutable local
[merge plans](merging.md), [reset/restore plans](reset-restore.md),
[checkout recovery](checkout.md), [configuration policy](configuration.md),
files-ref compare-and-swap and [bounded maintenance](maintenance.md).
`Repository` exposes those operations without a Git runtime. The shared
`worktree_transaction` codec retains version-1 merge/reset/restore journals and
adds version-2 single-commit replay begin/finish/abort journals. Replay begin
retains a dedicated `replay-state` directory; completion binds to its exact
token. Its metadata allowlist separates `CHERRY_PICK_HEAD` and `REVERT_HEAD`
from merge state. Older installations refuse version-2 operations, so recover
pending replay before downgrading. Public replay support and qualification are
tracked by DX-32A/B; journal support alone enables no commands. Reusing the merge algorithm does
not make its two-parent completion or `MERGE_HEAD` state suitable for replay.

All mutating follow-ups must meet these requirements:

- Planning writes nothing, captures explicit inputs and previews ref, index,
  worktree and operation-metadata effects separately. Application accepts the
  reviewed plan and rejects changed HEAD identity, refs, index, configuration,
  attributes, working inputs, foreign journals or existing writer locks.
- Initial mutation profiles use owner-controlled, non-bare, single-worktree
  files-ref repositories, native SHA-1/SHA-256 and portable byte paths. Untracked
  and ignored obstructions are protected; dirty tracked state is refused unless
  the feature contract explicitly selects its preservation/discard behavior.
- Recoverable publication saves bounded before/after data before destructive
  writes. A prepared interruption rolls back; a committed interruption verifies
  completion and retires its journal. Unknown later edits or stale foreign locks
  preserve evidence and refuse recovery. Native writers must stay stopped while
  a journal is pending. No multi-file atomic view or power-loss guarantee follows.
- Every new journal operation, metadata name and format version needs strict
  decoding, integrity/path checks and fault fixtures. Existing merge/reset/
  restore recovery must continue to work; any recovery-version boundary must be
  stated before publication.
- Reuse the existing path/file/aggregate and merge line/work limits. New sequence,
  metadata, matching or graph work gets explicit aggregate limits before work
  begins. Reject unsupported formats, helpers and conversions before writes.
- Callers supply identities, timestamps and message bytes. New commits do not
  inherit source signatures or claim that signatures survive. No hooks,
  editors, signing programs, filters, network access or implicit credentials run.
  Gitwriter remains an optional, explicitly selected backend adapter; it is not
  a core dependency or an alternate source of authorization.
- Each capability needs native Git fixtures for both hashes, byte/mode/topology
  checks, refusal/corruption/budget cases and a separate worker without executable
  helpers. Mutations also need competing/stale input and interruption/recovery
  tests. Qualify source and independently installed wheel/sdist on the applicable
  Linux/macOS/Windows profiles before advertising support. Record limitations
  instead of treating a skipped oracle as passing evidence.

## Follow-up register

| Task | Initial profile | Prerequisites | Selection |
| --- | --- | --- | --- |
| [DX-32A](https://github.com/wispsy/gitdx/issues/105) | One single-parent cherry-pick | DX-16, DX-17, DX-27 | Selected; source API |
| [DX-32B](https://github.com/wispsy/gitdx/issues/106) | One single-parent revert | DX-32A | Selected; source API |
| [DX-32C](https://github.com/wispsy/gitdx/issues/107) | Bounded linear rebase into a new branch | DX-32A, DX-32B | Selected; [rebase API](rebasing.md) |
| [DX-32D](https://github.com/wispsy/gitdx/issues/108) | Tracked-only stash capture/apply | DX-10, DX-17, DX-25, DX-27 | Selected; [stash API](stash.md) |
| [DX-32E](https://github.com/wispsy/gitdx/issues/109) | Read-only linked-worktree layout | DX-03, DX-10 | Selected; [reader API](linked-worktrees.md) |
| [DX-32F](https://github.com/wispsy/gitdx/issues/110) | Read-only gitlinks and submodule metadata | DX-09, DX-13 | Selected; [inspection API](submodules.md) |
| [DX-32G](https://github.com/wispsy/gitdx/issues/111) | Cone sparse checkout with a full index | DX-05, DX-09, DX-17 | Separate index/layout policy |
| [DX-32H](https://github.com/wispsy/gitdx/issues/112) | Read-only attribute resolution | DX-09, DX-14 | Selected; [resolver API](attributes.md) |

The Project issues own readiness and detailed acceptance. DX-32 completion means
that contracts and follow-up issues exist; it does not complete these features.

## DX-32A: Single-commit cherry-pick

Select one existing commit with exactly one parent and an explicit expected
destination HEAD. Use the source parent tree as base, destination HEAD as ours,
and source tree as theirs. Preserve destination-only changes and reuse bounded
merge conflict rules. Root/merge commits, sequences/ranges, automatic rename
heuristics, fast-forward reuse and dirty-index no-commit accumulation are outside
the first profile. Empty source changes or redundant results stop before apply.

Apply prepares index/worktree and dedicated replay state while HEAD stays at its
captured tip. Native stage 1/2/3 entries and operation-specific conflict labels
identify base/ours/theirs. A separate finish requires the selected source and
expected HEAD, explicit resolved confirmation, a stage-0 index and caller-chosen
author/committer/message. It creates one commit parented by the destination tip
and updates only that destination with compare-and-swap. Source history and refs
are preserved. A resolution that becomes empty stays pending for explicit abort;
the first profile neither skips it silently nor creates an empty commit.

Use an operation-specific persistent state and journal extension, with guarded
abort of clean or explicitly discarded tracked resolutions. Ordinary commit,
merge, reset, checkout and another replay must refuse pending replay state.
Native conflict staging may assist resolution; native commit/continue/abort is
not a recovery interface for the private journal.

Fixtures compare trees, index stages and single-parent topology with
[native cherry-pick](https://git-scm.com/docs/git-cherry-pick), including divergent
destination edits, binary/type/delete conflicts, detached HEAD, stale inputs,
empty/root/merge refusal and interruption at begin/finish/abort publication.
Commit IDs are compared only when all metadata is deliberately identical.

## DX-32B: Single-commit revert

Select one existing single-parent commit and an explicit expected destination
HEAD. Reverse its change using the selected commit tree as base, destination
HEAD as ours, and its parent tree as theirs. Do not reset the destination to an
old tree or require the selected commit to be the current tip. Apply, finish,
abort and recovery reuse the replay lifecycle, while preserving a distinct
revert operation identity and conflict labels.

Completion creates one new commit parented by the old destination HEAD, with
explicit identities/message and exact expected-old publication. It never removes
existing history. Initial empty/root/merge inputs, sequences and dirty-index
accumulation are refused; reverting merge commits needs an independently
selected mainline contract. Resolved-empty handling matches DX-32A.

Compare with [native revert](https://git-scm.com/docs/git-revert) for tip and older
commits, unrelated destination edits, repeated/empty effects and conflicts.
Exercise stale publication and every replay recovery boundary in both hashes.

## DX-32C: Linear rebase

The selected [new-branch implementation](rebasing.md) preserves the entire
source checkout, uses independent conflict-path object choices, and checkpoints
verified completed mappings in a dedicated version-1 state file. Preserve-author
and stop-on-empty policies are explicit. A conflict leaves later mapping targets
pending until a resolution is reviewed; final publication requires the complete
mapping. Existing branch replacement and shared-history rewriting remain
outside this selection. The original design boundary follows.

First specify an explicit upstream boundary, destination base, ordered bounded
single-parent commit list, expected source tip, author policy and empty-commit
policy. Preview the full old-to-new mapping and final target ref. Reject merges,
replacement/graft/shallow histories, interactive instructions, exec commands,
autosquash and automatic remote/ref updates. No implicit shared-history rewrite
is authorized by selecting this feature.

The initial proposal publishes a separate caller-selected new branch after all
translated commits verify. Replacing an existing branch requires a separately
reviewed exact-ref rewrite plan and caller authority, with a durable recovery
anchor. Resumable progress records verified completed steps and the current
conflict; restart cannot replay a completed step or reinterpret changed inputs.
Abort preserves the original tip and refuses unknown edits. Original signed
objects remain intact; replacement commits do not carry their signatures.

Use [native linear rebase](https://git-scm.com/docs/git-rebase) fixtures with
explicit metadata. Verify trees/parents/mappings, conflicts, selected empty
handling, source preservation, bounded sequences and interrupted step/final-ref
publication. Recovery and compatibility evidence must precede rewrite support.

## DX-32D: Tracked-only stash

The selected [tracked-only stash profile](stash.md) implements capture,
inspection, clean-checkout apply, and separately reviewed exact-entry drop.

Start with explicit capture, inspect and apply plans for tracked index/worktree
changes. Use native stash commit topology to retain the original HEAD, staged
tree and working tree separately. Capture must durably publish the stash object
graph, `refs/stash` and its reflog before cleaning reviewed tracked paths.
Ref/reflog/index/worktree effects need a coordinated journal extension; existing
reset recovery alone cannot establish this ordering.

Apply selects an exact stash identity and explicit index-restoration behavior,
protects intervening staged/working/untracked content and retains the stash on
success or conflict. Drop is a separately reviewed exact-entry mutation; pop,
automatic expiry, untracked/ignored capture, pathspec selection and external
helpers remain outside the first profile. No cleanup may delete untracked data.

Compare with [native stash](https://git-scm.com/docs/git-stash) topology and
tracked-only save/apply, including distinct staged/unstaged content, deletes,
binary/mode changes, reflog contention and interrupted save/clean/apply. Recovery
must never clean the sole durable copy or drop an unresolved stash.

## DX-32E: Read-only linked worktrees

Introduce an explicitly selected reader for an existing native linked-worktree
layout. The caller identifies the trusted common root; validate the gitfile,
per-worktree directory, `commondir` relationship, ownership and bounded paths
without weakening ordinary repository discovery. Route object storage/shared
refs to the common directory and HEAD/index/operation state to the selected
worktree. Implement the native per-worktree ref exceptions explicitly.

The first profile inspects layout, objects, refs and history only. It creates,
moves, repairs, prunes and deletes no worktree; index/ref/worktree mutation stays
refused until separate locking and lifecycle contracts exist. Read-only opening
must not silently make existing mutation APIs available. Worktree-specific
configuration needs explicit validation or early refusal.

Fixtures from [native worktree](https://git-scm.com/docs/git-worktree) cover
shared and private refs, different HEADs, moved/missing paths, locked entries,
foreign common roots, redirected paths and malformed configuration. Snapshot
the fixture before/after inspection to prove it remains unchanged. Lifecycle
and cross-worktree writer recovery are future contracts.

## DX-32F: Gitlink and submodule inspection

Expose bounded read-only tree gitlinks and explicitly selected `.gitmodules`
metadata. Retain exact gitlink OIDs and byte paths; validate the supported config
encoding and path/name correspondence without treating a gitlink as a local
blob/tree or requiring its commit to exist in the superproject object store.
Reject ambiguous/escaping metadata; never follow repository-supplied module
paths or URLs implicitly. Diagnostic representations must omit credential values.

Inspection does not initialize, recurse into, update, absorb, deinitialize or
delete a module, change `.git/config`, fetch a URL or select credentials. Existing
staging/checkout/merge refusal for unsupported submodule states remains explicit.
Future module mutation needs independent per-repository authorization/recovery.

Compare with [native submodule layouts](https://git-scm.com/docs/gitsubmodules)
and raw tree/config inspection in both hashes: uninitialized, old-form, nested,
missing and hostile metadata fixtures. Assert no network, child repository
opening or fixture changes. Read-only inspection has no apply/recovery step.

## DX-32G: Cone sparse checkout

Propose an explicit single-worktree cone directory selection with a full index.
First extend the index codec for version 3 and the exact extended skip-worktree
flags required by native fixtures; sparse-directory indexes, split indexes and
version 4 remain separate. Read-only linked-layout evidence does not authorize
sparse mutation in linked worktrees.

Preview config, `info/sparse-checkout`, index flags and materialized path changes
as one bounded plan. A sparse-absent tracked path is not a deletion. Existing
files outside the cone, dirty tracked files and untracked obstructions must be
protected; changing a cone cannot silently delete them. Journal extensions must
cover configuration and sparse metadata before changing paths, with complete
rollback/reapply fixtures. Every affected status/add/checkout/reset/merge API
must honor the selected profile or refuse it before mutation.

Compare with [native cone checkout](https://git-scm.com/docs/git-sparse-checkout)
using `--no-sparse-index`: root files, nested cones, skip bits, materialized
outside-cone edits, transitions and config/index corruption. Exercise the selected
POSIX/Windows path profiles and every config/index/worktree recovery boundary.

## DX-32H: Attribute resolution

Start with a bounded read-only matcher over an explicitly selected worktree,
index or tree attribute view and repository-local info attributes. Preserve the
four native states (set, unset, value, unspecified), per-attribute last-match
precedence, directory precedence and the selected source's fallback semantics.
Specify supported byte patterns/quoting and built-in macros; refuse unsupported
custom macros and syntax rather than treating them as approximate matches.

Keep the current limits of 1 MiB per file, 10,000 rules and 4,096 bytes per rule,
and add aggregate source-byte, traversal and match-work budgets. No implicit
system/global attribute files, custom drivers, filters, text/encoding conversion
or working-byte changes are selected. An inspection result does not relax the
current mutation allowlist; conversion needs its own later contract and fixtures.

Compare with [native attributes](https://git-scm.com/docs/gitattributes) through
`git check-attr --stdin -z`, including nested overrides, binary macro, explicit
unspecified states, missing-source fallback, raw paths and malformed/budget
cases. Verify source snapshots and blocked helper calls. Inspection has no
mutation or recovery step.
