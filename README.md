<table>
  <tr>
    <td><img src="https://raw.githubusercontent.com/wispsy/gitdx/main/docs/assets/gitdx-avatar.png" width="75" alt="" /></td>
    <td>
      <h1>gitdx</h1>
      <a href="https://pypi.org/project/gitdx/"><img src="https://img.shields.io/pypi/v/gitdx" alt="PyPI" /></a>
      <a href="https://pypi.org/project/gitdx/"><img src="https://img.shields.io/pypi/pyversions/gitdx" alt="Supported Python versions" /></a>
    </td>
  </tr>
</table>

Developer preview source: **0.1.0a3**. [Release history](https://github.com/wispsy/gitdx/releases)
records published versions; a version label on main does not establish publication.
[Preview notes](docs/releases.md) describe the selected scope, including bare
merge planning and guarded publication. Production qualification is unfinished. Hosted writes remain
SHA-256-only on qualified Linux storage; trusted local work and reads support
both native hashes. [Wispsy Releases](https://github.com/orgs/wispsy/projects/31)
tracks publication and current development.

A standalone, standard-library Python Git engine with Git-compatible storage and protocols.

Python 3.14+ · MIT

## Quickstart

```sh
python -m pip install 'gitdx==0.1.0a3'
gitdx init example-repo
gitdx -C example-repo status
```

[Capability reports](docs/qualification.md) distinguish implementation support
from explicitly selected, runtime-bound qualification evidence.
The [version-1 hosting API](docs/hosting-api.md) records the selected public
surface, durability/concurrency contracts, resource budgets and unsupported gates.
The native compatibility matrix covers source/wheel/sdist on Linux, macOS and
Windows, including same-format local/HTTP exchange and separate no-Git workers.

[Byte/tree diffs](docs/diffs.md) preserve byte paths, modes and content, with
bounded LF hunks, binary summaries and optional deterministic rename matching.

[Revision resolution](docs/revisions.md) selects explicit refs/OIDs, unambiguous
abbreviations, parent suffixes and typed tag peeling within traversal budgets.

[Push proposals](docs/push.md) select expected-old branch/tag updates and expose
per-ref outcomes through explicit local or smart-HTTP destinations. Atomic
requests require peer advertisement and consistent reports; local refs remain
independent transactions.

This preview includes [quarantined receive transactions](docs/receive.md) with
explicit object/ref policy, complete graph validation and interruption outcomes.
[Explicit ingestion profiles](docs/ingestion.md) retain trusted local SHA-1 and
SHA-256 support and select SHA-256-only untrusted receive on qualified Linux
storage. Host authorization and HTTP routing remain caller-owned.

[Coordinated ref transactions](docs/ref-transactions.md) validate every expected
old value under deterministic locks, with explicit prepared/committed recovery.
Native readers can observe intermediate values; atomic visibility is refused.

[Configuration policy](docs/configuration.md) provides ordered Git values,
quoting/continuations and explicitly confined include inspection.

[Commit/history](docs/history.md) builds staged trees with explicit identities
and expected-HEAD publication, plus bounded parent-order history and ref listings.

[Two-parent merge plans](docs/merging.md) provide bounded
text merges, conflict index stages, explicit commit resolution, guarded abort
and process-interruption recovery.
[Bare merge plans](docs/bare-merges.md) share the same content rules and select
Git-default, fast-forward-only, no-fast-forward and squash parent topology,
producing complete in-memory packs without changing repository state.
Explicit publication reuses verified receive and locks both reviewed branch
tips while changing only the destination.
[Reset/restore plans](docs/reset-restore.md) separate ref, index and worktree
effects, with explicit discard and the same guarded recovery.

[Single-commit cherry-pick and revert](docs/replay.md) add pure bounded plans, conflict
staging, explicit single-parent completion and guarded abort/recovery.
[Read-only linked-worktree inspection](docs/linked-worktrees.md) explicitly selects
a trusted common directory and routes shared/private refs without writable handles.
[Advanced operation contracts](docs/advanced-operations.md) track rebase,
stash and sparse checkout
as separate follow-ups.
[Read-only gitlink inspection](docs/submodules.md) retains raw paths and IDs,
with separately selected inert `.gitmodules` metadata.
[Read-only attribute resolution](docs/attributes.md) selects local source views,
preserves native states and precedence, and applies no byte conversion.

[Pack writing](docs/pack-writing.md) validates selected object closures and emits
native-format non-delta packs with v2 indexes, without a Git runtime.

[Safe checkout](docs/checkout.md) provides reviewable plans, protected untracked
content, explicit tracked overwrite and guarded journal recovery.

[Protocol framing](docs/protocol.md) adds bounded packet/sideband streams,
v0/v1 discovery and v2 command boundaries with explicit same-format negotiation.

[Upload-pack sessions](docs/upload-pack.md) provide bounded read-only v0/v1/v2
discovery and complete-pack fetch responses for an already authorized host.

[Fetch/clone](docs/transfers.md) uses explicit local or smart-HTTP transports,
private object quarantine, validated graph closures and expected-old tracking
refs. HTTPS verifies certificates; authorization is explicitly selected.

Development starts with the [implementation plan](IMPLEMENTATION_PLAN.md) and
[shared Project](https://github.com/orgs/wispsy/projects/30). The roadmap records
qualification targets; production hosting remains a later milestone.

Source development does not imply a published package or deployed service.

[Maintenance and backup](docs/maintenance.md) provide bounded bare-store fsck
plans, retain-all repacking, recoverable loose-duplicate pruning and verified
independent snapshots under an explicit writer-exclusion guard.

[Isolated graph translation](docs/translation.md) provides explicit unsigned
SHA-1/SHA-256 graph conversion with verified, persistent SQLite mappings.
Repository migration and cross-format transfer remain separate policies.

The initial Python API provides SHA-1/SHA-256 identities and byte-preserving
blob, tree, commit and annotated-tag codecs, without runtime dependencies or
calls to the Git executable:

```python
from gitdx import Blob, ObjectFormat

blob = Blob(b"hello\n").to_raw()
print(blob.oid())                    # SHA-1
print(blob.oid(ObjectFormat.SHA256)) # SHA-256
```

[Object contracts](docs/objects.md) describe byte handling and validation.
[Loose storage](docs/storage.md) adds bounded verified reads and atomic
publish-if-absent writes under an existing owner-controlled objects directory.
[Repository lifecycle and plumbing](docs/repositories.md) provide `init`,
`hash-object` and `cat-file`, with separately qualified staging and transfer APIs.

[Files refs](docs/refs.md) include packed refs, guarded deletion, explicit reflog
outcomes, validated single-ref compare-and-swap and
explicit unborn, symbolic and detached HEAD handling through `Repository.refs`.

[Read-only reftable storage](docs/reftable.md) selects native v1/v2 table stacks,
exact-case references and the same history interfaces. Its explicit local writer
adds atomic stack batches, log-preserving compaction and guarded recovery;
ordinary repository mutations retain the read-only default.

[Index v2 transactions](docs/index.md) expose format-aware staging snapshots
and exclusive, explicitly committed writes through `Repository.index`.

[Staging/status](docs/working-tree.md) adds explicit paths/removals, scoped
ignore rules and byte-oriented porcelain status without invoking Git.

[Indexed pack reading](docs/packs.md) provides bounded SHA-1/SHA-256 base-object
access and bounded iterative OFS/REF delta resolution; incoming transfer packs
also resolve deltas in private quarantine.

Run `uv sync --locked` and `uv run python -m unittest discover -s tests -v`.
Git is used only as a test oracle; `GITDX_REQUIRE_GIT=1` makes a missing oracle
an error. `uv run python scripts/check_distribution.py` checks isolated wheel
and sdist installations and runtime startup without Git on PATH.
