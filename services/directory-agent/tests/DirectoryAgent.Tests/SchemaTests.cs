using System.Security.AccessControl;
using System.Text;
using System.Text.Json;
using Mountain.DirectoryAgent;
using Xunit;

namespace DirectoryAgent.Tests;

public sealed class SchemaTests
{
    public static AttributeSchema Schema(string syntax = "2.5.5.12", string name = "customAttribute", int om = 64) =>
        new(name, syntax, om, false, false, 0, 0, 0);
    [Theory]
    [InlineData("2.5.5.12", 64, "text", "Example")]
    [InlineData("2.5.5.8", 1, "boolean", "true")]
    [InlineData("2.5.5.9", 2, "integer", "-2147483648")]
    [InlineData("2.5.5.16", 65, "large_integer", "9223372036854775807")]
    [InlineData("2.5.5.16", 65, "large_integer", "-9223372036854775808")]
    [InlineData("2.5.5.11", 24, "time", "20260917063700.0Z")]
    [InlineData("2.5.5.11", 23, "time", "260917063700Z")]
    [InlineData("2.5.5.1", 127, "dn", "CN=Example,OU=People,DC=example,DC=invalid")]
    [InlineData("2.5.5.2", 6, "oid", "1.2.840.113556")]
    [InlineData("2.5.5.2", 6, "oid", "user")]
    [InlineData("2.5.5.10", 4, "binary", "AAEC//4=")]
    [InlineData("2.5.5.17", 4, "sid", "S-1-5-21-1-2-3-1000")]
    [InlineData("9.9.9", 127, "binary", "AP8A")]
    public void SyntaxRoundTripsLosslessly(string syntax, int om, string kind, string input)
    {
        var schema = Schema(syntax, om: om);
        Assert.Equal(kind, schema.Syntax);
        var encoded = ValueCodec.Encode(schema, input);
        var bytes = encoded is byte[] binary ? binary : Encoding.UTF8.GetBytes((string)encoded);
        Assert.Equal(input, ValueCodec.Decode(schema, bytes));
    }
    [Theory]
    [InlineData("2.5.5.7", "2A864886F7140101010B", "dn_binary", "B:4:00FF:CN=Example,DC=example,DC=invalid")]
    [InlineData("2.5.5.14", "2A864886F7140101010C", "dn_string", "S:3:a:b:CN=Example,DC=example,DC=invalid")]
    public void CompositeDnTypesAreValidated(string syntax, string omClass, string expected, string value)
    {
        var schema = Schema(syntax, om: 127) with { OmObjectClass = omClass };
        Assert.Equal(expected, schema.Syntax);
        Assert.Equal(value, ValueCodec.Encode(schema, value));
        Assert.Throws<AgentException>(() => ValueCodec.Encode(schema, value.Replace(":3:", ":9:").Replace(":4:", ":9:")));
    }
    [Theory]
    [InlineData("2.5.5.9", 2, "2147483648")]
    [InlineData("2.5.5.9", 2, "1.0")]
    [InlineData("2.5.5.16", 65, "9223372036854775808")]
    [InlineData("2.5.5.8", 1, "1")]
    [InlineData("2.5.5.11", 24, "20260230000000Z")]
    [InlineData("2.5.5.11", 24, "2026-09-17T06:00:00Z")]
    [InlineData("2.5.5.2", 6, "1.99.1")]
    [InlineData("2.5.5.10", 4, "bad base64")]
    [InlineData("2.5.5.10", 4, " AA==")]
    [InlineData("2.5.5.5", 22, "non-ASCII-\u00e9")]
    [InlineData("2.5.5.6", 18, "12A")]
    public void InvalidTypesFailBeforeWrites(string syntax, int om, string value) =>
        Assert.Throws<AgentException>(() => ValueCodec.Encode(Schema(syntax, om: om), value));

