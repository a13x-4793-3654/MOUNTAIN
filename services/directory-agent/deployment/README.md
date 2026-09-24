# Operator deployment prerequisites (not executed automatically)

**Do not deploy this feature branch over a newer production application.** These are operator instructions for a separately approved, built and tested release. No example contains real hostnames, accounts, addresses, certificates or keys. Replace placeholders privately, not in the public repository.

## Interactive shell prerequisite

An Arc SSH or ordinary SSH connection to Windows can open **`cmd.exe`**, not PowerShell. A prompt such as `DOMAIN\operator@MEMBER C:\...>` does not establish that PowerShell is running. Do not paste PowerShell `& { ... }` blocks into that shell. First run this command **alone**, then wait for the PowerShell `PS C:\...>` prompt before pasting anything else:

```text
powershell.exe -NoLogo -NoProfile
```

Starting PowerShell **does not elevate the existing token**. Before member-server installation, verify a 64-bit PowerShell process, an enabled local-administrator token and the approved Active Directory management module:

```powershell
& {
    $ErrorActionPreference = 'Stop'
    if (-not [Environment]::Is64BitProcess) {
        throw 'Use an approved 64-bit PowerShell session before continuing.'
    }
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    try {
        $principal = [Security.Principal.WindowsPrincipal]::new($identity)
        if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
            throw 'This token is not an enabled local administrator; obtain an approved elevated session.'
        }
    }
    finally {
        $identity.Dispose()
    }
    if (-not (Get-Module -ListAvailable -Name ActiveDirectory)) {
        throw 'Approved Active Directory management tools are required; do not continue without the module.'
    }
    Import-Module ActiveDirectory -ErrorAction Stop
    Get-Command Install-ADServiceAccount, Test-ADServiceAccount -ErrorAction Stop |
        Select-Object Name, Source
}
```

If these checks fail, stop and use the organization's approved administrative-access/tooling process. Do not change the SSH default-shell registry, use ExecutionPolicy `Bypass`/`Unrestricted`, or attempt a remote invisible `RunAs` workaround. Passing the local checks does not grant AD provisioning rights or prove KDS/gMSA readiness. Only after shell/module readiness should the operator paste the complete guarded block for the appropriate phase below. Wrong-shell syntax errors are not a reason to recreate an already provisioned `svcMtnDir` account.

## Protocol 3 readiness gate

Read [PROTOCOL-V3.md](PROTOCOL-V3.md) and the retained approval/password semantics
in [PROTOCOL-V2.md](PROTOCOL-V2.md) before any installation/delegation approval.
The backend must require native `protocol_version` **exactly 3 before every mutation**,
persist each immutable random submission binding before dispatch, and verify it
on immediate results and GET reconciliation. Missing/old/future versions and
legacy/mismatched receipts cannot authorize new terminal success or secret reveal.
Protocol-2 packages are not integration-ready for this workflow. Preserve
existing journal/key/history; never backfill old receipts or automatically replay.
The backend must also persist real approval for
every SD-typed attribute (self-approval allowed), bind own-password changes to
verified Entra/Graph SID identity, and restrict other management to designated
operators. Assisted resets use backend-generated values and encrypted
same-initiator one-time reveal. Old packages and same-operator confirmation
alone do not satisfy these requirements. Keep installation/start/AD-write
delegation held until the coordinated release and scoped approvals are complete;
PKI readiness or passing isolated tests do not authorize going live.

## Host, gMSA and delegation

Use a dedicated, patched **domain-joined Windows member server**, not a domain controller. Install the supported .NET 10 ASP.NET Core runtime for a framework-dependent release (or publish a separately maintained self-contained release). Network/DNS/time/Kerberos connectivity and Windows trust must work for every configured DC. No Linux LDAP binding or service-account password is configured.

### AD-side provisioning comes first

**`Install-ADServiceAccount` does not create an account in AD.** The AD team must first provision a dedicated gMSA (example: `EXAMPLE\svcMtnDir$`) and authorize the connector's existing member-server computer account to retrieve its managed password. `ObjectNotFound` during installation is a reason to check the account name, intended domain, queried DC and replication, not to repeat installation or create a KDS key blindly. If the gMSA has never been created, stop member-server installation until AD-side provisioning is complete.

