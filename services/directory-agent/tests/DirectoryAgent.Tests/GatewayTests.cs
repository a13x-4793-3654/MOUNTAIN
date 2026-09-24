using System.DirectoryServices.Protocols;
using System.Security.Cryptography;
using System.Text;
using Mountain.DirectoryAgent;
using Xunit;

namespace DirectoryAgent.Tests;

public sealed class GatewayTests
{
    [Fact]
    public void DetailDiscoversCustomFieldsAndNeverReadsCredentialOrConfidentialValues()
    {
        var fake = new DirectoryFixture();
        var detail = fake.Gateway.Get(fake.User);
        Assert.Equal("123", fake.Proofs.Verify(detail.Version, fake.User).Usn);
        Assert.Equal(fake.Endpoint, detail.DomainController);
        Assert.True(Assert.Single(detail.Attributes, a => a.Name == "customAttribute").Writable);
        Assert.Equal(["custom-value"], Assert.Single(detail.Attributes, a => a.Name == "customAttribute").Values);
        Assert.Equal("schema_backlink", Assert.Single(detail.Attributes, a => a.Name == "memberOf").ReadonlyReason);
        Assert.Equal("schema_system_only", Assert.Single(detail.Attributes, a => a.Name == "objectGUID").ReadonlyReason);
        Assert.All(detail.Attributes.Where(a => a.Name is "unicodePwd" or "customConfidential" or "msDS-KeyCredentialLink"),
            a => { Assert.Equal("write_only", a.ValueState); Assert.Empty(a.Values); });
        Assert.DoesNotContain(fake.Session.Searches.SelectMany(s => s.Attributes),
            a => a is "unicodePwd" or "customConfidential" or "msDS-KeyCredentialLink");
        Assert.Equal(7, Assert.Single(detail.Attributes, a => a.Name == "nTSecurityDescriptor").SecurityDescriptorFlags);
        Assert.Contains(fake.Session.Searches, s => s.SdFlags == 7);
    }
    [Fact]
    public void UpdateRevalidatesAndSubmitsOneAtomicModifyRequestForAllChanges()
    {
        var fake = new DirectoryFixture();
        fake.Session.OnWrite = request =>
        {
            var modify = Assert.IsType<ModifyRequest>(request);
            Assert.Equal(LdapNames.GuidBinding(fake.User), modify.DistinguishedName);
            Assert.Equal(2, modify.Modifications.Count);
            Assert.Equal(DirectoryAttributeOperation.Replace, modify.Modifications[0].Operation);
            Assert.Equal(DirectoryAttributeOperation.Delete, modify.Modifications[1].Operation);
            return WriteOutcome.Success;
        };
        using var prepared = fake.Gateway.Prepare(fake.User, new UpdateAttributes
        {
            OperationId = Guid.NewGuid(), SubmissionId = Guid.NewGuid(), ExpectedVersion = fake.Proof, Confirmed = true,
            Changes = [new() { Name = "customAttribute", Values = ["updated"] }, new() { Name = "description", Values = [] }]
        });
        Assert.Equal("succeeded", prepared.Submit().Status);
        Assert.Equal(1, fake.Session.Writes);
        Assert.Throws<InvalidOperationException>(() => prepared.Submit());
    }
    [Theory]
    [InlineData("notInSchema")]
    [InlineData("objectGUID")]
    [InlineData("memberOf")]
    [InlineData("constructedField")]
    [InlineData("notEffective")]
    [InlineData("cn")]
    [InlineData("name")]
    [InlineData("distinguishedName")]
    [InlineData("unicodePwd")]
    public void InvalidOrDedicatedAttributesNeverReachWrite(string attribute)
    {
        var fake = new DirectoryFixture();
        var error = Assert.Throws<AgentException>(() => fake.Gateway.Prepare(fake.User, new UpdateAttributes
        {
            OperationId = Guid.NewGuid(), SubmissionId = Guid.NewGuid(), ExpectedVersion = fake.Proof, Confirmed = true,
            Changes = [new() { Name = attribute, Values = ["value"] }]
        }));
        Assert.Equal(403, error.Status);
        Assert.Equal(0, fake.Session.Writes);
    }
    [Fact]
    public void UserScopeAndStaleVersionAreCheckedBeforeSubmission()
    {
        var fake = new DirectoryFixture();
        var proof = fake.Proof;
        fake.Version = "124";
        Assert.Equal(409, Assert.Throws<AgentException>(() => fake.Gateway.Prepare(fake.User, JournalTests.Password(version: proof))).Status);
        Assert.Equal(404, Assert.Throws<AgentException>(() => fake.Gateway.Get(Guid.NewGuid())).Status);
        fake.UserDn = "CN=Example,OU=Other,DC=example,DC=invalid";
        Assert.Equal(403, Assert.Throws<AgentException>(() => fake.Gateway.Get(fake.User)).Status);
        Assert.Equal(0, fake.Session.Writes);
    }
    [Fact]
    public void ResetUsesAtomicUnicodePwdReplaceAndForcedNextLogonWithNoReadback()
    {
        var fake = new DirectoryFixture();
        fake.Session.OnWrite = request =>
        {
            var modify = Assert.IsType<ModifyRequest>(request);
            Assert.Equal(2, modify.Modifications.Count);
            var change = modify.Modifications[0];
            Assert.Equal("unicodePwd", change.Name);
            Assert.Equal(DirectoryAttributeOperation.Replace, change.Operation);
            Assert.Equal("\"isolated-fake-password-never-send-to-ad\"", Encoding.Unicode.GetString((byte[])change[0]));
            Assert.Equal("pwdLastSet", modify.Modifications[1].Name);
            Assert.Equal(DirectoryAttributeOperation.Replace, modify.Modifications[1].Operation);
            Assert.Equal("0", modify.Modifications[1][0]);
            return WriteOutcome.Success;
        };
        using var prepared = fake.Gateway.Prepare(fake.User, JournalTests.Password(version: fake.Proof));
        prepared.Submit();
        Assert.DoesNotContain(fake.Session.Searches.SelectMany(s => s.Attributes), a => a == "unicodePwd");
    }
    [Fact]
    public void SecurityDescriptorWritesCarryOnlyTheExplicitComponentControl()
    {
        var fake = new DirectoryFixture();
        var id = Guid.NewGuid();
        fake.Session.OnWrite = request =>
        {
            var modify = Assert.IsType<ModifyRequest>(request);
            Assert.Equal(SecurityMasks.Dacl, Assert.IsType<SecurityDescriptorFlagControl>(Assert.Single(modify.Controls.Cast<DirectoryControl>())).SecurityMasks);
            Assert.Equal("nTSecurityDescriptor", modify.Modifications[0].Name);
            Assert.Equal(DescriptorProjection.Project(Convert.FromBase64String(SchemaTests.Descriptor()), 4),
                (byte[])modify.Modifications[0][0]);
            return WriteOutcome.Success;
        };
        using var prepared = fake.Gateway.Prepare(fake.User, new UpdateAttributes
        {
            OperationId = id, SubmissionId = Guid.NewGuid(), ExpectedVersion = fake.Proof, Confirmed = true,
            ApprovalContext = new() { RequestId = id, RequesterId = Guid.NewGuid(), ApproverId = Guid.NewGuid() },
            Changes = [new() { Name = "nTSecurityDescriptor", Values = [SchemaTests.Descriptor()], SecurityDescriptorFlags = 4 }]
        });
        prepared.Submit();
    }
    [Fact]
    public void RenameResolvesActualDestinationAndEscapesNewRdnWithoutChangingGuidTarget()
    {
        var fake = new DirectoryFixture();
        fake.Session.OnWrite = request =>
        {
            var rename = Assert.IsType<ModifyDNRequest>(request);
            Assert.Equal(LdapNames.GuidBinding(fake.User), rename.DistinguishedName);
            Assert.Equal(@"cn=New\,Name\+Part", rename.NewName);
            Assert.Equal(DirectoryFixture.BaseDn, rename.NewParentDistinguishedName);
            Assert.True(rename.DeleteOldRdn);
            return WriteOutcome.Success;
        };
        using var prepared = fake.Gateway.Prepare(fake.User, new RenameUser
        {
            OperationId = Guid.NewGuid(), SubmissionId = Guid.NewGuid(), ExpectedVersion = fake.Proof, Confirmed = true,
            NewName = "New,Name+Part", NewParentDn = DirectoryFixture.BaseDn
        });
        prepared.Submit();
        Assert.Contains(fake.Session.Searches, s => s.BaseDn == DirectoryFixture.BaseDn && s.Filter.Contains("(objectClass=organizationalUnit)"));
        Assert.Throws<AgentException>(() => fake.Gateway.Prepare(fake.User, new RenameUser
        {
            OperationId = Guid.NewGuid(), SubmissionId = Guid.NewGuid(), ExpectedVersion = fake.Proof, Confirmed = true,
            NewParentDn = "OU=Other,DC=example,DC=invalid"
        }));
    }
    [Fact]
    public void ReadOnlyControllerIsRejected()
    {
        var fake = new DirectoryFixture { ReadOnlyController = true };
        Assert.Equal("no_healthy_domain_controller", Assert.Throws<AgentException>(() => fake.Gateway.CheckAvailable()).Code);
    }
    [Fact]
    public void SearchEscapesInputAndAlwaysUsesScopedPersonUserFilter()
    {
        var fake = new DirectoryFixture();
        var users = fake.Gateway.Search("*)(objectClass=*)", 1, null);
        Assert.Single(users.Items);
        var query = Assert.Single(fake.Session.Searches, s => s.BaseDn == DirectoryFixture.BaseDn && s.PageSize == 1);
        Assert.Contains("(objectCategory=person)(objectClass=user)", query.Filter);
        Assert.DoesNotContain("*)(objectClass=*)", query.Filter);
        Assert.Contains(@"\2a\29\28", query.Filter);
        Assert.Equal(SearchScope.Subtree, query.Scope);
    }
}

