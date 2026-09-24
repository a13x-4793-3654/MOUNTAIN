using System.DirectoryServices.Protocols;
using System.Net;
using System.Security.AccessControl;
using System.Security.Cryptography;
using System.Security.Principal;
using System.Text;
using System.Text.Json;
using Microsoft.Data.Sqlite;
using Microsoft.Extensions.Logging.Abstractions;
using Mountain.DirectoryAgent;
using Xunit;

namespace DirectoryAgent.Tests;

public sealed class V2Tests
{
    public static string Sd(string sddl = "O:SYG:SYD:(A;;CR;;;WD)")
    {
        var sd = new RawSecurityDescriptor(sddl);
        var bytes = new byte[sd.BinaryLength];
        sd.GetBinaryForm(bytes, 0);
        return Convert.ToBase64String(bytes);
    }
    private static PreviewAttributes Proposal(DirectoryFixture dc, params AttributeChange[] changes) =>
        new() { ExpectedVersion = dc.Proof, Changes = changes.ToList() };
    private static AttributeChange TextChange() => new() { Name = "customAttribute", Values = ["reviewed-value"] };
    private static AttributeChange SdChange(string name = "nTSecurityDescriptor", int flags = 4) =>
        new() { Name = name, Values = [Sd()], SecurityDescriptorFlags = flags };
    public static ChangePassword Own(DirectoryFixture dc, string proof, Guid? id = null) => new()
    {
        OperationId = id ?? Guid.NewGuid(), SubmissionId = Guid.NewGuid(), ExpectedVersion = proof, Confirmed = true, SubjectSid = dc.SubjectSid,
        CurrentPassword = "old-isolated-\u65e5\u672c-\ud83d\udd11", NewPassword = "new-isolated-\u65e5\u672c-\ud83d\udd11"
    };
    private static UpdateAttributes Approved(DirectoryFixture dc, Guid actor, params AttributeChange[] changes)
    {
        var id = Guid.NewGuid();
        return new()
        {
            OperationId = id, SubmissionId = Guid.NewGuid(), ExpectedVersion = dc.Proof, Confirmed = true, Changes = changes.ToList(),
            ApprovalContext = new() { RequestId = id, RequesterId = actor, ApproverId = actor }
        };
    }

