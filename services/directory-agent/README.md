# MOUNTAIN Windows directory agent

An ASP.NET Core **.NET 10 LTS Windows service** for managing attributes of **existing AD user objects only**. It has no public UI, user login, LDAP-password configuration, group/OU/computer management, arbitrary command endpoint, or user creation/deletion endpoint.

The authenticated MOUNTAIN backend is the sole API client. Protocol **3** delegates application authorization to that trusted backend: active Entra users may change only their own server-bound AD password; `directory_operator` is required for ordinary management; existing MOUNTAIN admins approve security-descriptor changes. Admin status alone is not an operator bypass. The backend must retain its verified tenant/oid, active-user and session/CSRF checks, resolve self identity through trusted Graph `onPremisesSecurityIdentifier`, and persist approval/reveal workflows. The agent trusts these decisions **only after a mutually authenticated TLS connection** from an explicitly allowlisted backend certificate. Every call also requires `X-Mountain-Actor-Id: <authenticated-local-user-UUID>`. The service's gMSA identity, not that UUID, authenticates to AD. Do not expose this API to browsers or share the backend private key with users.

**No deployment is performed by this repository.** The live application may be newer than this branch. Build and isolated tests do not authorize deploying this branch or overwriting production. See [deployment prerequisites and operator steps](deployment/README.md).

## Build and isolated tests

Run from the repository root on Windows with a supported .NET 10 SDK:

```powershell
dotnet build .\services\directory-agent\src\DirectoryAgent\DirectoryAgent.csproj -c Release
dotnet test .\services\directory-agent\tests\DirectoryAgent.Tests\DirectoryAgent.Tests.csproj -c Release
```

Tests use in-memory fake LDAP sessions, temporary local SQLite journals, generated ephemeral test certificates and ASP.NET TestServer. They do not contact a DC, use a production database, modify the Windows certificate store, reset real passwords, or install/start a Windows service. TestServer substitutes an already-authenticated TLS connection; separate certificate tests exercise native chain building with **test-only custom trust**, EKU, fingerprint, expiry and TLS-error checks. Production uses Windows machine trust, not that custom trust.

The production build references `Microsoft.Extensions.Hosting.WindowsServices`, `System.DirectoryServices.Protocols` and `Microsoft.Data.Sqlite`. A direct patched native SQLite dependency replaces the vulnerable native version otherwise selected transitively. The service runs only on Windows and uses the process token with `AuthType.Negotiate`. LDAPS uses only explicitly configured DC FQDNs on port **636**. Native certificate/hostname validation remains enabled; referrals, automatic reconnect and application write retries are disabled.

## One connector, multiple DCs

Run **one Windows connector instance with one protected local journal**. This is DC failover, not connector HA, a distributed journal, or a cross-DC transaction.

Configure ordered `DomainControllerFqdns` (1..8 distinct exact DC FQDNs). The legacy `DomainControllerFqdn` is accepted only when the list is absent; setting both is rejected. Multiple DCs require `ExpectedDomainGuid`, the GUID of the **domain naming-context object**, not an OU, DC computer or NTDS Settings object. A domain GUID pin is also recommended and supported with one DC.

Each connection is independently validated: trusted LDAPS; RootDSE `dnsHostName` matching the chosen FQDN; `isSynchronized`; non-RODC NTDS metadata; nonempty NTDS `invocationId`; domain naming-context GUID matching the configured pin; and every managed base belonging to that domain and resolving to an allowed container. Aliases/IPs/global-catalog/RODC endpoints are not supported. Misconfigured/unhealthy candidates can be disqualified and a separately validated candidate tried; validation is never relaxed.

Selection is **sticky**. Initial selection follows configured order. After failure, a healthy fallback remains active even when the preferred DC recovers. There is no automatic failback/probing of the primary on every request. A controlled service restart starts preference evaluation again and invalidates outstanding snapshot proofs and user cursors.

