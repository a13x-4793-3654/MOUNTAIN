# Protocol 2 rollout and approval/password boundary

**Historical capability description, superseded by [protocol 3](PROTOCOL-V3.md)
for reservation/result provenance.** These approval/password semantics remain,
but a protocol-2 package is not integration-ready. Every new mutation now
requires the protocol-3 gate and bound receipt; old history stays readable only.

This is an implementation/runbook reference, **not deployment or AD delegation
approval**. Keep one connector, its existing protected local journal/HMAC key,
trusted mTLS and exact configured writable DCs. Pre-v2 artifacts are obsolete
for these workflows. Do not start an older release or grant WriteDacl/WriteOwner
to make a partially integrated UI work.

## Backend/native responsibilities

The backend must now verify `GET /v1/status` reports `protocol_version` exactly
`3` before any mutation and enforce the bound-result rules in the superseding
contract. It owns Entra authentication/provisioning, `directory_operator`
group-role assignment, Graph oid-to-immutable-on-premises-SID binding, persistent
admin approval requests/reviews/consumption, and encrypted one-time reset delivery.
Existing admin status is not a bypass of the operator role. The agent accepts
these decisions only from the allowlisted, chain-validated mTLS backend and
requires its actual authenticated MOUNTAIN actor UUID on every call.

`GET /v1/users/by-sid/{sid}` accepts canonical account SID text, checks the
selected pinned domain object's GUID/SID, searches only configured managed
subtrees for the exact binary `objectSid` and person/user filter, requires one
match, and checks the returned current SID again. It never uses UPN/email or
SID history to find a target. This native route returns full detail only to the
trusted backend; the public self-service API must project only its contract's
summary/version/DC fields and restrict operation-history access.

## Read-only preview and latest-data review

`POST /v1/users/{id}/preview-attributes` accepts exactly `expected_version` and
`changes`. It verifies the signed current-selection proof, scope, schema,
effective rights, values, multiplicity and explicit SD flags on a pinned
connection. It never calls journal Begin, submits LDAP, or consumes approval.
Password, confidential/write-only, special-action, unknown and readonly
attributes are rejected before proposal echo. Unreadable SD values cannot be
converted into an empty baseline.

The response is exactly:

```text
{user: UserDetail, changes: AttributeChange[],
 baseline_hash: lowercase SHA256 hex, requires_approval: boolean}
```

Names/typed values and unordered value lists are canonicalized. SD bytes are
projected to the selected components, retaining their protection/default/
inheritance control bits; unedited components cannot accidentally be applied.
The baseline binds domain GUID/SID, target GUID/SID, DN, affected current values
or selected SD components/flags, schema interpretation and requiredness.
It excludes DC FQDN, invocation, proof/expiry, process epoch and numeric local
USN. Accordingly equal meaningful data on another freshly reviewed DC can have
the same baseline; different affected data/schema/identity cannot.

The backend stores the canonical proposal and native baseline encrypted. Review
fetches a fresh detail and previews the stored proposal with that proof.
Different baseline means stale, not rebase. A matching baseline still requires
explicit latest-data review and an actor-bound review token. Approve-and-execute
atomically consumes persistent approval with the original operation ID before
calling native once. Never silently swap a rejected proof or resubmit an
uncertain operation. Ordinary non-SD changes retain ordinary confirmation.

## Native approval gate and audit

Every actual schema `security_descriptor` attribute, including custom ones,
requires native `approval_context` for the entire mixed batch. The context
contains three UUIDs: `request_id`, `requester_id`, `approver_id`.
`request_id == operation_id`; `approver_id == X-Mountain-Actor-Id`.
Requester and approver **may be the same person**. No distinct-reviewer rule
is imposed. Missing/invalid context fails before durable Begin or LDAP write.
The browser must never supply this context; the backend produces it only after
consuming the persistent approved review.

Normal schema/effective-right/value checks still apply. Approval cannot make a
backlink writable, permit an unknown attribute, authorize unselected SD flags,
or bypass protected scope. Partial custom-SD changes remain unsupported because
AD's SD control applies only to `nTSecurityDescriptor`; custom SD attributes use
whole-value flags 15. Unreadable/write-only proposals cannot be approved.

Writable owner flags are component permissions, not a promise that an arbitrary
owner SID can be assigned. With ordinary `WRITE_OWNER`, ownership is normally
limited to the gMSA's token user SID or an eligible owner-group SID. The
MOUNTAIN approver's identity is not an impersonated Windows token. Approval
does not override AD owner validation; a rejected owner remains a failed
operation, with no replacement SID or privilege-escalation fallback. Do not
grant `SeRestorePrivilege`/Domain Admin to make it work. This rollout does not
authorize SACL or AdminSDHolder changes.