    [Fact]
    public void SidLookupUsesOnlyCanonicalExactObjectSidInPinnedScopedPersonUsers()
    {
        using var dc = new DirectoryFixture();
        var detail = dc.Gateway.GetBySid(dc.SubjectSid);
        Assert.Equal(dc.User, detail.Id);
        var lookup = Assert.Single(dc.Session.Searches, s => s.Filter.Contains("(objectSid="));
        Assert.Equal(DirectoryFixture.BaseDn, lookup.BaseDn);
        Assert.Equal(SearchScope.Subtree, lookup.Scope);
        Assert.Equal($"(&(objectCategory=person)(objectClass=user)(objectSid={DirectorySid.Filter(DirectorySid.Parse(dc.SubjectSid))}))", lookup.Filter);
        Assert.DoesNotContain(dc.Session.Searches, s => s.Filter.Contains("sidHistory", StringComparison.OrdinalIgnoreCase) ||
            s.Filter.Contains("userPrincipalName="));
        Assert.Equal(0, dc.Session.Writes);
    }
    [Theory]
    [InlineData("S-1-5-18")]
    [InlineData("S-1-5-21-1-2-3")]
    [InlineData("s-1-5-21-1-2-3-1001")]
    [InlineData("S-1-5-21-01-2-3-1001")]
    [InlineData("S-1-5-21-1-2-3-1001-2")]
    [InlineData("example@example.invalid")]
    [InlineData("S-1-5-21-1-2-3-1001)(objectClass=*)")]
    public void InvalidSidIsNotANameOrFilterFallback(string sid)
    {
        using var dc = new DirectoryFixture();
        Assert.Equal(422, Assert.Throws<AgentException>(() => dc.Gateway.GetBySid(sid)).Status);
        Assert.Empty(dc.Session.Searches);
    }
    [Fact]
    public void WrongDomainMissingAmbiguousAndOutOfScopeSidFailClosed()
    {
        using var dc = new DirectoryFixture();
        Assert.Equal("subject_mismatch", Assert.Throws<AgentException>(() => dc.Gateway.GetBySid("S-1-5-21-9-8-7-1001")).Code);
        Assert.Equal(404, Assert.Throws<AgentException>(() => dc.Gateway.GetBySid("S-1-5-21-1-2-3-1999")).Status);
        var row = new LdapRow(dc.UserDn, new Dictionary<string, IReadOnlyList<byte[]>>
        {
            ["objectGUID"] = [dc.User.ToByteArray()], ["objectSid"] = [DirectorySid.Bytes(DirectorySid.Parse(dc.SubjectSid))]
        });
        dc.BeforeSearch = s => s.Filter.Contains("(objectSid=") ? new([row, row]) : null;
        Assert.Equal("ambiguous_subject", Assert.Throws<AgentException>(() => dc.Gateway.GetBySid(dc.SubjectSid)).Code);
        dc.BeforeSearch = s => s.Filter.Contains("(objectSid=")
            ? new([row with { Dn = "CN=Other,OU=Outside,DC=example,DC=invalid" }]) : null;
        Assert.Equal(403, Assert.Throws<AgentException>(() => dc.Gateway.GetBySid(dc.SubjectSid)).Status);
    }
    [Fact]
    public void SidLookupRestartsReadOnDistinctHealthyDcWithoutAnyWrite()
    {
        using var world = new DcWorld();
        world.Primary.Offline = true;
        var detail = world.Gateway.GetBySid(world.Secondary.Data.SubjectSid);
        Assert.Equal(DcWorld.SecondaryName, detail.DomainController);
        Assert.Equal("Secondary", detail.DisplayName);
        Assert.Equal(0, world.Server.TotalWrites);
    }
    [Fact]
    public void PreviewCanonicalizesAndNeverReservesAnOperation()
    {
        using var dc = new DirectoryFixture();
        using var journal = new JournalFixture();
        dc.SetSchema(SchemaTests.Schema("2.5.5.8", "customBoolean", 1));
        var preview = dc.Gateway.Preview(dc.User, Proposal(dc, TextChange(),
            new() { Name = "CUSTOMBOOLEAN", Values = ["TRUE"] }));
        Assert.False(preview.RequiresApproval);
        Assert.Equal(["customAttribute", "customBoolean"], preview.Changes.Select(c => c.Name));
        Assert.Equal(["true"], preview.Changes[1].Values);
        Assert.Matches("^[0-9a-f]{64}$", preview.BaselineHash);
        Assert.Equal(dc.User, preview.User.Id);
        Assert.Equal(0, dc.Session.Writes);
        Assert.Empty(journal.Journal.List(null, 50, null).Items);
        var duplicates = Proposal(dc, new AttributeChange { Name = "customBoolean", Values = ["true", "TRUE"] });
        Assert.Equal(422, Assert.Throws<AgentException>(() => dc.Gateway.Preview(dc.User, duplicates)).Status);
    }
    [Theory]
    [InlineData("unicodePwd")]
    [InlineData("customConfidential")]
    [InlineData("msDS-KeyCredentialLink")]
    [InlineData("cn")]
    [InlineData("name")]
    [InlineData("distinguishedName")]
    [InlineData("notEffective")]
    [InlineData("missingAttribute")]
    public void PreviewRejectsUnsafeProposalsBeforeEcho(string name)
    {
        using var dc = new DirectoryFixture();
        var proposal = Proposal(dc, TextChange(), new() { Name = name, Values = ["never-echo-proposed-sensitive-marker"] });
        var error = Assert.Throws<AgentException>(() => dc.Gateway.Preview(dc.User, proposal));
        Assert.Equal(403, error.Status);
        Assert.DoesNotContain("never-echo", error.Message);
        Assert.Equal(0, dc.Session.Writes);
    }
    [Fact]
    public void BaselineExcludesDcLocalUsnButBindsAffectedDataAndSchema()
    {
        using var world = new DcWorld();
        world.Secondary.Data.CustomValue = world.Primary.Data.CustomValue;
        var firstDetail = world.Gateway.Get(world.User);
        var first = world.Gateway.Preview(world.User, new() { ExpectedVersion = firstDetail.Version, Changes = [TextChange()] });
        world.Primary.Offline = true;
        world.Secondary.Data.Version = "9000";
        var secondDetail = world.Gateway.Get(world.User);
        Assert.Equal("dc_changed", Assert.Throws<AgentException>(() => world.Gateway.Preview(world.User,
            new() { ExpectedVersion = firstDetail.Version, Changes = [TextChange()] })).Code);
        var second = world.Gateway.Preview(world.User, new() { ExpectedVersion = secondDetail.Version, Changes = [TextChange()] });
        Assert.Equal(first.BaselineHash, second.BaselineHash);
        world.Secondary.Data.DisplayName = "unrelated changed field";
        secondDetail = world.Gateway.Get(world.User);
        Assert.Equal(second.BaselineHash, world.Gateway.Preview(world.User,
            new() { ExpectedVersion = secondDetail.Version, Changes = [TextChange()] }).BaselineHash);
        world.Secondary.Data.CustomValue = "changed affected data";
        var changed = world.Gateway.Preview(world.User, new() { ExpectedVersion = world.Gateway.Get(world.User).Version, Changes = [TextChange()] });
        Assert.NotEqual(second.BaselineHash, changed.BaselineHash);
        world.Secondary.Data.SetSchema(SchemaTests.Schema() with { SingleValued = true });
        var schemaChanged = world.Gateway.Preview(world.User, new() { ExpectedVersion = world.Gateway.Get(world.User).Version, Changes = [TextChange()] });
        Assert.NotEqual(changed.BaselineHash, schemaChanged.BaselineHash);
        Assert.Equal(0, world.Server.TotalWrites);
    }
    [Fact]
    public void SdBaselineAndCanonicalProposalBindSelectedControlBitsNotUneditedOwner()
    {
        using var dc = new DirectoryFixture { Descriptor = Sd() };
        var first = dc.Gateway.Preview(dc.User, Proposal(dc, SdChange()));
        Assert.True(first.RequiresApproval);
        var canonical = new RawSecurityDescriptor(Convert.FromBase64String(first.Changes[0].Values[0]), 0);
        Assert.Null(canonical.Owner);
        Assert.Null(canonical.Group);
        Assert.Null(canonical.SystemAcl);
        dc.Descriptor = Sd("O:BAG:BAD:(A;;CR;;;WD)");
        var ownerChanged = dc.Gateway.Preview(dc.User, Proposal(dc, SdChange()));
        Assert.Equal(first.BaselineHash, ownerChanged.BaselineHash);
        dc.Descriptor = Sd("O:BAG:BAD:P(A;;CR;;;WD)");
        var protectedChanged = dc.Gateway.Preview(dc.User, Proposal(dc, SdChange()));
        Assert.NotEqual(first.BaselineHash, protectedChanged.BaselineHash);
        var ownerReview = dc.Gateway.Preview(dc.User, Proposal(dc, SdChange(flags: 1)));
        Assert.NotEqual(protectedChanged.BaselineHash, ownerReview.BaselineHash);
    }
    [Fact]
    public void PreviewCannotTurnMissingDescriptorReadIntoEmptyBaseline()
    {
        using var dc = new DirectoryFixture();
        var proof = dc.Proof;
        dc.BeforeSearch = s => s.SdFlags is not null
            ? new([new(dc.UserDn, new Dictionary<string, IReadOnlyList<byte[]>> { ["nTSecurityDescriptor"] = [] })]) : null;
        Assert.Equal("preview_unreadable_attribute", Assert.Throws<AgentException>(() =>
            dc.Gateway.Preview(dc.User, new() { ExpectedVersion = proof, Changes = [SdChange()] })).Code);
    }
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task ActualSchemaSdIncludingMixedCustomBatchesRequiresApprovalBeforeBegin(bool custom)
    {
        using var dc = new DirectoryFixture();
        using var journal = new JournalFixture();
        if (custom) dc.SetSchema(SchemaTests.Schema("2.5.5.15", "customAttribute", 66));
        var request = new UpdateAttributes
        {
            OperationId = Guid.NewGuid(), SubmissionId = Guid.NewGuid(), ExpectedVersion = dc.Proof, Confirmed = true,
            Changes = [new() { Name = "description", Values = ["normal"] },
                SdChange(custom ? "customAttribute" : "nTSecurityDescriptor", custom ? 15 : 4)]
        };
        var coordinator = new OperationCoordinator(dc.Gateway, journal.Journal, NullLogger<OperationCoordinator>.Instance);
        Assert.Equal("approval_required", (await Assert.ThrowsAsync<AgentException>(() =>
            coordinator.Execute(Guid.NewGuid(), dc.User, request))).Code);
        Assert.Empty(journal.Journal.List(null, 50, null).Items);
        Assert.Equal(0, dc.Session.Writes);
    }
    [Fact]
    public async Task SelfApprovalIsAllowedPersistedAndIdempotentAfterRestart()
    {
        using var dc = new DirectoryFixture();
        using var journal = new JournalFixture();
        var actor = Guid.NewGuid();
        var request = Approved(dc, actor, TextChange(), SdChange());
        var coordinator = new OperationCoordinator(dc.Gateway, journal.Journal, NullLogger<OperationCoordinator>.Instance);
        var results = await Task.WhenAll(Enumerable.Range(0, 6).Select(_ => coordinator.Execute(actor, dc.User, request)));
        Assert.All(results, operation =>
        {
            Assert.Equal("succeeded", operation.Status);
            Assert.Equal(request.OperationId, operation.ApprovalRequestId);
            Assert.Equal(actor, operation.RequesterId);
            Assert.Equal(actor, operation.ApproverId);
            Assert.Equal(actor, operation.ActorId);
        });
        var recovered = new SqliteOperationJournal(journal.DatabasePath, journal.Key, journal.Cursors);
        var noDirectory = new FakeGateway { PrepareFailure = new InvalidOperationException("No new LDAP allowed.") };
        coordinator = new(noDirectory, recovered, NullLogger<OperationCoordinator>.Instance);
        Assert.Equal("succeeded", (await coordinator.Execute(actor, dc.User, request)).Status);
        Assert.Equal(0, noDirectory.Prepares);
        Assert.Equal(1, dc.Session.Writes);
    }
    [Fact]
    public async Task ActorMismatchAndInvalidApprovalIdsCannotReachPrepareOrJournal()
    {
        using var dc = new DirectoryFixture();
        using var journal = new JournalFixture();
        var actor = Guid.NewGuid();
        var coordinator = new OperationCoordinator(dc.Gateway, journal.Journal, NullLogger<OperationCoordinator>.Instance);
        var request = Approved(dc, actor, SdChange());
        Assert.Equal("approval_context_invalid", (await Assert.ThrowsAsync<AgentException>(() =>
            coordinator.Execute(Guid.NewGuid(), dc.User, request))).Code);
        foreach (var context in new[]
        {
            new ApprovalContext { RequestId = Guid.NewGuid(), RequesterId = actor, ApproverId = actor },
            new ApprovalContext { RequestId = request.OperationId, RequesterId = Guid.Empty, ApproverId = actor },
            new ApprovalContext { RequestId = request.OperationId, RequesterId = actor, ApproverId = Guid.Empty }
        })
        {
            var invalid = new UpdateAttributes
            {
                OperationId = request.OperationId, SubmissionId = request.SubmissionId, ExpectedVersion = request.ExpectedVersion, Confirmed = true,
                Changes = request.Changes, ApprovalContext = context
            };
            Assert.Equal("approval_context_invalid", (await Assert.ThrowsAsync<AgentException>(() =>
                coordinator.Execute(actor, dc.User, invalid))).Code);
        }
        Assert.Equal(0, dc.Session.Writes);
        Assert.Empty(journal.Journal.List(null, 50, null).Items);
    }
    [Fact]
    public void ApprovalContextDoesNotBypassValuesFlagsEffectiveRightsOrSecretRejection()
    {
        using var dc = new DirectoryFixture();
        foreach (var change in new[]
        {
            new AttributeChange { Name = "nTSecurityDescriptor", Values = [Sd()], SecurityDescriptorFlags = 8 },
            new AttributeChange { Name = "nTSecurityDescriptor", Values = ["not-base64"], SecurityDescriptorFlags = 4 },
            new AttributeChange { Name = "notEffective", Values = ["no"] },
            new AttributeChange { Name = "customConfidential", Values = ["never-echo"] }
        })
            Assert.Throws<AgentException>(() => dc.Gateway.Prepare(dc.User, Approved(dc, Guid.NewGuid(), change)));
        dc.SetSchema(SchemaTests.Schema("2.5.5.15", "customSd", 66));
        Assert.True(dc.Gateway.Preview(dc.User, Proposal(dc, SdChange("customSd", 15))).RequiresApproval);
        Assert.Equal("unsupported_partial_sd_attribute", Assert.Throws<AgentException>(() =>
            dc.Gateway.Preview(dc.User, Proposal(dc, SdChange("customSd", 4)))).Code);
        Assert.Equal(0, dc.Session.Writes);
    }
    [Fact]
    public void OwnPasswordUsesExactlyOldDeleteThenNewAddAndClearsBothBuffers()
    {
        using var dc = new DirectoryFixture { Descriptor = Sd() };
        var request = Own(dc, dc.Proof);
        var buffers = new List<byte[]>();
        dc.Session.OnWrite = native =>
        {
            var modify = Assert.IsType<ModifyRequest>(native);
            Assert.Equal(LdapNames.GuidBinding(dc.User), modify.DistinguishedName);
            Assert.Equal(2, modify.Modifications.Count);
            Assert.Equal(DirectoryAttributeOperation.Delete, modify.Modifications[0].Operation);
            Assert.Equal(DirectoryAttributeOperation.Add, modify.Modifications[1].Operation);
            for (var i = 0; i < 2; i++)
            {
                Assert.Equal("unicodePwd", modify.Modifications[i].Name);
                var bytes = Assert.IsType<byte[]>(Assert.Single(modify.Modifications[i].Cast<object>()));
                Assert.Equal("\"" + (i == 0 ? request.CurrentPassword : request.NewPassword) + "\"", Encoding.Unicode.GetString(bytes));
                buffers.Add(bytes);
            }
            return WriteOutcome.Success;
        };
        using (var prepared = dc.Gateway.Prepare(dc.User, request)) Assert.Equal("succeeded", prepared.Submit().Status);
        Assert.Equal(2, buffers.Count);
        Assert.All(buffers.SelectMany(b => b), b => Assert.Equal((byte)0, b));
        Assert.DoesNotContain(dc.Session.Searches.SelectMany(s => s.Attributes), n => n == "unicodePwd");
        Assert.Equal(1, dc.Session.Writes);
    }
    [Theory]
    [InlineData(514, 0, 0)]
    [InlineData(0, 0, 0)]
    [InlineData(576, 0, 0)]
    [InlineData(512, 16, 0)]
    [InlineData(512, 0, 1)]
    public void DisabledNonOrdinaryCannotChangeLockedOrExpiredUsersAreRejected(long control, long computed, long expires)
    {
        using var dc = new DirectoryFixture { Descriptor = Sd(), UserAccountControl = control, ComputedControl = computed, AccountExpires = expires };
        Assert.Equal("password_change_not_permitted", Assert.Throws<AgentException>(() =>
            dc.Gateway.Prepare(dc.User, Own(dc, dc.Proof))).Code);
        Assert.Equal(0, dc.Session.Writes);
    }
    [Theory]
    [InlineData("O:SYG:SYD:(D;;CR;;;PS)(A;;CR;;;WD)")]
    [InlineData("O:SYG:SYD:(D;;CR;;;WD)(A;;CR;;;PS)")]
    [InlineData("O:SYG:SYD:(D;;CR;;;S-1-5-21-1-2-3-513)(A;;CR;;;WD)")]
    [InlineData("O:SYG:SYD:(OA;;CR;00299570-246d-11d0-a768-00aa006e0529;;WD)")]
    public void ChangePasswordRespectsSelfEveryoneAndGroupDenyAndDoesNotUseResetRight(string sddl)
    {
        using var dc = new DirectoryFixture { Descriptor = Sd(sddl) };
        Assert.Equal("password_change_not_permitted", Assert.Throws<AgentException>(() =>
            dc.Gateway.Prepare(dc.User, Own(dc, dc.Proof))).Code);
        Assert.Equal(0, dc.Session.Writes);
    }
    [Fact]
    public void UnsupportedConditionalPasswordRightsFailClosed()
    {
        var acl = new RawAcl(2, 1);
        acl.InsertAce(0, new CommonAce(AceFlags.None, AceQualifier.AccessAllowed, 0x100,
            new SecurityIdentifier("S-1-1-0"), true, []));
        var descriptor = new RawSecurityDescriptor(ControlFlags.DiscretionaryAclPresent | ControlFlags.SelfRelative, null, null, null, acl);
        var bytes = new byte[descriptor.BinaryLength];
        descriptor.GetBinaryForm(bytes, 0);
        using var dc = new DirectoryFixture { Descriptor = Convert.ToBase64String(bytes) };
        Assert.Equal("password_change_rights_unavailable", Assert.Throws<AgentException>(() =>
            dc.Gateway.Prepare(dc.User, Own(dc, dc.Proof))).Code);
    }
    [Fact]
    public void OwnPasswordSubjectMismatchCannotBeAuthorizedByGuidOrProofAlone()
    {
        using var dc = new DirectoryFixture { Descriptor = Sd() };
        var request = Own(dc, dc.Proof);
        var other = new ChangePassword
        {
            OperationId = request.OperationId, SubmissionId = request.SubmissionId, ExpectedVersion = request.ExpectedVersion, Confirmed = true,
            SubjectSid = "S-1-5-21-1-2-3-1999", CurrentPassword = request.CurrentPassword, NewPassword = request.NewPassword
        };
        Assert.Equal("subject_mismatch", Assert.Throws<AgentException>(() => dc.Gateway.Prepare(dc.User, other)).Code);
        Assert.Equal(0, dc.Session.Writes);
    }
    [Theory]
    [InlineData("failed")]
    [InlineData("unknown")]
    public async Task WrongOldPasswordPolicyRejectionAndUncertaintyNeverRetryOnAnotherDc(string status)
    {
        using var world = new DcWorld();
        world.Primary.Data.Descriptor = Sd();
        world.Secondary.Data.Descriptor = Sd();
        world.Primary.OnWrite = _ => status == "failed" ? WriteOutcome.Rejected : throw new LdapException(85, "private-diagnostic");
        var request = Own(world.Primary.Data, world.Gateway.Get(world.User).Version);
        var result = await world.Coordinator.Execute(world.Actor, world.User, request);
        Assert.Equal(status, result.Status);
        Assert.Equal("password_change", result.Action);
        world.Primary.Offline = true;
        world.Gateway.Get(world.User);
        var opens = world.Server.TotalOpens;
        Assert.Equal(status, (await world.Coordinator.Execute(world.Actor, world.User, request)).Status);
        Assert.Equal(opens, world.Server.TotalOpens);
        Assert.Equal(1, world.Server.TotalWrites);
        Assert.Equal(0, world.Secondary.Writes);
        foreach (var file in Directory.EnumerateFiles(world.Journal.DirectoryPath))
        {
            var contents = Encoding.Latin1.GetString(File.ReadAllBytes(file));
            Assert.DoesNotContain("old-isolated", contents);
            Assert.DoesNotContain("new-isolated", contents);
        }
        Assert.DoesNotContain(world.Logs.Messages, s => s.Contains("private-diagnostic") || s.Contains("old-isolated") || s.Contains("new-isolated"));
    }
    [Fact]
    public void ResetRejectsNeverExpireAndMissingPwdLastSetPermissionWithoutChangingFlags()
    {
        using var dc = new DirectoryFixture { UserAccountControl = 512 | 0x10000 };
        Assert.Equal("password_reset_not_permitted", Assert.Throws<AgentException>(() =>
            dc.Gateway.Prepare(dc.User, JournalTests.Password(version: dc.Proof))).Code);
        dc.UserAccountControl = 512;
        dc.SetSchema(SchemaTests.Schema("2.5.5.16", "pwdLastSet", 65) with { SystemOnly = true });
        Assert.Equal("password_reset_not_permitted", Assert.Throws<AgentException>(() =>
            dc.Gateway.Prepare(dc.User, JournalTests.Password(version: dc.Proof))).Code);
        Assert.Equal(0, dc.Session.Writes);
    }
    [Fact]
    public void PasswordChangeRightsAreRecheckedAtSubmissionBoundary()
    {
        using var dc = new DirectoryFixture { Descriptor = Sd() };
        using var prepared = dc.Gateway.Prepare(dc.User, Own(dc, dc.Proof));
        dc.Descriptor = Sd("O:SYG:SYD:(D;;CR;;;PS)(A;;CR;;;WD)");
        Assert.Equal(WriteOutcome.NotSubmitted, prepared.Submit());
        Assert.Equal(0, dc.Session.Writes);
    }
    [Fact]
    public void ApprovalColumnsMigrateAdditivelyAndLegacyNoContextDigestIsUnchanged()
    {
        using var journal = new JournalFixture();
        var actor = Guid.NewGuid(); var user = Guid.NewGuid();
        var request = new UpdateAttributes { OperationId = Guid.NewGuid(), SubmissionId = Guid.Empty, ExpectedVersion = TestProofs.For(user), Confirmed = true, Changes = [TextChange()] };
        using var hmac = IncrementalHash.CreateHMAC(HashAlgorithmName.SHA256, journal.Key);
        hmac.AppendData(Encoding.UTF8.GetBytes($"mountain-directory-request-v1:{actor:D}:{user:D}:attributes:"));
        var legacyJson = JsonSerializer.SerializeToUtf8Bytes(new
        {
            changes = request.Changes, action = request.Action, attribute_names = request.AttributeNames,
            operation_id = request.OperationId, expected_version = request.ExpectedVersion, confirmed = true
        }, Contract.Json);
        hmac.AppendData(legacyJson);
        var oldDigest = hmac.GetHashAndReset();
        Assert.Equal(oldDigest, journal.Journal.Digest(actor, user, request));
        journal.SeedLegacy(actor, user, request, oldDigest);
        using (var connection = new SqliteConnection("Data Source=" + journal.DatabasePath + ";Pooling=False"))
        {
            connection.Open();
            using var command = connection.CreateCommand();
            command.CommandText = "ALTER TABLE operations DROP COLUMN approval_request_id; ALTER TABLE operations DROP COLUMN requester_id; ALTER TABLE operations DROP COLUMN approver_id;";
            command.ExecuteNonQuery();
        }
        var recovered = new SqliteOperationJournal(journal.DatabasePath, journal.Key, journal.Cursors);
        var old = recovered.FindMatching(request.OperationId, oldDigest)!;
        Assert.Equal("succeeded", old.Status);
        Assert.Null(old.ApprovalRequestId);
        Assert.Null(old.RequesterId);
        Assert.Null(old.ApproverId);
    }
    [Fact]
    public async Task NativeHttpV2RoutesAreNoStorePreviewReadOnlyAndRawSdCannotBypassApproval()
    {
        using var dc = new DirectoryFixture { Descriptor = Sd() };
        await using var api = await ApiFixture.Create(dc.Gateway);
        using var sid = await api.Client.GetAsync("/v1/users/by-sid/" + dc.SubjectSid);
        Assert.Equal(HttpStatusCode.OK, sid.StatusCode);
        using var previewBody = Body(Proposal(dc, SdChange()));
        using var preview = await api.Client.PostAsync($"/v1/users/{dc.User}/preview-attributes", previewBody);
        Assert.Equal(HttpStatusCode.OK, preview.StatusCode);
        Assert.True(preview.Headers.CacheControl!.NoStore);
        using var json = JsonDocument.Parse(await preview.Content.ReadAsStringAsync());
        Assert.Equal(["baseline_hash", "changes", "requires_approval", "user"], json.RootElement.EnumerateObject().Select(p => p.Name).Order());
        Assert.True(json.RootElement.GetProperty("requires_approval").GetBoolean());
        Assert.Empty(api.Journal.Journal.List(null, 50, null).Items);
        var direct = new UpdateAttributes { OperationId = Guid.NewGuid(), SubmissionId = Guid.NewGuid(), ExpectedVersion = dc.Proof, Confirmed = true, Changes = [SdChange()] };
        using var directBody = Body(direct);
        using var rejected = await api.Client.PostAsync($"/v1/users/{dc.User}/attributes", directBody);
        Assert.Equal(HttpStatusCode.Forbidden, rejected.StatusCode);
        Assert.Equal(0, dc.Session.Writes);
        using var ownBody = Body(Own(dc, dc.Proof));
        using var own = await api.Client.PostAsync($"/v1/users/{dc.User}/password/change", ownBody);
        Assert.Equal(HttpStatusCode.OK, own.StatusCode);
        var text = await own.Content.ReadAsStringAsync();
        Assert.DoesNotContain("old-isolated", text);
        Assert.DoesNotContain("new-isolated", text);
        Assert.Equal("password_change", JsonSerializer.Deserialize<Operation>(text, Contract.Json)!.Action);
        api.Client.DefaultRequestHeaders.Remove("X-Mountain-Actor-Id");
        using var missingActor = await api.Client.GetAsync("/v1/users/by-sid/" + dc.SubjectSid);
        Assert.Equal(HttpStatusCode.BadRequest, missingActor.StatusCode);
    }
    private static StringContent Body<T>(T value) => new(JsonSerializer.Serialize(value, Contract.Json), Encoding.UTF8, "application/json");