Only recognized transport/timeouts/server-down/connect errors or read `busy`/`unavailable` conditions can restart a read on another candidate. Metadata/certificate-invalid candidates are disqualified. Explicit permission, credential, policy/schema, not-found and version-conflict rejections are **not** reasons to try another replica. A whole status request, user-detail read or first search page can restart before delivery; no partial schema, attribute/range values or pages are combined across DCs.

| Setting | Default | Accepted range / meaning |
| --- | --- | --- |
| `ConnectTimeoutSeconds` | 3 | 1..5; caller's native bind wait, clamped to remaining budget |
| `LdapTimeoutSeconds` | 5 | 1..120; each read is additionally clamped to remaining candidate/overall budget; also sets the one-shot write response timeout |
| `ReadBudgetSeconds` | 25 | 10..45; total selection and retrieval budget |
| `CandidateBudgetSeconds` | 10 | 5..20, no greater than total budget and greater than connect timeout |
| `CandidateCooldownSeconds` | 30 | 5..300; failed-candidate circuit cooldown |
| `SnapshotLifetimeSeconds` | 300 | 30..900; signed user-review proof lifetime |

At most one attempt per configured candidate occurs in a read. A failed candidate cannot consume the entire default 25-second budget while a fallback still has its normal 10-second slice available. Ordinary reads do not hold the selection lock. The companion backend timeout defaults to **60 seconds** (configurable 5..120); its dedicated nginx `/api/directory/` location uses **135 seconds** with `proxy_next_upstream off`, and the browser uses **150 seconds**. The outer limits leave room for the full backend configuration range; they are not LDAP deadlines or permission to retry writes.

Keep the backend timeout above the configured directory read budget and allow additional time for mutation preparation, final identity/version checks, one-shot submission and journal I/O. A five-second backend setting cannot accommodate the default 25-second read budget; conversely, a 120-second LDAP write timeout plus preparation can exceed even the maximum backend setting. Keep the default five-second LDAP operation timeout unless deliberately retuning the complete timeout chain. An HTTP timeout at any layer does not establish whether a mutation was submitted or committed.

**Native deadline limitations:** caller waits for bind/read work are bounded, but Windows LDAP/SSPI cannot safely be forcibly interrupted. Timed-out native work may finish later; its connection is retired, never reused, and disposed when the call completes. Work is bounded to 16 outstanding native bind/read calls and 64 live/retiring native connections; exhaustion returns a safe capacity error rather than starting unbounded tasks. This is not a claim that DNS, SSPI, certificate-revocation processing or native cleanup are killed at the deadline. Budgets cover directory selection/retrieval, not inbound TLS establishment, HTTP queuing/serialization or journal I/O.

An admitted mutation holds a submission/selection-transition guard through its **single** LDAP write. Healthy reads continue without that guard; changing the active selection waits for admitted writes and is still constrained by the read budget. Choosing a long write timeout can therefore delay failover and outlast the backend timeout; the default is five seconds. Native write uncertainty is journaled, never compensated or resent.

Native writes execute synchronously, never through the abandonable bind/read worker or a caller-side `WaitAsync`. A busy or retired native session rejects further calls, and concurrent disposal defers connection cleanup until its active native call returns. The operation coordinator ignores HTTP cancellation after journal reservation and only clears request/password byte buffers after synchronous submission returns. A native timeout after submission still means **unknown**: the DC may have applied the operation even though the local response wait ended. Late bind/read completion can only release resources and close its retired connection, not install a DC selection or resume a timed-out mutation.

## Exact HTTP contract

DTOs match the backend's **internal native** contract; protocol 3 adds an internal `submission_id` receipt which the backend must explicitly strip from unchanged public UI DTOs. JSON uses strict `snake_case` and rejects unknown/duplicate properties. Optional null response properties are omitted. UUIDs are non-nil dashed UUIDs; `submission_id` must additionally be RFC4122 UUIDv4.

