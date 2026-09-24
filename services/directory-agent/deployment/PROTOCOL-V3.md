# Protocol 3: immutable reservation and result provenance

This is an implementation contract, **not permission to install, start, enable,
delegate AD rights or perform live acceptance**. Existing `/v1` URLs, `dv1`
proofs, application authorization and protocol-2 approval/password semantics
remain. Public UI request/response shapes do not acquire native receipt fields.

## Before any possible mutation

The trusted backend must obtain authenticated native status with
`protocol_version == 3` before dispatching ordinary attributes, SD approval,
rename/move, reset or own-password change. Missing/default-1, protocol 2 and
unrecognized future versions fail closed. Do not discover incompatibility by
sending a mutation first. Read-only preview does not create a reservation.

For each immutable command reservation, generate one cryptographically random
RFC4122 UUIDv4 `submission_id` and persist it uniquely before a possible native
call. It is backend-generated, never browser-selected, operation-ID-derived,
time/payload-derived or password-derived. Existing encrypted generated-reset
material remains part of that same reservation. Never store self-passwords or
introduce password-derived correlation hashes.

Every native mutation includes this required non-null UUID alongside its
existing `operation_id`, `expected_version`, `confirmed: true` and action fields.
The backend's authenticated actor, target and approval consumption rules remain
unchanged. Approval consumption/reservation stays atomic before dispatch, not
after LDAP and not reopened by uncertainty.

## Durable native binding

An additive migration adds nullable `submission_id TEXT` and a unique index on
non-null values. The same durable Begin insertion stores identity, receipt and
request HMAC before any LDAP write. The v3 HMAC domain binds the receipt plus
the existing exact request serialization, actor, target and action. Existing
key, rows, digests and historical serialization remain; there is no receipt
backfill, history deletion, rekey or automatic resubmission.

| Condition | Native result |
| --- | --- |
| Missing/null/nil/non-v4/non-RFC4122 binding | 422 `invalid_request`, before prepare/journal/write |
| Existing operation ID with changed receipt or request digest | 409 `operation_id_conflict`, no conflicting write |
| Receipt already bound to another operation ID | 409 `submission_id_conflict`, no new row or write |
| Exact same-bound request | Stored outcome before new LDAP or proof-freshness checks; no replay |
| Pending record or uncertain native/result-persistence outcome | `unknown`, original receipt retained |

Operation POST/GET/list returns the **stored** `submission_id`, including failed,
unknown and `write_not_submitted` results, never a receipt echoed from a
conflicting request. Legacy rows omit/null the receipt and stay readable through
GET/list; new missing-binding POSTs cannot invoke old digest matching.

## Verify results, not just operation IDs

On immediate POST responses **and** original-ID GET reconciliation, the backend
must require matching non-null submission ID, operation ID, actor, target and
action before terminal success, successful approval or one-time password reveal.
Require exact protocol-3 support for authoritative bound reconciliation too.
Use internal native Operation/Page types and explicitly strip receipts from
public operations, history, nested reset and approval responses.

An old native reset success may belong to an operation ID for which the backend
has no reservation. If a new reservation reuses that ID with a different
generated secret, native rejects it. A lost conflict response followed by GET
still returns the **old** receipt (or legacy null), not evidence that the newly
generated secret was applied. Attribute names, actor/target/action and timestamps
cannot establish this provenance.

A definite authenticated rejection on the only attempted call can be recorded
as not submitted. After a call may have submitted, missing/legacy/mismatched
receipts remain unknown and non-revealable. This includes mismatched failed or
`write_not_submitted` results; native 404 likewise cannot erase uncertainty.
Never adopt a returned receipt, regenerate a nonce/secret/operation ID, retry on
another DC, roll back rights or resubmit automatically.

Repeated self-password POST refusal remains a backend requirement. Retaining
the original reservation permits result lookup only, not retaining/hashing
passwords or replaying a write. Native duplicate suppression is an additional
safety layer, not permission for the backend to retry.

## Release and acceptance boundary

Native isolated regressions cover every mutation family, old success with new
reservation, explicit/lost conflict, invalid UUIDs, bound outcomes, unique-index
races, additive legacy migration, restart and no replay. The full suite also
retains schema, failover, retirement and both-password buffer-lifetime coverage.
Actual serializer fixtures include every family and legacy receipt omission.
They use synthetic data and do not establish live AD behavior.

Coordinated backend acceptance must separately cover durable real-PostgreSQL
reservation/concurrency, immediate/reconciliation matching, pre-dispatch version
gates, unchanged public projections and non-revealability of never-applied
passwords. Passing older protocol-2 tests or possessing its ZIP is insufficient.
Keep frozen old packages/preflight helpers intact; their pinned hashes do not
authorize a new application package. A separately approved local service-logon
right addition does not lift installation/start/AD-write or production holds.