    [Fact]
    public void SchemaAndEffectiveRestrictionsApplyToCustomAttributes()
    {
        var effective = new HashSet<string>(StringComparer.OrdinalIgnoreCase) { "customAttribute" };
        Assert.Null(SchemaPolicy.ReadonlyReason(Schema(), effective, "cn", 0));
        Assert.Equal("schema_system_only", SchemaPolicy.ReadonlyReason(Schema() with { SystemOnly = true }, effective, "cn", 0));
        Assert.Equal("schema_constructed", SchemaPolicy.ReadonlyReason(Schema() with { SystemFlags = 4 }, effective, "cn", 0));
        Assert.Equal("schema_backlink", SchemaPolicy.ReadonlyReason(Schema() with { LinkId = 3 }, effective, "cn", 0));
        Assert.Equal("not_in_allowed_attributes_effective", SchemaPolicy.ReadonlyReason(Schema(), new HashSet<string>(), "cn", 0));
        Assert.Equal("dedicated_operation_required", SchemaPolicy.ReadonlyReason(Schema(name: "cn"), effective, "cn", 0));
        Assert.Equal("password", SchemaPolicy.SpecialAction("unicodePwd", "cn"));
        Assert.Equal("move", SchemaPolicy.SpecialAction("distinguishedName", "cn"));
    }
    [Theory]
    [InlineData("unicodePwd")]
    [InlineData("dBCSPwd")]
    [InlineData("lmPwdHistory")]
    [InlineData("supplementalCredentials")]
    [InlineData("msDS-KeyCredentialLink")]
    [InlineData("customPassword")]
    [InlineData("msLAPS-EncryptedPassword")]
    [InlineData("ms-Mcs-AdmPwd")]
    [InlineData("customPwd")]
    [InlineData("priorValue")]
    public void CredentialNamesAreNeverReadable(string name) => Assert.True(Schema(name: name).Secret);