Record the intended account name, domain DNS/NetBIOS names, connector computer name/FQDN and exact writable DC FQDNs in the private change plan. Do not rely on the administrator workstation's default domain or reuse documentation placeholders unchanged. The name used for AD lookup/install is distinct from the SCM logon spelling `DOMAIN\account$`; neither is the connector's HTTPS certificate hostname.

Use a short account base name: this runbook uses **`svcMtnDir` (9 characters)** for both `Name` and explicit `SamAccountName`, with fewer than 15 characters and no trailing `$` in those creation inputs. The DNS example is `svcMtnDir.example.invalid`, lookup/install identity is `svcMtnDir`, and SCM logon is `EXAMPLE\svcMtnDir$`. Use the same resolved account/SID for user delegation, NTFS ACLs and certificate private-key permissions. These are documentation examples, not instructions to rename existing accounts; the service discovers its process identity dynamically.

Paste **one complete approved `& { ... }` block at a time**, then inspect its result. Each block sets `$ErrorActionPreference = 'Stop'` in its own scope so a terminating error stops its later statements. Do not paste separate creation/get/install/service-registration statements and assume an earlier error stops subsequent terminal input. Native commands additionally require explicit exit-code checks.

From an approved AD-team session, **query AD root-key object metadata directly on both DCs of a two-DC deployment** (and other relevant DCs in a larger topology). Do not use `Get-KdsRootKey` collection counts or blank projected fields as evidence of existence or absence: output collection/type behavior can differ, and even an attempted normalization can leave a count of one with no usable key metadata. A synthetic collection test does not establish the behavior of that cmdlet on a real host.

Use each explicitly selected DC's RootDSE configuration naming context for the read-only object search. The following only retrieves normal AD object metadata plus `whenCreated`; it never requests root-key data:

```powershell
& {
    $ErrorActionPreference = 'Stop'
    $DomainControllerFqdns = @('dc01.example.invalid', 'dc02.example.invalid')

    foreach ($dc in $DomainControllerFqdns) {
        $rootDse = Get-ADRootDSE -Server $dc -ErrorAction Stop
        $configurationNc = [string]$rootDse.configurationNamingContext
        if ([string]::IsNullOrWhiteSpace($configurationNc)) {
            throw 'No configuration naming context was returned; key existence is unconfirmed.'
        }
        $rootKeyBase = "CN=Master Root Keys,CN=Group Key Distribution Service,CN=Services,$configurationNc"
        $keys = @(Get-ADObject -Server $dc -SearchBase $rootKeyBase `
            -SearchScope OneLevel -LDAPFilter '(objectClass=msKds-ProvRootKey)' `
            -Properties whenCreated -ErrorAction Stop)
        foreach ($key in $keys) {
            if ([string]::IsNullOrWhiteSpace([string]$key.Name) -or $null -eq $key.whenCreated) {
                throw 'Incomplete root-key metadata; key existence/readiness is unconfirmed.'
            }
        }
        [pscustomobject]@{
            CheckedDc = $dc
            Status = 'OK'
            KeyCount = $keys.Count
        }
        foreach ($key in $keys) {
            [pscustomobject]@{
                Name = $key.Name
                whenCreated = $key.whenCreated
            }
        }
    }
}
```

Only the query status/count/DC and each key object's **`Name` and `whenCreated`** are displayed. Never request or output `RootKeyData`, `msKds-RootKeyData`, complete key objects or wildcard property dumps. `Status = OK, KeyCount = 0` means the explicit AD search completed with no matching objects on that DC; errors (including a missing search base), blank/incomplete metadata, or an earlier missing GUID are not a successful zero result. Compare the object names and creation metadata across the relevant DCs and investigate any disagreement before considering creation or repeat creation.

A module, permissions or connectivity failure is not evidence that the forest has no key. If a usable key already exists, reuse it through the organization's KDS/gMSA process; do not create a replacement merely because a service account is missing. Only after actual absence is confirmed through successful authorized AD metadata checks and the replication context is understood is creation a **separately approved AD/forest administration action**; this inspection snippet never calls `Add-KdsRootKey`.