| Method and route | Request | Response |
| --- | --- | --- |
| `GET /v1/status` | Actor header | `DirectoryStatus` with `protocol_version: 3`, active DC and failover/degraded flags |
| `GET /v1/users` | Optional `q`, `limit=50`, `cursor` | `UserPage` |
| `GET /v1/users/{GUID}` | Actor header | `UserDetail` |
| `GET /v1/users/by-sid/{sid}` | Actor header; exact canonical account SID | `UserDetail` |
| `POST /v1/users/{GUID}/preview-attributes` | `expected_version`, `changes` | Read-only `AttributePreview` |
| `POST /v1/users/{GUID}/attributes` | `UpdateAttributes` | `Operation` |
| `POST /v1/users/{GUID}/password` | `ResetPassword` | `Operation` |
| `POST /v1/users/{GUID}/password/change` | Mutation + `subject_sid`, `current_password`, `new_password` | `Operation(action=password_change)` |
| `POST /v1/users/{GUID}/rename` | `RenameUser` | `Operation` |
| `GET /v1/operations` | Optional `user_id`, `limit=50`, `cursor` | `OperationPage` |
| `GET /v1/operations/{operation_id}` | Actor header | `Operation` |

All responses, including failures, use `Cache-Control: no-store`. Unknown or repeated query parameters are rejected. Query length is at most 100 characters, limit is 1..100, and cursors are at most 4096 characters. Bodies must be uncompressed JSON, at most **2 MiB**, including streamed bodies. Each replacement accepts at most 5000 values of at most 1,048,576 characters; at most 200 distinct attributes can occur in one update. Attribute names cannot contain LDAP attribute options, `*`, or raw filter syntax.

Before a write is journaled, errors use HTTP 400/403/404/409/413/422/503 and **only**:

```json
{"error":{"code":"version_conflict","message":"The request conflicts with the current state."}}
```

Authentication failures are 401/403 when an HTTP response is possible. Missing/untrusted TLS client certificates normally fail the TLS handshake before HTTP. A missing/invalid actor is HTTP 400 `actor_id_required`. When no eligible validated candidate is available, status returns HTTP 503 `no_healthy_domain_controller`, never success. A spent deadline returns `failover_budget_exceeded`. `active_domain_controller` identifies the validated selected endpoint; `failover_enabled` means more than one DC is configured; `degraded` means a nonpreferred DC is active or a candidate has a known unresolved failure. Candidates not yet tried are not claimed to have been health-checked.

Client-certificate validation rejections emit one warning through category
`Mountain.DirectoryAgent.TlsClientAuthentication`, Windows Application source
`MountainDirectoryAgent`, event **7401** (`ClientCertificateRejected`). Fields are
restricted to the rejection reason, `SslPolicyErrors`, combined `X509ChainStatusFlags`
when inspected, and an optional numeric HRESULT. No certificate subjects, names,
fingerprints, certificate/key bytes, request headers, actor IDs, chain-status text,
or exception messages/objects are logged. Accepted certificates produce no diagnostic
event. Cryptographic or invalid-state exceptions are logged as codes and rethrown.
The category is not suppressed by the existing `Microsoft.AspNetCore` log filter.
These diagnostics do not change trust, allowlists, EKU/date checks, online revocation,
TLS versions, protocol 3, or HTTP responses. Failures before the application callback
may not produce event 7401; an absent event does not establish successful validation.
Standalone administrator chain checks do not prove acceptance by the running gMSA.
An existing sealed deployment is not updated by these source changes: replacement
and a controlled manual restart need separate approval, preserving its journal/key.