public sealed class DirectoryFixture : IDisposable
{
    public const string BaseDn = "OU=People,DC=example,DC=invalid";
    private const string SchemaDn = "CN=Schema,CN=Configuration,DC=example,DC=invalid";
    private const string NtdsDn = "CN=NTDS Settings,CN=DC,CN=Servers,CN=Site,CN=Sites,CN=Configuration,DC=example,DC=invalid";
    public Guid User { get; }
    public string Endpoint { get; }
    public Guid DomainGuid { get; set; } = Guid.Parse("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa");
    public Guid InvocationId { get; set; } = Guid.NewGuid();
    public string ReportedHostName { get; set; }
    public string DomainDn { get; set; } = "DC=example,DC=invalid";
    public string Version { get; set; } = "123";
    public string DisplayName { get; set; } = "Example";
    public string CustomValue { get; set; } = "custom-value";
    public string SubjectSid { get; set; } = "S-1-5-21-1-2-3-1001";
    public string DomainSid { get; set; } = "S-1-5-21-1-2-3";
    public long UserAccountControl { get; set; } = 512;
    public long ComputedControl { get; set; }
    public long AccountExpires { get; set; }
    public long PasswordLastSet { get; set; } = 132537600000000000;
    public string Descriptor { get; set; } = SchemaTests.Descriptor();
    public string UserDn { get; set; } = "cn=Example," + BaseDn;
    public bool ReadOnlyController { get; set; }
    public ScriptedSession Session { get; }
    public DirectoryGateway Gateway { get; }
    public DcSelector Selector { get; }
    public SnapshotProtector Proofs { get; }
    public string Proof => Gateway.Get(User).Version;
    public Func<LdapSearch, LdapPage?>? BeforeSearch { get; set; }
    private readonly Dictionary<string, AttributeSchema> attributes = new(StringComparer.OrdinalIgnoreCase);
    public void SetSchema(AttributeSchema schema) => attributes[schema.Name] = schema;
    public DirectoryFixture(Guid? user = null, string endpoint = "dc.example.invalid")
    {
        User = user ?? Guid.NewGuid();
        Endpoint = endpoint;
        ReportedHostName = endpoint;
        foreach (var name in new[] { "objectGUID", "distinguishedName", "uSNChanged", "allowedAttributes",
                     "allowedAttributesEffective", "objectClass", "sDRightsEffective", "sAMAccountName", "displayName",
                     "userPrincipalName", "cn", "name", "description", "unicodePwd", "msDS-KeyCredentialLink",
                     "customConfidential", "customAttribute", "memberOf", "constructedField", "notEffective", "nTSecurityDescriptor",
                     "objectSid", "userAccountControl", "pwdLastSet", "msDS-User-Account-Control-Computed",
                     "accountExpires", "tokenGroups", "sIDHistory" })
            attributes[name] = SchemaTests.Schema(name: name);
        attributes["objectGUID"] = SchemaTests.Schema("2.5.5.10", "objectGUID", 4) with { SystemOnly = true };
        attributes["objectSid"] = SchemaTests.Schema("2.5.5.17", "objectSid", 4) with { SystemOnly = true };
        attributes["pwdLastSet"] = SchemaTests.Schema("2.5.5.16", "pwdLastSet", 65) with { SingleValued = true };
        foreach (var name in new[] { "tokenGroups", "sIDHistory" })
            attributes[name] = SchemaTests.Schema("2.5.5.17", name, 4);
        attributes["memberOf"] = attributes["memberOf"] with { LinkId = 3 };
        attributes["constructedField"] = attributes["constructedField"] with { SystemFlags = 4 };
        attributes["customConfidential"] = attributes["customConfidential"] with { SearchFlags = 128 };
        attributes["nTSecurityDescriptor"] = SchemaTests.Schema("2.5.5.15", "nTSecurityDescriptor", 66) with { SingleValued = true };
        Session = new ScriptedSession(Search);
        var options = new AgentOptions { DomainControllerFqdn = endpoint, ManagedUserBaseDns = [BaseDn] };
        var key = RandomNumberGenerator.GetBytes(32);
        Selector = new(options, Session);
        Proofs = new(key, options);
        Gateway = new(options, Selector, Proofs, new CursorProtector(key));
    }
    private LdapPage Search(LdapSearch request)
    {
        if (BeforeSearch?.Invoke(request) is { } overridden) return overridden;
        if (request.BaseDn == "")
            return new([NamesAndRangesTests.Row(("schemaNamingContext", [SchemaDn]), ("dsServiceName", [NtdsDn]),
                ("isSynchronized", ["TRUE"]), ("dnsHostName", [ReportedHostName]), ("defaultNamingContext", [DomainDn]))]);
        if (request.BaseDn == DomainDn && request.Filter == "(objectClass=domainDNS)")
            return new([new(DomainDn, new Dictionary<string, IReadOnlyList<byte[]>>
            {
                ["objectGUID"] = [DomainGuid.ToByteArray()],
                ["objectSid"] = [DirectorySid.Bytes(new System.Security.Principal.SecurityIdentifier(DomainSid))]
            })]);
        if (request.BaseDn == NtdsDn)
            return new([new(NtdsDn, new Dictionary<string, IReadOnlyList<byte[]>>
            {
                ["msDS-isRODC"] = Bytes(ReadOnlyController ? "TRUE" : "FALSE"), ["invocationId"] = [InvocationId.ToByteArray()]
            })]);
        if (request.BaseDn == SchemaDn)
        {
            var rows = attributes.Values.Select(attr => NamesAndRangesTests.Row(
                ("objectClass", ["attributeSchema"]), ("lDAPDisplayName", [attr.Name]),
                ("attributeSyntax", [attr.AttributeSyntax]), ("oMSyntax", [attr.OmSyntax.ToString()]),
                ("isSingleValued", [attr.SingleValued.ToString()]), ("systemOnly", [attr.SystemOnly.ToString()]),
                ("systemFlags", [attr.SystemFlags.ToString()]), ("linkID", [attr.LinkId.ToString()]),
                ("searchFlags", [attr.SearchFlags.ToString()]))).ToList();
            rows.Add(NamesAndRangesTests.Row(("objectClass", ["classSchema"]), ("lDAPDisplayName", ["top"])));
            rows.Add(NamesAndRangesTests.Row(("objectClass", ["classSchema"]), ("lDAPDisplayName", ["user"]),
                ("subClassOf", ["top"]), ("mustContain", ["cn", "sAMAccountName"])));
            return new(rows, []);
        }
        if (request.BaseDn == BaseDn && request.Filter.Contains("(objectClass=organizationalUnit)"))
        {
            if (request.Scope == SearchScope.Base || request.Filter.Contains(LdapNames.Filter(BaseDn)))
                return new([new(BaseDn, new Dictionary<string, IReadOnlyList<byte[]>>())]);
            return new([]);
        }
        if (request.BaseDn == BaseDn && request.Filter.Contains("objectGUID=") && request.Filter != LdapNames.UserFilter(User))
            return new([]);
        if (request.BaseDn == BaseDn && request.Filter.Contains("(objectSid=") &&
            !request.Filter.Contains("(objectSid=" + DirectorySid.Filter(DirectorySid.Parse(SubjectSid)) + ")"))
            return new([]);
        if (request.BaseDn is BaseDn || request.BaseDn == LdapNames.GuidBinding(User))
        {
            var values = new Dictionary<string, IReadOnlyList<byte[]>>(StringComparer.OrdinalIgnoreCase);
            foreach (var name in request.Attributes)
            {
                values[name] = name switch
                {
                    "objectGUID" => [User.ToByteArray()],
                    "objectSid" => [DirectorySid.Bytes(new System.Security.Principal.SecurityIdentifier(SubjectSid))],
                    "userAccountControl" => Bytes(UserAccountControl.ToString()),
                    "msDS-User-Account-Control-Computed" => Bytes(ComputedControl.ToString()),
                    "accountExpires" => Bytes(AccountExpires.ToString()),
                    "pwdLastSet" => Bytes(PasswordLastSet.ToString()),
                    "tokenGroups" => [DirectorySid.Bytes(new System.Security.Principal.SecurityIdentifier(DomainSid + "-513"))],
                    "distinguishedName" => Bytes(UserDn),
                    "uSNChanged" => Bytes(Version),
                    "allowedAttributes" => Bytes(attributes.Keys.ToArray()),
                    "allowedAttributesEffective" => Bytes(attributes.Keys.Where(n => n is not ("notEffective" or "unicodePwd")).ToArray()),
                    "objectClass" => Bytes("top", "user"),
                    "sDRightsEffective" => Bytes("5"),
                    "sAMAccountName" => Bytes("example"),
                    "displayName" => Bytes(DisplayName),
                    "cn" or "name" => Bytes("Example"),
                    "customAttribute" => Bytes(CustomValue),
                    "nTSecurityDescriptor" => [Convert.FromBase64String(Descriptor)],
                    "unicodePwd" or "customConfidential" or "msDS-KeyCredentialLink" => throw new InvalidOperationException("Secret read attempted."),
                    _ => []
                };
            }
            return new([new(UserDn, values)], request.PageSize is not null ? [] : null);
        }
        throw new InvalidOperationException("Unexpected fake LDAP search.");
    }
    private static byte[][] Bytes(params string[] values) => values.Select(Encoding.UTF8.GetBytes).ToArray();
    public void Dispose() { Gateway.Dispose(); Selector.Dispose(); }
}