    [Fact]
    public void ConfidentialCustomAttributesAreWriteOnlyNotAnAllowlist()
    {
        var schema = Schema(name: "customPrivateData") with { SearchFlags = 128 };
        Assert.True(schema.Secret);
        Assert.Null(SchemaPolicy.ReadonlyReason(schema, new HashSet<string> { schema.Name }, "cn", 0));
    }
    [Fact]
    public void MultiplicityRequiredAndRangeConstraintsApply()
    {
        var change = new AttributeChange { Name = "customAttribute", Values = ["a", "b"] };
        Assert.Equal(2, ValueCodec.ValidateAndEncode(Schema(), change, false, 0).Length);
        Assert.Throws<AgentException>(() => ValueCodec.ValidateAndEncode(Schema() with { SingleValued = true }, change, false, 0));
        Assert.Throws<AgentException>(() => ValueCodec.ValidateAndEncode(Schema(), new() { Name = change.Name, Values = [] }, true, 0));
        Assert.Throws<AgentException>(() => ValueCodec.Encode(Schema() with { RangeUpper = 2 }, "abc"));
        Assert.Throws<AgentException>(() => ValueCodec.Encode(Schema("2.5.5.9", om: 2) with { RangeLower = 1 }, "0"));
        Assert.Throws<AgentException>(() => ValueCodec.Encode(Schema("2.5.5.10", om: 4) with { RangeUpper = 1 }, "AQI="));
        Assert.Throws<AgentException>(() => ValueCodec.ValidateAndEncode(Schema(), new() { Name = change.Name, Values = ["a", "a"] }, false, 0));
    }
    internal static string Descriptor()
    {
        var descriptor = new RawSecurityDescriptor("O:SYG:BAD:(A;;RP;;;AU)");
        var bytes = new byte[descriptor.BinaryLength];
        descriptor.GetBinaryForm(bytes, 0);
        return Convert.ToBase64String(bytes);
    }
    [Fact]
    public void SecurityDescriptorRequiresExplicitEffectiveComponentRights()
    {
        var schema = Schema("2.5.5.15", "nTSecurityDescriptor", 66) with { SingleValued = true };
        Assert.Equal(7, SchemaPolicy.WritableSdFlags(5));
        Assert.Equal(3, SchemaPolicy.WritableSdFlags(1));
        Assert.Equal(8, SchemaPolicy.WritableSdFlags(8));
        var change = new AttributeChange { Name = schema.Name, Values = [Descriptor()], SecurityDescriptorFlags = 4 };
        Assert.Single(ValueCodec.ValidateAndEncode(schema, change, true, 4));
        Assert.Throws<AgentException>(() => ValueCodec.ValidateAndEncode(schema, change, true, 1));
        Assert.Throws<AgentException>(() => ValueCodec.ValidateAndEncode(schema,
            new() { Name = schema.Name, Values = [Descriptor()] }, true, 15));
        Assert.Throws<AgentException>(() => ValueCodec.Encode(schema, "AAECAw==", 4));
        Assert.Throws<AgentException>(() => ValueCodec.Encode(schema, Descriptor(), 8));
        var bytes = Convert.FromBase64String(Descriptor());
        Assert.Throws<AgentException>(() => ValueCodec.Encode(schema, Convert.ToBase64String([.. bytes, 0]), 4));
    }
    [Fact]
    public void CustomSecurityDescriptorSupportsExplicitWholeValueReplacement()
    {
        var schema = Schema("2.5.5.15", "customDescriptor", 66);
        Assert.Single(ValueCodec.ValidateAndEncode(schema,
            new() { Name = schema.Name, Values = [Descriptor()], SecurityDescriptorFlags = 15 }, false, 0));
        Assert.Throws<AgentException>(() => ValueCodec.ValidateAndEncode(schema,
            new() { Name = schema.Name, Values = [Descriptor()], SecurityDescriptorFlags = 4 }, false, 0));
    }
    [Fact]
    public void ContractStrictlyUsesSnakeCaseAndDoesNotSerializeRequestValuesViaToString()
    {
        var id = Guid.NewGuid();
        var submission = Guid.NewGuid();
        var payload = $$"""{"operation_id":"{{id}}","submission_id":"{{submission}}","expected_version":"{{TestProofs.Sample}}","confirmed":true,"new_password":"isolated-test-value"}""";
        var request = JsonSerializer.Deserialize<ResetPassword>(payload, Contract.Json)!;
        Contract.Validate(request);
        Assert.Equal(id, request.OperationId);
        Assert.Equal(submission, request.SubmissionId);
        Assert.DoesNotContain("isolated-test-value", request.ToString()!);
        Assert.Throws<JsonException>(() => JsonSerializer.Deserialize<ResetPassword>(payload.Replace("\"confirmed\"", "\"Confirmed\""), Contract.Json));
        Assert.Throws<JsonException>(() => JsonSerializer.Deserialize<ResetPassword>(payload.Replace("\"confirmed\":true", "\"confirmed\":true,\"confirmed\":false"), Contract.Json));
        Assert.Throws<JsonException>(() => JsonSerializer.Deserialize<ResetPassword>(payload.Replace("\"confirmed\":true,", ""), Contract.Json));
        var operation = new Operation(id, Guid.NewGuid(), Guid.NewGuid(), "password", "succeeded",
            ["unicodePwd"], "2026-09-17T00:00:00Z", null, null, "The operation succeeded.");
        using var json = JsonDocument.Parse(JsonSerializer.Serialize(operation, Contract.Json));
        Assert.Equal(["operation_id", "user_id", "actor_id", "action", "status", "attribute_names", "started_at", "message"],
            json.RootElement.EnumerateObject().Select(p => p.Name));
        Assert.DoesNotContain("new_password", json.RootElement.GetRawText());
    }
    [Fact]
    public void MutationAndPagingBoundsAreEnforced()
    {
        Assert.Throws<AgentException>(() => Contract.Validate(new ResetPassword
        { OperationId = Guid.NewGuid(), SubmissionId = Guid.NewGuid(), ExpectedVersion = TestProofs.Sample, Confirmed = false, NewPassword = "test" }));
        Assert.Throws<AgentException>(() => Contract.Validate(new RenameUser
        { OperationId = Guid.NewGuid(), SubmissionId = Guid.NewGuid(), ExpectedVersion = TestProofs.Sample, Confirmed = true }));
        Assert.Throws<AgentException>(() => Contract.Validate(new UpdateAttributes
        {
            OperationId = Guid.NewGuid(), SubmissionId = Guid.NewGuid(), ExpectedVersion = TestProofs.Sample, Confirmed = true,
            Changes = [new() { Name = "description", Values = ["one"] }, new() { Name = "DESCRIPTION", Values = ["two"] }]
        }));
        Assert.Throws<AgentException>(() => Contract.ValidatePage(new string('q', 101), 50, null));
        Assert.Throws<AgentException>(() => Contract.ValidatePage("", 101, null));
        Assert.Throws<AgentException>(() => Contract.ValidatePage("", 0, null));
        Assert.Throws<AgentException>(() => Contract.ValidatePage("", 50, new string('c', 4097)));
        Contract.ValidatePage(new string('q', 100), 100, null);
    }
}
