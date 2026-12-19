using System.DirectoryServices.Protocols;
using System.Text;
using Mountain.DirectoryAgent;
using Xunit;

namespace DirectoryAgent.Tests;

public sealed class NamesAndRangesTests
{
    [Fact]
    public void FilterEscapesEveryUtf8ByteAndGuidUsesWindowsWireOrder()
    {
        Assert.Equal(@"\2a\29\28\5c\00\c3\a9", LdapNames.Filter("*)(\\\0\u00e9"));
        var guid = Guid.Parse("00112233-4455-6677-8899-aabbccddeeff");
        Assert.Contains(@"objectGUID=\33\22\11\00\55\44\77\66\88\99\aa\bb\cc\dd\ee\ff", LdapNames.UserFilter(guid));
        Assert.Contains("(objectCategory=person)(objectClass=user)", LdapNames.UserFilter(guid));
    }
    [Theory]
    [InlineData("Surname, Given", @"Surname\, Given")]
    [InlineData(" a+b ", @"\ a\+b\ ")]
    [InlineData("#value", @"\#value")]
    [InlineData("A=B", @"A\=B")]
    [InlineData("A\\B", @"A\\B")]
    public void RdnEscapingRoundTripsWithoutScopeInjection(string name, string escaped)
    {
        Assert.Equal(escaped, LdapNames.EscapeRdn(name));
        var root = DistinguishedName.Parse("OU=People,DC=example,DC=invalid");
        var dn = DistinguishedName.Parse("CN=" + escaped + "," + root.Text);
        Assert.True(dn.IsWithin(root));
        Assert.Equal(root.Text, dn.Parent);
    }
    [Fact]
    public void DnScopeUsesParsedRdnsRatherThanStringSuffix()
    {
        var root = DistinguishedName.Parse("OU=People,DC=example,DC=invalid");
        Assert.True(DistinguishedName.Parse(@"CN=A\,B,ou=people,dc=example,dc=invalid").IsWithin(root));
        Assert.False(DistinguishedName.Parse(@"CN=A\,OU\=People,DC=example,DC=invalid").IsWithin(root));
        Assert.False(DistinguishedName.Parse("CN=A,OU=Other,DC=example,DC=invalid").IsWithin(root));
        Assert.True(DistinguishedName.Parse(@"CN=A,OU=Pe\6fple,DC=example,DC=invalid").IsWithin(root));
        Assert.Throws<AgentException>(() => DistinguishedName.Parse("CN=A,DC=example,"));
        Assert.Throws<AgentException>(() => DistinguishedName.Parse(@"CN=A\"));
        Assert.Throws<AgentException>(() => DistinguishedName.Parse("CN=A\0,DC=example"));
    }
    [Fact]
    public void RangesAreFetchedFullyWithExplicitContinuation()
    {
        using var session = new ScriptedSession(search => search.Attributes[0] switch
        {
            "customMulti" => new([Row(("customMulti;range=0-1", ["one", "two"]))]),
            "customMulti;range=2-*" => new([Row(("customMulti;range=2-*", ["three", "four"]))]),
            _ => throw new InvalidOperationException()
        });
        var values = LdapRead.Complete(session, "CN=Test,DC=example,DC=invalid", ["customMulti"]);
        Assert.Equal(["one", "two", "three", "four"], values["customMulti"].Select(Encoding.UTF8.GetString));
        Assert.Equal(2, session.Searches.Count);
    }
    [Theory]
    [InlineData("customMulti;range=1-*")]
    [InlineData("customMulti;range=0-2")]
    [InlineData("customMulti;range=0-bad")]
    public void InvalidRangesNeverProducePartialValues(string range)
    {
        using var session = new ScriptedSession(_ => new([Row((range, ["one", "two"]))]));
        Assert.Throws<AgentException>(() => LdapRead.Complete(session, "CN=Test,DC=example,DC=invalid", ["customMulti"]));
    }
    [Fact]
    public void MissingContinuationFailsExplicitly()
    {
        using var session = new ScriptedSession(search => search.Attributes[0] == "customMulti"
            ? new([Row(("customMulti;range=0-1", ["one", "two"]))]) : new([Row()]));
        Assert.Equal("incomplete_attribute_range", Assert.Throws<AgentException>(() =>
            LdapRead.Complete(session, "CN=Test,DC=example,DC=invalid", ["customMulti"])).Code);
    }
    public static LdapRow Row(params (string Name, string[] Values)[] values) =>
        new("CN=Test,DC=example,DC=invalid", values.ToDictionary(v => v.Name,
            v => (IReadOnlyList<byte[]>)v.Values.Select(Encoding.UTF8.GetBytes).ToArray(), StringComparer.OrdinalIgnoreCase));
}

public sealed class ScriptedSession(Func<LdapSearch, LdapPage> search) : ILdapSession, ILdapSessionFactory
{
    public List<LdapSearch> Searches { get; } = [];
    public Func<DirectoryRequest, WriteOutcome> OnWrite { get; set; } = _ => WriteOutcome.Success;
    public int Writes { get; private set; }
    public LdapPage Search(LdapSearch request) { Searches.Add(request); return search(request); }
    public WriteOutcome Write(DirectoryRequest request) { Writes++; return OnWrite(request); }
    public ILdapSession Open(string domainController, ReadBudget budget) => this;
    public void Dispose() { }
}