Operation adds nullable `approval_request_id`, `requester_id`, `approver_id`.
Actor is the executing approver; journal preserves requester/approver IDs,
including self-approval, but no before/after values. Migration only adds missing
nullable columns and preserves old rows/digests/key. A matching original request
returns its stored outcome without new LDAP work even after expiry/restart/DC
switch. Global journal history remains readable while every DC is down.

## Password semantics and permissions

Self-service sends native only the server-bound target GUID, canonical
`subject_sid`, mutation fields, current password and new password. Browser
confirmation matching and Graph binding belong to the backend. Native checks
scope/SID/proof, enabled normal account, lockout/expiry and the target's Change
Password DACL before preparing and again at the submission boundary.

The target DACL check is additional protection: the LDAP caller is the gMSA,
not an impersonated target. SELF and applicable Everyone/group denies must not
be bypassed merely because the gMSA has reset privileges. Relevant conditional/
callback ACEs or OWNER RIGHTS semantics cannot be reconstructed safely from a
DACL/tokenGroups read and are rejected with `password_change_rights_unavailable`.
Unreadable or absent required metadata is also a refusal, not an assumption
that password change is allowed. This does not manufacture a Windows user
token or claim to replace AD's final policy/access decision.

The request shape follows Microsoft's [LDAP password-change/reset guidance](https://learn.microsoft.com/en-us/troubleshoot/windows-server/active-directory/change-windows-active-directory-user-password).
Atomic ordered Modify semantics are specified by [RFC 4511 section 4.6](https://www.rfc-editor.org/rfc/rfc4511#section-4.6).
These references explain protocol behavior; isolated tests are not a claim that
the live domain's policy, delegation, replication or certificate environment was exercised.

Native submits exactly one ordered DELETE old quoted UTF-16LE `unicodePwd`,
ADD new quoted UTF-16LE `unicodePwd` ModifyRequest. A wrong old password,
permission denial, history/minimum-age/complexity policy rejection is final;
there is no privileged-reset substitute, credential probe or cross-DC retry.
LDAP rejection is a generic failed operation; missing/uncertain response is
unknown. Neither password is returned or stored; both byte buffers remain live
through native completion and are cleared afterwards.

`pwdLastSet=0` (change required) and the computed `PASSWORD_EXPIRED` flag are not
account expiry or disabled state. A correct temporary reset password must be
sent as the old DELETE value in the same genuine password-change request.
Native never binds as the target user, so an ordinary sign-in refusal such as
password-change-required is not a prerequisite for this flow. Disabled/locked/
account-expired state and actual Change Password denies still block it. A wrong
temporary value or policy rejection cannot trigger a probe, reset substitute or
second-DC attempt. Replication lag can still cause rejection on a different
replica; do not test the password against other DCs to work around it.

Assisted reset accepts a backend-CSPRNG value only, never browser plaintext.
The backend must reject own-target reset and uncertain identity binding. The
agent submits one ModifyRequest with `unicodePwd` REPLACE and `pwdLastSet`
REPLACE `"0"` in that order. LDAP Modify is atomic: success confirms both;
rejection does not trigger a second action; a transport timeout is unknown,
not partial success. No separate post-reset write/readback or compensation
exists. The gMSA needs the scoped Reset Password extended right and `pwdLastSet`
write permission; neither is granted automatically. Never-expire accounts
are refused because the helper cannot promise forced next-logon change without
altering additional account policy. The agent never clears that flag silently.

Operation action is `password_change` for own-password change and `password`
for assisted reset. New reset audit attribute names include `unicodePwd` and
`pwdLastSet`; historical pre-v2 records listing only `unicodePwd` are not evidence
of forced next-logon change. The native reset request digest preserves the
legacy byte layout so old operation IDs cannot trigger another reset.

Generated values are not returned by this service. Only the backend's encrypted
bounded vault may reveal a definitively successful value once to its original
initiating operator. Lost reveal responses, expired ciphertext and unknown
native outcomes never authorize another reset.

## Operator checkpoint

Before any separately approved rollout, review all three layers together,
protocol/serializer fixtures, local isolated tests and additive database
migrations. The Windows installation preparation must remain held until the
parent approves the integrated release, role mapping and scoped delegation.
PKI verification alone does not authorize deployment or AD write rights.
Keep protected code read-only to the gMSA and only the local journal writable.
Do not clear existing journal/key, broadly grant domain/OU control, run as Domain
Admin, install on a DC, or execute acceptance writes against real users.

After a separately authorized start, use authenticated backend read-only status,
SID/detail/preview and global-history checks first. Preview's POST is read-only;
its 409/503 response is not an unknown mutation. Never retry a mutation after
an ambiguous transport failure; inspect only the original operation ID.