    [Fact]
    public async Task FailedOriginalDcCannotSubmitOldPasswordChangeProofOnMatchingUsnReplica()
    {
        using var world = new DcWorld();
        world.Primary.Data.Descriptor = Sd();
        world.Secondary.Data.Descriptor = Sd();
        var request = Own(world.Primary.Data, world.Gateway.Get(world.User).Version);
        world.Primary.Offline = true;
        Assert.Equal("dc_changed", (await Assert.ThrowsAsync<AgentException>(() =>
            world.Coordinator.Execute(world.Actor, world.User, request))).Code);
        Assert.Equal(DcWorld.SecondaryName, world.Selector.Current!.Identity.Fqdn);
        Assert.Empty(world.Journal.Journal.List(null, 50, null).Items);
        Assert.Equal(0, world.Server.TotalWrites);
    }

    [Fact]
    public void SdApprovalCannotCrossASelectionChangeBetweenPrepareAndSubmit()
    {
        using var world = new DcWorld();
        var id = Guid.NewGuid();
        var request = new UpdateAttributes
        {
            OperationId = id, SubmissionId = Guid.NewGuid(), ExpectedVersion = world.Gateway.Get(world.User).Version, Confirmed = true,
            Changes = [SdChange()],
            ApprovalContext = new() { RequestId = id, RequesterId = world.Actor, ApproverId = world.Actor }
        };
        using var prepared = world.Gateway.Prepare(world.User, request);
        world.Primary.Offline = true;
        world.Gateway.Get(world.User);
        Assert.Equal(WriteOutcome.NotSubmitted, prepared.Submit());
        Assert.Equal(0, world.Server.TotalWrites);
    }