If an authorized `Add-KdsRootKey -EffectiveImmediately` returns a GUID, record that creation result/time privately and verify the corresponding object through the direct metadata query on the relevant DCs; do not repeat creation because another cmdlet displays blank fields. The GUID and `whenCreated` establish creation metadata, **not immediate gMSA readiness**. [Microsoft describes a safety wait of **up to 10 hours**](https://learn.microsoft.com/en-us/windows-server/identity/ad-ds/manage/group-managed-service-accounts/group-managed-service-accounts/create-the-key-distribution-services-kds-root-key) to allow AD replication to converge. This runbook recommends planning a **10-hour production rollout wait after actual creation as conservative operational guidance**, not an immutable minimum before any command can succeed or a guarantee that replication problems resolve within ten hours.

Confirm healthy replication and KDS/gMSA readiness before proceeding with separately approved gMSA creation and installation. The same GUID and creation metadata on two DCs alone do not authorize skipping readiness checks or the approved rollout plan; other DCs used for password retrieval may also matter. Creating a KDS key does not create the gMSA. Do not backdate a key to bypass the safety measure, delete/recreate existing keys, expose key material, or assume one successful local lookup proves forest-wide readiness. No KDS creation/deletion command is executed or automatically supplied by this service.

After KDS readiness, the AD team can separately approve `New-ADServiceAccount` in the verified target domain, with explicit reviewed `Name`, `SamAccountName`, `DNSHostName` and provisioning `Server` parameters. Resolve the exact existing connector computer object on that DC and use it for `PrincipalsAllowedToRetrieveManagedPassword`; do not authorize all domain computers or an unrelated/broad group. Review an existing account's identity and authorized principals instead of recreating it or blindly replacing its authorization. This provisioning action is outside the connector API and does not grant the gMSA user-editing permissions.

The following is an **operator-only creation template**, not a development-validation command. Leave the approval/readiness attestations false until the separate AD-team checks and change approval are complete. It never creates a KDS key, renames an account or replaces an existing account's permissions:

```powershell
& {
    $ErrorActionPreference = 'Stop'
    $ProvisioningApproved = $false
    $KdsAndReplicationReadinessConfirmed = $false
    $DomainDnsName = 'example.invalid'
    $ProvisioningDc = 'dc01.example.invalid'
    $ConnectorComputerName = 'MTN-DIR01'
    $GmsaName = 'svcMtnDir'

    if (-not $ProvisioningApproved -or -not $KdsAndReplicationReadinessConfirmed) {
        throw 'Complete the approved KDS/replication readiness and provisioning review first.'
    }
    if ($GmsaName -notmatch '^[A-Za-z][A-Za-z0-9-]{0,13}$') {
        throw 'Use a reviewed account base name shorter than 15 characters, without a trailing dollar sign.'
    }
    $domain = Get-ADDomain -Server $ProvisioningDc -ErrorAction Stop
    if ($domain.DNSRoot -ine $DomainDnsName) {
        throw 'Unexpected provisioning domain; no account will be created.'
    }
    $hostAccount = Get-ADComputer -Identity $ConnectorComputerName -Server $ProvisioningDc -ErrorAction Stop
    $expectedSam = $GmsaName + '$'
    $filter = "Name -eq '$GmsaName' -or SamAccountName -eq '$expectedSam'"
    $existing = @(Get-ADServiceAccount -Server $ProvisioningDc -Filter $filter -ErrorAction Stop)
    if ($existing.Count -ne 0) {
        throw 'An account already matches; inspect it separately instead of creating or replacing it.'
    }
    New-ADServiceAccount -Name $GmsaName -SamAccountName $GmsaName `
        -DNSHostName "$GmsaName.$DomainDnsName" -Server $ProvisioningDc `
        -PrincipalsAllowedToRetrieveManagedPassword $hostAccount -ErrorAction Stop
    Get-ADServiceAccount -Identity $GmsaName -Server $ProvisioningDc `
        -Properties DNSHostName, PrincipalsAllowedToRetrieveManagedPassword -ErrorAction Stop |
        Select-Object Name, SamAccountName, DNSHostName, PrincipalsAllowedToRetrieveManagedPassword
}
```

If creation fails, this block does not run the follow-up lookup. If creation succeeds but verification later fails, investigate the existing account and replication before repeating any creation; this is not a rollback transaction. Do not continue to member installation merely because the pasted block ended.

### Verify replication before member-server installation

Use explicit private parameters for read-only checks on **every configured DC**, plus any other DC the member server's site/DC locator may use for gMSA retrieval. For example, after the account has been created:

```powershell
& {
    $ErrorActionPreference = 'Stop'
    $DomainDnsName = 'example.invalid'
    $ConnectorComputerName = 'MTN-DIR01'
    $GmsaName = 'svcMtnDir'
    $DomainControllerFqdns = @('dc01.example.invalid', 'dc02.example.invalid')

    foreach ($dc in $DomainControllerFqdns) {
        $domain = Get-ADDomain -Server $dc -ErrorAction Stop
        if ($domain.DNSRoot -ine $DomainDnsName) {
            throw 'Unexpected domain; stop provisioning checks.'
        }
        Get-ADComputer -Identity $ConnectorComputerName -Server $dc -ErrorAction Stop |
            Select-Object Name, ObjectGUID, DistinguishedName
        Get-ADServiceAccount -Identity $GmsaName -Server $dc `
            -Properties PrincipalsAllowedToRetrieveManagedPassword -ErrorAction Stop |
            Select-Object Name, SamAccountName, ObjectGUID, DistinguishedName, PrincipalsAllowedToRetrieveManagedPassword
    }
}
```

An authorized operator must compare results: the same domain/account/computer identities, correct exact host authorization, KDS availability and healthy AD replication must agree across the relevant DCs. Check replication failures through the organization's normal read-only diagnostics; do not force topology changes or recreate accounts/keys as a shortcut. Account/authorization replication can lag behind creation, and a service that works against one DC can still fail after failover. Do not request or print `msDS-ManagedPassword` or other credential material.

### Install and test only on the authorized member server

Only after those checks, run the following locally on the **approved connector member server**, not on a DC or an administrator workstation, using its approved Active Directory PowerShell management tools. Fill these parameters again in that server's session; they are not inherited from the AD-team session:

```powershell
& {
    $ErrorActionPreference = 'Stop'
    $ExpectedDomainDnsName = 'example.invalid'
    $ExpectedMemberName = 'MTN-DIR01'
    $GmsaName = 'svcMtnDir'
    $machine = Get-CimInstance -ClassName Win32_ComputerSystem -ErrorAction Stop
    if (-not $machine.PartOfDomain -or $machine.Domain -ine $ExpectedDomainDnsName -or
        $machine.Name -ine $ExpectedMemberName -or $machine.DomainRole -ne 3) {
        throw 'This is not the approved domain member server; do not install the account here.'
    }
    Install-ADServiceAccount -Identity $GmsaName -ErrorAction Stop
    if (-not (Test-ADServiceAccount -Identity $GmsaName -ErrorAction Stop)) {
        throw 'The gMSA is not ready; do not configure or start the connector service.'
    }
}
```

`Test-ADServiceAccount` must return true. Otherwise resolve provisioning, effective host authorization, DNS/time/secure-channel, KDS readiness and replication before continuing. If authorization was granted through an approved dedicated host group, refresh the member computer's authentication context according to the organization's maintenance procedure; replication alone does not refresh an existing computer token. Do not substitute a Domain Admin account or weaken retrieval permissions to make the test pass.

### Service logon and scoped user delegation

Grant only **Log on as a service** locally, restrict interactive/remote interactive logon, and apply normal service hardening. Do not run as Domain Admin, Enterprise Admin, LocalSystem or a general-purpose administrator.

AD ACLs must delegate rights to this **same gMSA (`EXAMPLE\svcMtnDir$` in the example) on exactly the configured managed-user roots**. Application subtree filters are not a substitute for AD ACLs. Only after the protocol-3 rollout gate and separate AD approval, use the approved delegation process for intended existing-user property rights, Reset Password extended right plus `pwdLastSet` write permission for forced-next-logon resets, Change Password rights and readable target DACL/token metadata for true old/new change, and optional rename/move destination rights. Granting all effective properties on those scoped users is a deliberate powerful permission; editing `userAccountControl`, authentication-related properties or security descriptors can materially change access. Do not remove user password-change deny ACEs or grant broad rights to work around a safe refusal.

Do not delegate rights on groups/computers, the domain root, privileged/protected administrator accounts, AdminSDHolder, or unrelated OUs. A move may require `DELETE`/`DELETE_CHILD` on the source and appropriate create-child rights at the destination. That native permission combination can exceed the API's no-create/no-delete surface; constrain it to the exact user class and source/destination scopes. Do not grant broad create/delete rights merely to make a test pass.

For class-scoped inheritance, distinguish the ACE's `ObjectType` (for example,
an attribute or extended-right GUID) from `InheritedObjectType` (the recipient
class GUID). Microsoft's
[CreatePrivateObjectSecurityWithMultipleInheritance documentation](https://learn.microsoft.com/en-us/windows/win32/api/securitybaseapi/nf-securitybaseapi-createprivateobjectsecuritywithmultipleinheritance)
defines AD `ObjectTypes` as the object's structural class GUID plus attached
auxiliary class GUIDs, not every structural ancestor. Therefore a user-class
inherited-object GUID does not automatically target computers merely because
the computer schema class derives from user. This is not a substitute for
inventorying actual structural/auxiliary classes, protected DACLs and effective
ACEs on each configured DC before any approved delegation. After an approved
grant and propagation, verify every inventoried computer remains unaffected by
the grant, using its pre-change owner/group/DACL/protection and effective-right
baseline. Do not broaden to all object classes if a scoped class does not
receive rights; report the mismatch for separate review.

`adminCount=1` is a review flag, not proof of current DACL inheritance protection
or present privileged membership. Likewise, no OU ACE naming the gMSA does not
prove absence of effective rights: group/default/explicit user permissions also
matter. For each scoped person/user, report its stable ID, source DC and
operation-specific effective attribute/SD/password rights privately; distinguish
denied from unverified. Inspect actual DACL protection and applicable denies
under an approved read-only inventory, then verify actual gMSA behavior only in
separately approved acceptance. Existing API read-only reasons include
`not_in_allowed_attributes_effective` and
`no_effective_security_descriptor_rights`; password refusal is not authority to
change permissions. Report protected users that cannot be managed, rather than
clearing `adminCount`, resetting inheritance, changing AdminSDHolder, assigning
Domain Admin or granting auditing/SACL privileges to make them pass. Computers
remain excluded regardless of their presence below the same OU.

For owner/group/DACL editing, the real persistent approval workflow must first be implemented and validated across backend/UI/native. Only under separate explicit AD authorization may intended component rights be delegated; do not grant WriteDacl/WriteOwner to enable an older/partially integrated candidate. `sDRightsEffective` determines which components the API advertises, not whether every proposed value is permitted. Review inherited permissions and deny ACEs. SACL and AdminSDHolder changes are outside this rollout's authorization; do not grant auditing/`SeSecurityPrivilege` to enable them. No script automatically changes AD delegation.

`WRITE_OWNER` normally permits taking ownership as the caller's token user SID
or an eligible owner-group SID; it does **not** authorize assignment to an
arbitrary desired SID. Ordinary group membership alone is not sufficient:
owner-group eligibility requires `SE_GROUP_OWNER`, not a deny-only group. The
LDAP caller is the gMSA, not the MOUNTAIN requester/approver. Approval and an
advertised writable owner component do not impersonate that person or expand
the set of assignable owners. AD remains the final authority and can reject a
structurally valid descriptor. Report that refusal; do not substitute another
owner, grant `SeRestorePrivilege`, elevate to Domain Admin, or change unrelated
ACLs/privileges as a workaround.

Managed roots must be nonempty, nonoverlapping existing OU/container/domainDNS DNs. Prefer dedicated user-only OUs, excluding privileged accounts. Configure **1..8 distinct ordered writable DC FQDNs** in `DomainControllerFqdns`, not domain aliases, IPs, load balancers, global catalogs or RODCs. With multiple candidates, `ExpectedDomainGuid` must pin the GUID of the domain naming-context object; all configured bases must belong to that domain. Each connection validates RootDSE `dnsHostName`/synchronization, the domain GUID, and non-RODC NTDS Settings metadata including `invocationId`. The legacy singular `DomainControllerFqdn` remains supported only if the list is absent. Do not set both; a domain GUID pin is recommended in single-DC mode too.

Use **one connector instance and one existing protected journal/key**. After a switch, healthy secondary selection is sticky: recovery of the preferred DC does not automatically move traffic back. A controlled restart reevaluates preference and invalidates all user-review proofs and user-list cursors. No connector HA or shared/distributed journal is provided.

## Certificates and network restrictions

Provision the server certificate in **Windows LocalMachine\My**, with a private key, explicit Server Authentication EKU, valid dates, and a DNS SAN exactly matching `ServerDnsName` (wildcards/CN-only names are not accepted). Install the required CA chain in normal Windows machine trust stores. Grant the same resolved gMSA (`EXAMPLE\svcMtnDir$` in the example) **read access only** to this certificate's private key using the certificate manager's Manage Private Keys operation appropriate for its CSP/CNG provider.

Provision a distinct backend client certificate with explicit **Client Authentication EKU**, valid dates and a complete chain trusted by Windows on the agent host. Keep its private key accessible only to the MOUNTAIN backend process. Allowlist its **SHA-256 certificate fingerprint** (64 hex characters, without spaces/colons), not the commonly displayed SHA-1 thumbprint. Fingerprints are computed over DER certificate bytes, for example:

```powershell
# Run against an operator-selected certificate object, without exporting its private key.
$certificate.GetCertHashString([System.Security.Cryptography.HashAlgorithmName]::SHA256)
```

Certificate trust/expiry/revocation validation remains on. Ensure necessary CRL/OCSP and intermediate-certificate retrieval is reachable for the agent's Windows service context. A failed revocation/trust check is not permission to disable validation. The backend must verify the server's CA chain **and DNS hostname**, use its client certificate and key, and send the authenticated MOUNTAIN actor UUID on **every** API call. Do not use `verify=False`, `curl -k`, certificate-validation callbacks that return true, TLS termination by an unauthenticated proxy, certificate forwarding headers, or a browser connection to this service.

Every candidate DC must offer **LDAPS 636** with a certificate valid for its exact configured FQDN and trusted by the member server. The implementation deliberately does not replace WinLDAP certificate verification. A candidate with a bad certificate is never accepted as a workaround; a separately validated configured candidate may be used. Negotiate uses the same service process token for all candidates; normal policy determines Kerberos versus any permitted Negotiate fallback. Configure domain NTLM restrictions centrally if Kerberos-only behavior is required. Explicit authentication/permission rejection does not cause failover.

Bind to a specific RFC1918 IPv4 address, not `0.0.0.0`, loopback, or a public interface. Allow inbound TCP 7443 (or the configured port) **only from the backend's approved private address(es)**, and block other sources. No CORS, anonymous endpoint, HTTP listener, forwarded-header trust or public health endpoint is installed.

An example operator-created firewall rule (replace the documentation-only private addresses):

```powershell
New-NetFirewallRule -DisplayName 'MOUNTAIN directory agent from backend only' `
    -Direction Inbound -Action Allow -Protocol TCP -LocalAddress '10.0.0.20' `
    -LocalPort 7443 -RemoteAddress '10.0.0.10' -Profile Domain
```

Review existing broader allow rules; creating this narrow rule does not neutralize them. Restrict outbound LDAP to the configured candidate DCs on 636 while retaining required domain authentication, DNS/time and certificate revocation connectivity.

## Build, configuration and ACL layout

Publish an approved release on a build host:

```powershell
dotnet publish .\services\directory-agent\src\DirectoryAgent\DirectoryAgent.csproj `
    -c Release -r win-x64 --self-contained false -o .\services\directory-agent\publish
```

Copy the reviewed publish output to an administrator-owned path such as `C:\Program Files\MountainDirectoryAgent`. Copy `config\appsettings.Local.example.json` privately to **`appsettings.Local.json` beside `DirectoryAgent.exe`** and fill every placeholder. It is required at startup; no default fallback endpoints or credentials exist. Do not add `Kestrel:Endpoints` or HTTP URLs. The service uses its executable directory as the content root even when SCM starts it from `System32`.

Create a separate writable journal at `C:\ProgramData\MountainDirectoryAgent\journal` on a **fixed local NTFS volume**. Do not use SMB, mapped network drives, cloud-synced folders or a shared multi-host database. SQLite WAL and local locks are not distributed coordination. The journal path and its ancestor paths must not be reparse points.

Set protected, explicit NTFS ACLs before starting, using the same resolved `EXAMPLE\svcMtnDir$` example identity/SID rather than a stale or similarly named account:

| Location | gMSA | Trusted local administrators and SYSTEM |
| --- | --- | --- |
| Installation directory, binaries, DLLs, configuration | Read and execute only; no write/delete/change-permissions | Full control |
| Parent `C:\ProgramData\MountainDirectoryAgent` | Read/execute/traverse only | Full control |
| `journal` and all children | Modify, inherited to files/subdirectories; no need for ChangePermissions/TakeOwnership | Full control |
| Server certificate private key | Read only | Per organization's certificate policy |

Remove inherited/broad ACL entries rather than layering an allow rule on top of them. The journal owner must be SYSTEM, local Administrators or the exact service identity. The startup guard rejects **any allow ACE to another identity**, including Users, Authenticated Users, Everyone or an unexpanded administrative group. It also checks existing key/database/WAL/shared-memory/lock files. Configure directory inheritance so new files inherit only these trusted identities. Restrict the parent directory against rename/delete-child access by untrusted identities.

The service creates a protected persistent random `request-hmac.key`, `operations.db`, SQLite WAL/shared-memory files and `agent.lock` inside this directory. It checks actual write/flush access and fails closed on invalid permissions, a missing/malformed key for an existing journal, inaccessible database, or a competing instance. Nothing under the code/configuration tree needs to be writable to the gMSA.

Use organization-approved deployment/ACL tooling. Inherited ACL replacement is security-sensitive; no broad domain-admin or automatic AD privilege grant command is included here.

## Windows service install/update

Create the Windows Event Log source once as a local administrator, if absent:

```powershell
& {
    $ErrorActionPreference = 'Stop'
    if (-not [System.Diagnostics.EventLog]::SourceExists('MountainDirectoryAgent')) {
        [System.Diagnostics.EventLog]::CreateEventSource('MountainDirectoryAgent', 'Application')
    }
}
```

After the certificates, private-key access, gMSA, protected files, journal ACLs and firewall are ready, register the reviewed binary with SCM. These examples are manual deployment actions, **not commands to run as part of development validation**:

```powershell
& {
    $ErrorActionPreference = 'Stop'
    sc.exe create MountainDirectoryAgent `
        binPath= '"C:\Program Files\MountainDirectoryAgent\DirectoryAgent.exe"' `
        start= demand obj= 'EXAMPLE\svcMtnDir$' password= ""
    if ($LASTEXITCODE -ne 0) {
        throw 'Service registration failed; stop and inspect before retrying.'
    }
    sc.exe qc MountainDirectoryAgent
    if ($LASTEXITCODE -ne 0) {
        throw 'Service configuration inspection failed; do not start the service.'
    }
}
```

Check the configured identity and quoted executable path before starting. gMSA uses an empty SCM password field; never put a managed password in configuration or a command. Resolve Log on as a service, gMSA retrieval, Event Log source and private-key ACL problems before enabling automatic startup.

An approved deployment operator can then start the service and use an authenticated **read-only** `GET /v1/status` and a scoped test-user read from the backend. Do not test against a privileged user. Real directory changes need a separate approved disposable-AD acceptance plan; the repository's isolated tests are not a production delegation/certificate check.

For separately approved updates, stop the service, verify no request is in flight, preserve the journal and HMAC key, replace only the reviewed binaries/configuration, reapply the read-only installation ACL, and start/check status. Migrations add nullable `domain_controller`, `approval_request_id`, `requester_id`, `approver_id`, preserving historical rows and original request digests; old rows have no asserted missing provenance. Historical resets listing only `unicodePwd` do not attest to forced next-logon change. An unclean stop can leave pending operations; recovery marks them unknown and never replays them. Do not delete those rows or issue a new ID to blindly retry a password reset. Inspect AD/audit/replication evidence through an authorized operator first; a coherent read on a fallback does not imply all AD replication has caught up.

The default overall directory read budget is 25 seconds, each candidate receives at most 10 seconds, bind caller waits are at most 3 seconds, and LDAP operation waits default to 5 seconds. Failed candidates have a 30-second cooldown. Review the setting ranges and native deadline limitations in the service README before tuning. Windows bind/read work that outlives the caller deadline is quarantined and cleaned up on completion, not forcibly killed; 16 native calls / 64 native connections bound resource use. The 32 retained-search limit is separate.

The companion backend timeout defaults to **60 seconds**, with accepted settings **5..120 seconds**. Its dedicated nginx **`/api/directory/`** location uses a **135-second** timeout and **`proxy_next_upstream off`**; the browser timeout is **150 seconds**. Preserve the dedicated no-retry location rather than applying a shorter generic proxy timeout or enabling upstream replay. These outer limits cover the backend configuration range, not an unlimited LDAP operation.

Keep the backend timeout above the directory read budget, with headroom for mutation preparation, final identity/version checks, submission and journaling. The five-second backend minimum is shorter than the default 25-second read budget. A 120-second LDAP write timeout plus preparation can exceed the maximum backend timeout, so retain the five-second LDAP default unless deliberately retuning the entire chain. SQLite work, inbound TLS and HTTP queuing/serialization are outside the directory read budget. A long one-shot write can also delay a DC-selection transition. Native LDAP work is not guaranteed to stop when any HTTP caller times out.

A timeout is not evidence of a failed or unsubmitted write. Poll `GET /v1/operations/{operation_id}` using the same backend certificate and actor header, or consult the DC-independent global operation history even when all DCs are unavailable. A deliberate retry with the same operation ID and identical signed request returns journal history even after proof expiry or restart; never automatically change the ID or submit the write to another DC. The companion proxy preserves `failed/write_not_submitted` as the sole actionable operation code and redacts other diagnostic codes; an `unknown` status remains indeterminate even without a code.

User-detail responses contain `domain_controller` and an opaque signed `version`; send that version unchanged as `expected_version`. Numeric USNs are no longer write proofs even in legacy single-DC configuration. Proofs expire after five minutes by default, and bind the process/selection epoch, DC/domain/invocation identity, target, scope and raw local USN. Following `dc_changed`, `dc_identity_changed`, `snapshot_expired`, `snapshot_invalid`, or a definite `write_not_submitted` result, fetch and review the newly selected DC's user data before the authorized caller proceeds under the appropriate operator/approval/own-password workflow. Never compare raw USNs from different replicas.

User-list pagination retains its original bound LDAP connection, actual DC and selection epoch behind a signed server-side handle. A DC switch invalidates old searches and closes their idle connections immediately; it cannot transfer cookies to a different DC. Connections also expire after 15 minutes and close on completion, errors or shutdown. Restarting the service invalidates outstanding user-list cursors and snapshot proofs, not journal-backed operation cursors/history. After a cursor-expired/consumed/DC-changed response, begin a new search without the old cursor. There are at most 32 retained searches per process, with explicit capacity errors instead of unbounded connections or truncated lists.

Back up the database and HMAC key together using a stopped service or an approved consistent SQLite backup procedure. Protect backup ACLs equally. Restoring an older journal can lose already-used IDs and thus invalidate idempotency guarantees; reconciliation is required before resuming writes. Plan disk monitoring and retention externally; the service never silently purges records.

## Logging and operational checks

No request-body logging middleware is registered. Production ASP.NET request/hosting logs are suppressed; application Event Log entries contain only generic diagnostic events and, where useful, operation UUIDs and configured DC FQDNs. Exception objects, request values and provider diagnostic text are never passed to logging. Do not enable HTTP body tracing, failed-request capture, reverse-proxy body logs, payload telemetry or unrestricted process dump collection around password operations.

Startup diagnostics are intentionally generic. Troubleshoot protected configuration, runtime presence, certificate stores/private-key access, ACLs and single-instance locking locally without weakening checks or logging request bodies. Missing server/client certificate configuration or journal ACL failure means no listener. The authenticated status endpoint validates/selects an eligible DC and exposes its FQDN plus failover/degraded flags; every candidate unavailable or budget exhaustion means a safe 503, never a false successful status. Selection/candidate warning logs can contain configured FQDNs and stable codes, but never provider exception objects, attribute values, passwords or signed proofs. Review domain GUID / hostname / invocation / RODC / LDAPS trust problems through operator-only metadata checks, not by weakening validation.

Before enabling the backend feature, verify in a disposable domain: actual effective delegation on every candidate; domain GUID/NTDS invocation identity; read failover and mandatory review after DC/epoch changes; complete original-connection paging and cursor invalidation; each intended custom syntax; complete range retrieval; rename/move destination rights; native server/client and LDAPS certificate revocation/hostname behavior; absence of SACL authority under this rollout's service identity; and crash recovery with no write replay.

Include the protocol-2 cases in [PROTOCOL-V2.md](PROTOCOL-V2.md): native version gate; designated operator/admin-approver/verified-own-SID route separation; persistent approve-and-execute after fresh baseline review (including permitted self-approval); missing/tampered approval context and mixed/custom SD types; disabled/locked/mismatched own-user and Change Password denies; actual old/new change without reset fallback; atomic generated reset plus `pwdLastSet=0`; same-initiator one-time delivery; and actor/approval provenance. These are future disposable-domain acceptance requirements, not authorization for production tests or a claim that real-environment acceptance has occurred.