Every mutation requires a backend-generated `submission_id`, persisted once with its immutable reservation before any possible native call. This is not browser input or a password-derived value. After durable reservation, a write returns **HTTP 200 `Operation`**, with `succeeded`, `failed`, or `unknown`. A definitive LDAP rejection is `failed/directory_rejected`; a proven pre-submission refusal is `failed/write_not_submitted`; an uncertain submission or result-persistence failure is `unknown/outcome_unknown`. Operation records contain identities, stored `submission_id`, pinned `domain_controller`, action, attribute names, timestamps and safe status/code/message only. They never contain old/new values, passwords, signed proofs or LDAP exception bodies. Historical rows can omit/null their receipt or DC. A historical success without the exact reservation receipt cannot authorize a new success or password reveal. Reload the user after a bound success; do not assume the submitted values equal AD's normalized result.

| Safe failover/provenance code | HTTP / meaning |
| --- | --- |
| `dc_changed`, `dc_identity_changed` | 409; selection/process epoch or DC identity changed; reload and review |
| `snapshot_expired`, `snapshot_invalid` | 409; expired proof or invalid signature/target/configuration; reload and review |
| `no_healthy_domain_controller` | 503; no eligible validated candidate remains, including candidates cooling down |
| `failover_budget_exceeded` | 503; directory deadline or submission-transition wait exhausted; never a permission bypass |
| `service_capacity_exceeded` | 503; bounded native-call/connection resources exhausted |
| `directory_authentication_failed` | 503; terminal service identity/authentication failure, not the administrator's application role |
| `directory_access_denied` | 403; definitive directory read-permission rejection; no alternate-replica retry |
| `write_not_submitted` | 200 Operation, `failed`; journal reserved but no LDAP write began |

Existing validation, scope, attribute, cursor, journal, `version_conflict` and `operation_id_conflict` codes remain. Candidate-specific metadata/certificate diagnostic codes appear only in generic operator logs; they are not guaranteed public API codes. All API messages are safe generic text, never LDAP/provider diagnostics. `directory_rejected` and `outcome_unknown` remain the operation codes for definitive rejection and uncertainty respectively.

The approval/password workflows retain 403 `approval_required`, `approval_context_invalid`, `preview_unreadable_attribute`, `subject_mismatch`, `password_change_not_permitted`, `password_change_rights_unavailable`, `password_reset_not_permitted`; 409 `ambiguous_subject`; and 503 `invalid_directory_sid`. Existing 422 `unsupported_partial_sd_attribute` remains. `preview-attributes` is a **known read-only POST**: it never reserves an operation or writes LDAP, and its availability/proof failures must not be presented as uncertain mutations. Protocol 3 adds 409 `submission_id_conflict`; missing/invalid binding uses 422 `invalid_request`. The backend must require **exactly protocol 3 before dispatching every mutation**, rejecting missing, old and future versions. Immediate POST results and GET reconciliation must match receipt, operation, actor, target and action before any terminal success, successful approval or one-time reveal. See [protocol 3 reservation/result binding](deployment/PROTOCOL-V3.md) and retained [approval/password semantics](deployment/PROTOCOL-V2.md).

## Schema-driven attributes, not a profile allowlist

Each user-detail read and mutation discovers the schema through RootDSE `schemaNamingContext`, reads `attributeSchema`/`classSchema` metadata, and reads the user's `allowedAttributes`, `allowedAttributesEffective`, `objectClass` and `sDRightsEffective`. Inherited and auxiliary class mandatory attributes are included. All eligible custom and standard user attributes are considered; there is no fixed editable-field allowlist.

`systemOnly`, constructed, backlink, unknown/inapplicable, and not-effective properties are rejected with technical `readonly_reason` metadata. `memberOf` is a backlink and cannot be edited; this agent never modifies a group to change membership. AD remains the final authority for schema rules, server-side business constraints and ACL enforcement.

Values are requested explicitly by safe attribute name, never with `*`/`+`. Known credential/password names, conservative credential-name patterns and **any schema attribute with `searchFlags & 0x80`** are not requested at all. Their metadata contains `value_state: "write_only"` and `values: []`, including confidential custom attributes. A writable confidential property can still be set or cleared. `unicodePwd` is never readable and is writable only through the password route. An unavailable security-descriptor read is explicitly `write_only`; it is not silently discarded as unsupported.