    [Fact]
    public void LegacyResetDigestKeepsOriginalMetadataButNewAuditStatesForcedNextLogon()
    {
        using var journal = new JournalFixture();
        var actor = Guid.NewGuid(); var user = Guid.NewGuid();
        var request = JournalTests.Password(version: TestProofs.For(user), submissionId: Guid.Empty);
        using var hmac = IncrementalHash.CreateHMAC(HashAlgorithmName.SHA256, journal.Key);
        hmac.AppendData(Encoding.UTF8.GetBytes($"mountain-directory-request-v1:{actor:D}:{user:D}:password:"));
        hmac.AppendData(JsonSerializer.SerializeToUtf8Bytes(new
        {
            new_password = request.NewPassword, action = "password", attribute_names = new[] { "unicodePwd" },
            operation_id = request.OperationId, expected_version = request.ExpectedVersion, confirmed = true
        }, Contract.Json));
        Assert.Equal(hmac.GetHashAndReset(), journal.Journal.Digest(actor, user, request));
        var bound = JournalTests.Password(version: request.ExpectedVersion);
        Assert.Equal(["unicodePwd", "pwdLastSet"], journal.Journal.Begin(actor, user, bound,
            journal.Journal.Digest(actor, user, bound)).Operation.AttributeNames);
    }

