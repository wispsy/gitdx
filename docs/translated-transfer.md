# Experimental translated peer transfer

[DX-31](https://github.com/wispsy/gitdx/issues/31) selects a one-way,
create-only transfer of one direct branch or tag to an owner-controlled local
Gitdx peer. The caller supplies a completed [DX-30 migration](migration.md)
and selects the original object format on the receiving peer. The peer offers
`gitdx-translated-push/1`, the accepted source format, its native object format
and its repository identity. Planning and delivery check this exact offer.

The sender verifies the completed migration against the selected backup, then
sends a full pack in the receiver's native format. The receive pipeline
compares the validated closure's SHA-256 fingerprint with the reviewed
translation before publishing the ref. The original repository, backup and
migration are read-only inputs. The receiver uses bare files-ref storage and
keeps other writers quiescent during transfer and any journal recovery.

The strict DX-30 policy refuses signed objects, mergetags and gitlinks in the
selected graph. The provenance record identifies the original and translated
root IDs, the verified source backup receipt and the accepted graph fingerprint.
It records the relationship between the IDs and supplies no signature or
authenticated identity. Existing refs, including refs already at the offered
ID, require a matching transfer receipt for an idempotent retry. Updating or
deleting an existing ref is outside the create-only profile.

Before accepting the pack, the peer persists the reviewed mapping as pending.
It completes the mapping after verifying the published ref and graph. A known
pack or ref rejection retires the pending mapping. A lost acknowledgment or
interrupted publication leaves recovery evidence. Retrying the exact plan
recovers a matching ref journal if present, retries a rolled-back creation,
or finalizes the receipt for a verified ref that already committed. Corrupt
receipts, foreign journals, changed peers and unexpected ref values require
inspection. Verified objects may persist after a failed ref publication.

## Qualification

Exercise SHA-1 to SHA-256 and SHA-256 to SHA-1 against the selected local peer.
Verify destination refs and graph bytes using native Git in the destination
format. Record ordinary stock Git and ordinary Gitdx push outcomes separately.
The experimental capability is selected through the local API. Smart HTTP,
SSH and third-party peers need their own protocol and qualification.