| Contract syntax | Wire value inside `values: list[str]` |
| --- | --- |
| `text` | Unicode text; schema size and printable/numeric/IA5 restrictions are checked |
| `integer` | Signed 32-bit decimal string |
| `large_integer` | Signed 64-bit decimal string, including FILETIME-valued AD large integers; never a JSON number |
| `boolean` | `"true"` or `"false"`; encoded as LDAP `TRUE`/`FALSE` |
| `time` | LDAP generalized time, e.g. `20260917060000.0Z`, or UTC-time syntax `260917060000Z` when declared by the schema; ISO-8601 input is not substituted |
| `dn` | A parsed LDAP distinguished name, not an endpoint or LDAP URL |
| `oid` | Numeric OID or LDAP schema descriptor (for example `user` in `objectClass`); AD resolves descriptors |
| `binary` | Canonical standard base64, no data-URL prefix, whitespace or lossy UTF-8 conversion |
| `sid` | Canonical `S-1-...` SID text; encoded as SID bytes |
| `dn_binary` | `B:<hex-character-count>:<hex>:<DN>` |
| `dn_string` | `S:<character-count>:<string>:<DN>`; the embedded string may contain colons |
| `security_descriptor` | Base64 self-relative Windows security descriptor bytes, validated with `RawSecurityDescriptor`; explicit component flags required |

Unrecognized/legacy binary schema syntaxes retain **lossless base64 LDAP bytes** and can be replaced when effective rights permit. This is not a structured editor or a claim to understand every legacy binary object's semantic constraints; AD validates them. Integer ranges are numeric; text/binary ranges are per-value character/byte lengths. Multi-valued replacements are complete values, not deltas; an empty list deletes that attribute and cannot remove a required attribute.