    [Fact]
    public void LegacyRenameDigestAndNullOmissionRemainStable()
    {
        using var journal = new JournalFixture();
        var actor = Guid.NewGuid(); var user = Guid.NewGuid();
        var request = new RenameUser
        {
            OperationId = Guid.NewGuid(), SubmissionId = Guid.Empty, ExpectedVersion = TestProofs.For(user), Confirmed = true,
            NewName = "Reviewed name"
        };
        using var hmac = IncrementalHash.CreateHMAC(HashAlgorithmName.SHA256, journal.Key);
        hmac.AppendData(Encoding.UTF8.GetBytes($"mountain-directory-request-v1:{actor:D}:{user:D}:rename:"));
        hmac.AppendData(JsonSerializer.SerializeToUtf8Bytes(new
        {
            new_name = request.NewName, new_parent_dn = request.NewParentDn, action = "rename",
            attribute_names = request.AttributeNames, operation_id = request.OperationId,
            expected_version = request.ExpectedVersion, confirmed = true
        }, Contract.Json));
        Assert.Equal(hmac.GetHashAndReset(), journal.Journal.Digest(actor, user, request));
    }

    [Theory]
    [InlineData("action", "\"rename\"")]
    [InlineData("attribute_names", "[\"nTSecurityDescriptor\"]")]
    public async Task ComputedMutationMetadataCannotBeSuppliedByClients(string name, string value)
    {
        await using var api = await ApiFixture.Create();
        var request = JsonSerializer.Serialize(JournalTests.Password(), Contract.Json);
        var injected = request[..^1] + ",\"" + name + "\":" + value + "}";
        using var body = new StringContent(injected, Encoding.UTF8, "application/json");
        using var response = await api.Client.PostAsync($"/v1/users/{Guid.NewGuid()}/password", body);
        Assert.Equal(HttpStatusCode.UnprocessableEntity, response.StatusCode);
        Assert.Equal(0, api.Directory.Prepares);
        Assert.Empty(api.Journal.Journal.List(null, 50, null).Items);
    }
}
