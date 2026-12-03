# Quarantined receive transactions

Coordinated receive can select read-only `ReceivePolicy.ref_guards` containing
`RefGuard(name, expected)` records. These refs are locked with the mutation
targets and checked before publication without being written or journaled.
Changes and guards share the 256-ref bound; uncoordinated receive refuses guards.
[Bare merges](bare-merges.md) use this to preserve the reviewed source tip.

Current source provides `Repository.receive(commands, pack, policy=policy)` for
an explicitly selected bare repository and native-format `PushCommand` records.
Authentication belongs to the caller. The default selects trusted local storage;
[explicit untrusted ingestion](ingestion.md) selects SHA-256-only Linux descriptor
confinement and additional validation/allocation limits. The published 0.1.0a1
preview predates this receive API.

```python
from gitdx import PushCommand, ReceivePolicy

command = PushCommand(b"refs/heads/main", expected_old, new_commit)
result = destination.receive((command,), complete_pack,
                             policy=ReceivePolicy())
```

Select an explicit `ReceivePolicy`. Defaults allow creation and fast-forward
branch updates, and refuse deletion, branch rewinds and tag replacement.
`allow_deletes`, `allow_non_fast_forwards` and `allow_tag_replacement` opt into
those operations; configured `receive.denyDeletes`/`denyNonFastForwards` remain
restrictions. Branches must target commits. Only portable, bounded names under
`refs/heads/` and `refs/tags/` are supported; symbolic destinations, aliases and
overlapping names are refused. A batch with any non-deletion target supplies a
complete non-thin pack, including when objects already exist. Delete-only
batches supply no pack.

`object_check(oid, raw)` returns a boolean for every validated incoming/reachable
object. `ref_check(view, command)` returns `None` to allow or 1–128 printable
ASCII bytes describing refusal. These are trusted Python callables selected by
the application, never repository-configured code. They must not mutate storage
or return credentials in a reason. The view reads quarantined/existing objects
and provides bounded `is_ancestor(old, new)` without external Git. Ref policy is
checked before object promotion and again immediately before each ref CAS. A
native writer may still move the ref; expected-old comparison remains mandatory.
Local transport now uses this same intake and publication implementation.

`publication_guard(view, commands)` optionally returns a trusted context manager
for host-owned authorization/catalog exclusion. The engine enters it after
complete validation and immutable object promotion, before acquiring ref locks,
and retains it through final policy checks and all ref publication. Coordinated
mode rechecks `ref_check` inside the ref locks while this context remains active.
This gives hosts a consistent catalog-then-ref lock order and lets revocation,
grants and policy revisions serialize with a push. Refusal/cancellation releases
the context and quarantine; context-exit failure retains any already committed
ref outcomes in `ReceiveInterrupted`. Context factories are application-selected
Python code, never repository hooks. They must not mutate Git storage. Hosts
must still recheck time-dependent expiry inside final policy callbacks.

All supplied objects, including objects outside selected tip closures, undergo
connectivity and kind validation. Commit parents, trees, blobs and annotated tag
targets must be complete and type-consistent. Gitlinks refer to another
repository and do not require its objects locally. Bounded REF/OFS deltas are
accepted only with bases inside the pack. Configured hooks, proc-receive and
native fsck requirements are refused without execution.

`ReceiveLimits` selects `TransferLimits` (pack expansion, object count/size,
delta work, wire bytes, ref count and deadline), `PackWriteLimits` for the full
graph (objects, edges and total bytes), and a quarantine file-byte budget.
`IngestionLimits` and `FilesystemLimits` add untrusted-profile bounds.
Cancellation is checked throughout intake, graph reads, promotion and between
ref updates. Quarantine disk accounting includes its receipt and compressed
object bytes; filesystem allocation/metadata is outside that byte count. A
single bounded object in the trusted profile can temporarily exceed the budget before its size check;
no ref is published on that failure. These are per-operation bounds, not a
global repository disk quota or an interruptible operating-system I/O deadline.

Each quarantine records its directory/root identity and a private receipt.
Replaced/foreign storage is neither promoted nor recursively deleted. No
automatic orphan adoption occurs. Caller-owned directories and controlled
ancestors remain required; static identity checks do not provide a sandbox
against hostile concurrent path replacement. Cleanup failure leaves private,
unreferenced storage and sets `cleanup_pending` and a safe exception class name.
An owning live quarantine may retry `cleanup()`; unknown orphans require owner
inspection.

Verified immutable objects publish before refs. Rejected ref proposals can leave
verified unreachable objects when another proposal was accepted or publication
was interrupted. `ReceiveResult` records unpack success, received/promoted
counts, cleanup state and per-ref `accepted`/`rejected` outcomes. `ReceiveRejected`
carries an invalid pack/graph/object-policy result before any ref publication.
`ReceiveInterrupted` carries completed outcomes, `not-attempted` refs and an
`unknown` ref when publication may have occurred before an error. Do not infer
rollback from an exception or retry an unknown outcome blindly. Promoted counts
are completed write calls, including existing objects, not a new-object count;
an interrupted write may have published one additional immutable object.

The default profile performs independent single-ref CAS. A stale/locked ref can be
rejected while another is accepted. `atomic` is always false; local discovery
does not advertise atomic. Select `coordinated=True` for
[all-value files-ref CAS and explicit journal recovery](ref-transactions.md).
`result.ref_transaction` retains its receipt, pending recovery and retired
cleanup path. Coordinated mode still refuses `atomic=True` and cannot promise
atomic multi-ref visibility to native readers.