`range_lower`/`range_upper` are discovered AD schema metadata, not synthesized
intrinsic type limits. Missing bounds remain absent; `large_integer` values are
still validated as signed 64-bit decimal strings. Microsoft documents
[rangeLower](https://learn.microsoft.com/en-us/windows/win32/adschema/a-rangelower)
and [rangeUpper](https://learn.microsoft.com/en-us/windows/win32/adschema/a-rangeupper)
as [Enumeration/System.Int32](https://learn.microsoft.com/en-us/windows/win32/adschema/s-enumeration),
whose normal metadata values are exactly representable by browser numbers.
The serializer fixture's `customCounter` deliberately supplies synthetic
full-int64 numeric bounds to exercise the wider DTO/precision edge; those bounds
are not observed AD schema data or defaults emitted by native discovery.
Its int64 attribute value remains an exact string. Browser refusal to edit
unsafe numeric range metadata is intentional: do not round or discard genuine
constraints. Any genuinely narrower unsafe bounds would need an explicitly
agreed lossless contract before editing, not silent validation relaxation.

All LDAP range fragments are fetched and checked for contiguous coverage. If the object changes during a read, the agent returns HTTP 409 rather than presenting a mixed-version snapshot. It never treats the initial `attribute;range=0-1499` fragment as the whole value. A full attribute over 100,000 values or an aggregate full-value fetch over 16 MiB returns HTTP 413 instead of truncation. Serialized JSON replies are additionally capped at **8 MiB**, matching the backend proxy's limit; base64 and JSON escaping count toward that limit. Oversized replies return HTTP 413 `directory_result_too_large` before any partial JSON is sent. The request contract's 5000-value replacement limit still applies even when a larger complete attribute is readable.

### Security descriptors

Every attribute whose **actual schema** syntax is `security_descriptor` requires a trusted backend `approval_context` on the attribute mutation. One SD change makes the entire mixed batch approval-gated. The context has nonempty `request_id`, `requester_id`, `approver_id`; request ID must equal operation ID and approver must equal the authenticated actor header. **Self-approval is allowed.** This validates the trusted backend's decision, not a browser assertion: the backend must durably consume a real approval and submit exactly the latest reviewed immutable changes/proof. An ordinary confirmation, absent context, or forged actor cannot bypass the gate. Approval metadata is retained in the journal and Operation DTO without attribute values.

For `nTSecurityDescriptor`, `security_descriptor_flags` identifies writable components: owner `1`, group `2`, DACL `4`, SACL `8`. AD's `sDRightsEffective` owner bit authorizes both owner and group; this is normalized to flags `3`. These effective component rights are authoritative for this property rather than guessing from generic WRITE_PROPERTY metadata.

Component writability is not permission to assign any desired owner SID.
Ordinary `WRITE_OWNER` normally permits taking ownership as the gMSA's token
user SID or an eligible owner-group SID, not arbitrary reassignment. The
MOUNTAIN approval context does not impersonate its requester/approver or grant
AD privileges. AD can reject otherwise well-formed owner values; no alternative
owner, `SeRestorePrivilege`, Domain Admin or other privilege workaround is used.

An update must explicitly specify a nonempty subset of effective component flags and supply structurally valid descriptor bytes with those components present (explicit null ACLs are allowed). Canonicalization retains selected components and their control bits while removing unselected components. The critical `LDAP_SERVER_SD_FLAGS_OID` control is sent with **exactly those flags**. AD preserves every excluded component. The native format can represent SACLs, but that capability is not authorization: this rollout prohibits SACL/AdminSDHolder changes and does not grant auditing/`SeSecurityPrivilege`.

Custom attributes with security-descriptor syntax support explicit **whole-value replacement** with flags `15`, subject to their normal effective write rights. Partial custom-descriptor edits are distinctly rejected with `unsupported_partial_sd_attribute` because AD's SD flags control applies to `nTSecurityDescriptor`, not arbitrary custom properties.

### Dedicated operations and honest limitations

Every mutation requires `operation_id`, `confirmed: true`, and the **unchanged opaque `UserDetail.version`** as `expected_version`. `version` matches `dv1.<base64url-payload>.<43-character-base64url-HMAC>` and is at most 4096 characters. No numeric-USN write-proof compatibility exists, including legacy single-DC mode. The separate `domain_controller` detail field is informational; the caller must not construct/decode/rewrite the proof to authorize an edit.

The proof uses the persistent protected journal key with its own HMAC domain separation and binds user GUID, DC FQDN, domain GUID, invocation/restore GUID, raw USN, managed-scope/configuration binding, expiry, random connector-process epoch and active-selection epoch. It is issued only after a coherent full read and final identity/version checks. A restart or A -> B -> A selection cycle cannot resurrect an earlier proof even when raw USNs match.

Before writing, the connector verifies signature/target/configuration/expiry/current selection, pins the exact selected DC, and revalidates domain/invocation metadata and raw USN **on that DC only**. Raw USNs are never compared across replicas. If that DC fails before submission, a healthy fallback may be selected for subsequent reads, but the mutation is rejected with `409 dc_changed`; it is never applied on that fallback. The administrator must fetch, review and confirm the newly selected DC's data. Restore/identity changes yield `dc_identity_changed`; expired proofs yield `snapshot_expired`; invalid authenticated proof contents/signature/target/configuration yield `snapshot_invalid`. Malformed/legacy proof syntax fails normal 422 request validation.

Identity, expiry and local version are checked again before the one-shot submission. Selection changes between prepare and submit cannot slip a write through the submission guard. If an operation was already reserved and no LDAP write began, it is truthfully recorded as failed `write_not_submitted`, with the originally pinned DC; reload and review before another operation. Once submission may have begun, any indeterminate failure is unknown, not falsely called not-submitted.

Name/RDN, `name`, and `distinguishedName` cannot be patched via attributes. The rename route resolves the actual destination container with a server-side subtree search under a configured root, escapes the new RDN and performs one `ModifyDNRequest`, preserving the GUID. No automatic cross-domain move operation, new container creation or group/computer modification is implemented.

Assisted reset performs **one atomic LDAP ModifyRequest**, ordered `unicodePwd` REPLACE then `pwdLastSet` REPLACE `"0"`. Both effects must be accepted for success; a lost response is unknown and never triggers another request. The value must be backend-generated, not browser-chosen; other-user checks and encrypted same-initiator one-time reveal belong to the backend. AD's Reset Password extended right is distinct from WRITE_PROPERTY; `pwdLastSet` effective write permission is additionally required. Never-expire accounts are rejected rather than silently altering account flags or pretending next-logon change is enforced. Historical pre-v2 reset records list only `unicodePwd` and do not attest to next-logon change.

Own-password change performs exactly one old-value `unicodePwd` DELETE followed by new-value ADD in the **same atomic request**. It verifies target objectSid/domain/scope, a fresh proof, enabled ordinary account, account expiry/lockout and target password-change ACL before submission. It never probes credentials, binds as the user, substitutes reset, or retries on another DC. It inspects target token groups/SID history only for ACL evaluation, never as identity lookup fallbacks. SELF, Everyone and matching group ACEs are evaluated for Change Password; unreadable metadata or conditional/callback/OWNER RIGHTS ACE semantics fail closed explicitly. AD remains the final authority for the old password, caller permissions and password policy. Both UTF-16LE buffers remain live until synchronous native completion and are then zeroed; immutable managed input strings remain request-lifetime data, so unrestricted process dumps/body logging are prohibited.

Attribute updates use **one LDAP ModifyRequest containing all specified attribute changes**. They do not send unrelated attributes, and AD accepts or rejects the request atomically. Per-object serialization is local to the service and versions are checked immediately before journaling/submission. **This is not atomic compare-and-swap against external AD writers.** No unsupported LDAP assertion control is claimed or emulated. An external writer can update/move the object or change schema/rights between preflight and submission. GUID binding prevents modifying a different object that takes the old DN; native AD ACL delegation restricted to the same roots is mandatory to contain scope races. Destination containers can also be renamed concurrently, causing a rejection.

The agent does not implement DRS replication, password-hash injection/export, credential readback, domain joins, cross-domain moves, directory schema modification, privileged group membership changes, create/delete, or arbitrary LDAP controls/commands. The backend, not this service, implements persistent approval consumption and encrypted one-time temporary-password delivery. Conditional password-change ACL evaluation and approving unreadable/write-only attributes are distinctly unsupported, not successful fallbacks.

## Durability and pagination

The journal uses local SQLite WAL with `synchronous=FULL`, bounded prepared-statement pagination, unique operation IDs and a unique non-null `submission_id` index. A protected, persistent random 32-byte key HMACs the actor, target, action and complete parsed request; a domain-separated v3 envelope additionally binds the reservation UUID. No raw request, signed proof or unkeyed password digest is persisted. Separate HMAC domain prefixes protect request digests, cursors and snapshot proofs. Additive migrations provide nullable `domain_controller`, `approval_request_id`, `requester_id`, `approver_id`, `submission_id`; old rows remain null and existing IDs/digests/key are preserved without backfill. Historical digest-byte logic, including old reset metadata, is retained separately from current audit fields. New mutations cannot use a missing/empty receipt to invoke legacy digest matching. Exact same-bound outcomes are returned before proof freshness or new LDAP work, including after restart or DC switch.

The pending row and binding commit **before** any LDAP submission. Exact same-bound signed-request duplicates return the stored result without re-reading AD or writing again, even after restart, selection change or proof expiry: journal lookup precedes cryptographic freshness validation. This native safeguard is not permission for backend write retries; repeated self-password POST refusal remains. Syntax validation still precedes lookup, so pre-upgrade numeric-proof or missing-binding POSTs are rejected; historical outcomes remain available through operation GET/list. Different receipt/actor/target/action/payload under an existing ID returns HTTP 409 `operation_id_conflict`. Reusing a receipt with another operation ID returns 409 `submission_id_conflict` without insertion/submission. A pending record is conservatively exposed as `unknown`; on startup, all pending records are durably changed to `unknown`, retaining their original receipt. A process crash or network timeout never triggers automatic replay. A failed post-LDAP journal update returns `unknown` and leaves the indeterminate durable row intact, not an invented rollback.

The backend must verify the stored receipt on **both immediate replies and GET reconciliation**, never just operation/actor/target/action. Missing, legacy or mismatched receipts, including a mismatched `failed/write_not_submitted`, cannot erase possible-write uncertainty. Native 404 is not proof of nonexecution. Never regenerate a receipt/secret, backfill one from a reply, or reveal a newly generated password based on an older operation's success.

Only one process can open the configured journal (`agent.lock`). Keep its key and database together, do not restore an older snapshot while writes may have occurred, and do not delete operation history to force retries. If the key is missing with an existing database, startup fails. Protect backup/restore as a privileged operation. There is no automatic retention purge; deleting history would shorten the idempotency guarantee.

User cursors authenticate query, page size, configured DC/scope binding, page sequence and a random **server-side search-session handle**. That retained state binds its actual DC and selection epoch as well as its LDAP cookie and base-traversal position. Every continuation uses the **same original bound `LdapConnection`**; a cookie is never replayed on a fresh connection or another DC. The query/filter/attribute projection stays unchanged for a paged search, apart from permitted page-size/cookie continuation fields. A change to the schema-derived safe projection invalidates the search instead of reusing its cookie with a different query.

At most **32 retained searches** exist per process, each with an absolute 15-minute expiry. An expiry timer closes abandoned connections; completion, errors and shutdown also close connections. One page request at a time may advance a retained search. The most recently served continuation page is cached within the 8 MiB response budget so a repeat of that cursor returns the identical page without replaying an already-consumed LDAP cookie. Older consumed cursors return HTTP 409 `cursor_consumed`; concurrent use returns `cursor_in_use`. Completed replay-only entries may be evicted to admit new searches. If every slot is occupied by an ongoing search, a new search returns HTTP 503 `search_capacity_exceeded` before opening another LDAP connection.

A lost LDAP session invalidates its handle, with no automatic reconnect or cookie replay. It may select a validated fallback, then returns `409 dc_changed` and requires a cursor-free search. Active-selection changes proactively close idle old-epoch searches and invalidate even their cached replay pages; in-flight work is discarded/restarted only before delivery. A validly signed cursor whose state was lost on restart or removed returns HTTP 409 `cursor_expired`; an expired/tampered token fails normal HTTP 422 cursor validation. A safe-projection change returns HTTP 409 `search_projection_changed`. Run one connector instance; connector HA and distributed paging/journaling are not implemented.

Operation cursors independently authenticate user filter, page size and journal position and do not require a retained LDAP connection. Operation GET/list remains available when all DCs are down. All cursors are bounded, URL-encoded opaque tokens. AD search pages and cached replay pages are not a fresh snapshot of concurrently changing directory contents. No expiry, disconnect or capacity error is represented as a silently shortened successful list.

Replication is asynchronous: a newly selected DC can have older values even though its local read/proof is coherent. This is not a global AD freshness guarantee. Resolve unknown writes with authorized AD/audit/replication checks before deliberately issuing another operation; never automatically invent a new operation ID, retry on another DC, or perform a compensating rollback.

`tools\ExportContractFixtures` generates 13 response fixture documents using the production DTO serializer: status/detail/page/preview, every mutation family, bound failed/unknown/not-submitted results, and legacy receipt omission. Its `dv1` example is signed and immediately verified with the production signing code under a throwaway synthetic key, then that key is cleared. It is a valid wire/cryptography fixture, not a credential or an authorization proof for a deployed connector. Export to a new artifact directory; preserve older contract fixtures.
