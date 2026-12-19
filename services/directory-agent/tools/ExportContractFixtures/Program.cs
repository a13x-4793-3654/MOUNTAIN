using System.Text.Json;
using System.Security.Cryptography;
using System.Security.AccessControl;
using Mountain.DirectoryAgent;

if (args.Length != 1 || Path.GetFileName(args[0]) != "directory-agent-contract-fixtures.json")
{
    Console.Error.WriteLine("Supply the output path ending in directory-agent-contract-fixtures.json.");
    return 1;
}

var userId = Guid.Parse("11111111-1111-4111-8111-111111111111");
var actorId = Guid.Parse("22222222-2222-4222-8222-222222222222");
var operationId = Guid.Parse("33333333-3333-4333-8333-333333333333");
var options = new AgentOptions
{
    DomainControllerFqdns = ["dc01.example.invalid", "dc02.example.invalid"],
    ExpectedDomainGuid = Guid.Parse("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"),
    ManagedUserBaseDns = ["OU=People,DC=example,DC=invalid"]
};
options.ValidateDirectory();
var selected = new DcSelection(new("dc02.example.invalid", options.ExpectedDomainGuid.Value,
    Guid.Parse("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"), "DC=example,DC=invalid",
    "CN=Schema,CN=Configuration,DC=example,DC=invalid"), Guid.NewGuid(), Guid.NewGuid());
var fixtureKey = RandomNumberGenerator.GetBytes(32);
var signer = new SnapshotProtector(fixtureKey, options);
var version = signer.Sign(userId, selected, "1234567890123");
var verified = signer.Verify(version, userId);
if (verified.SelectionEpoch != selected.SelectionEpoch || verified.InvocationId != selected.Identity.InvocationId)
    throw new InvalidOperationException("Synthetic snapshot verification failed.");
CryptographicOperations.ZeroMemory(fixtureKey);
var summary = new UserSummary(userId, "CN=Example User,OU=People,DC=example,DC=invalid",
    "example.user", "Example User", "example.user@example.invalid");
var descriptor = new RawSecurityDescriptor("O:SYG:SYD:(A;;CR;;;WD)");
var descriptorBytes = new byte[descriptor.BinaryLength];
descriptor.GetBinaryForm(descriptorBytes, 0);
var projectedDescriptor = Convert.ToBase64String(DescriptorProjection.Project(descriptorBytes, 4));
var detail = new UserDetail(summary.Id, summary.Dn, summary.AccountName, summary.DisplayName,
    summary.UserPrincipalName, version,
    [
        new("customCounter", "large_integer", true, true, false, long.MinValue, long.MaxValue,
            ["9223372036854775807"], "present"),
        new("customInteger", "integer", true, true, false, 0, int.MaxValue,
            ["2147483647"], "present"),
        new("objectSid", "sid", true, false, true, null, null,
            ["S-1-5-21-1-2-3-1001"], "present", ReadonlyReason: "schema_system_only"),
        new("customBinary", "binary", true, true, false, 0, 1024,
            [Convert.ToBase64String([0, 1, 2, 3, 255])], "present"),
        new("customEnabled", "boolean", true, true, false, null, null, ["true"], "present"),
        new("nTSecurityDescriptor", "security_descriptor", true, true, false, null, null,
            [Convert.ToBase64String(descriptorBytes)], "present", SecurityDescriptorFlags: 7),
        new("customConfidential", "text", true, true, false, 0, 1024, [], "write_only"),
        new("unicodePwd", "binary", true, false, false, null, null, [], "write_only",
            SpecialAction: "password", ReadonlyReason: "dedicated_operation_required"),
        new("memberOf", "dn", false, false, false, null, null, [], "absent",
            ReadonlyReason: "schema_backlink")
    ], selected.Identity.Fqdn);
var operation = new Operation(operationId, userId, actorId, "attributes", "succeeded",
    ["customCounter", "nTSecurityDescriptor"], "2026-09-17T00:00:00.0000000+00:00",
    "2026-09-17T00:00:01.0000000+00:00", null, WriteOutcome.Success.Message, selected.Identity.Fqdn,
    operationId, actorId, actorId, Guid.Parse("77777777-7777-4777-8777-777777777777"));
var indeterminate = operation with
{
    OperationId = Guid.Parse("44444444-4444-4444-8444-444444444444"),
    SubmissionId = Guid.Parse("88888888-8888-4888-8888-888888888888"),
    ApprovalRequestId = Guid.Parse("44444444-4444-4444-8444-444444444444"),
    Status = WriteOutcome.Unknown.Status,
    Code = WriteOutcome.Unknown.Code,
    Message = WriteOutcome.Unknown.Message,
    CompletedAt = null
};
var passwordChange = operation with
{
    OperationId = Guid.Parse("55555555-5555-4555-8555-555555555555"),
    SubmissionId = Guid.Parse("99999999-9999-4999-8999-999999999999"),
    Action = "password_change", AttributeNames = ["unicodePwd"],
    ApprovalRequestId = null, RequesterId = null, ApproverId = null
};
var reset = passwordChange with
{
    OperationId = Guid.Parse("66666666-6666-4666-8666-666666666666"),
    SubmissionId = Guid.Parse("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"),
    Action = "password", AttributeNames = ["unicodePwd", "pwdLastSet"]
};
var ordinary = passwordChange with
{
    OperationId = Guid.Parse("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"),
    SubmissionId = Guid.Parse("cccccccc-cccc-4ccc-8ccc-cccccccccccc"),
    Action = "attributes", AttributeNames = ["customCounter"]
};
var rename = ordinary with
{
    OperationId = Guid.Parse("dddddddd-dddd-4ddd-8ddd-dddddddddddd"),
    SubmissionId = Guid.Parse("eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"),
    Action = "rename", AttributeNames = ["name", "distinguishedName"]
};
var legacy = reset with
{
    OperationId = Guid.Parse("ffffffff-ffff-4fff-8fff-ffffffffffff"),
    SubmissionId = null, AttributeNames = ["unicodePwd"]
};
var notSubmitted = ordinary with
{
    OperationId = Guid.Parse("12345678-1234-4234-8234-123456789001"),
    SubmissionId = Guid.Parse("12345678-1234-4234-8234-123456789002"),
    Status = WriteOutcome.NotSubmitted.Status, Code = WriteOutcome.NotSubmitted.Code, Message = WriteOutcome.NotSubmitted.Message
};
var rejected = reset with
{
    OperationId = Guid.Parse("12345678-1234-4234-8234-123456789003"),
    SubmissionId = Guid.Parse("12345678-1234-4234-8234-123456789004"),
    Status = WriteOutcome.Rejected.Status, Code = WriteOutcome.Rejected.Code, Message = WriteOutcome.Rejected.Message
};
var preview = new AttributePreview(detail,
    [
        new() { Name = "customCounter", Values = ["123"] },
        new() { Name = "nTSecurityDescriptor", Values = [projectedDescriptor], SecurityDescriptorFlags = 4 }
    ],
    PreviewBaseline.Hash(options.ExpectedDomainGuid.Value, "S-1-5-21-1-2-3", detail, "S-1-5-21-1-2-3-1001",
    [
        new(new("customCounter", "2.5.5.16", 65, true, false, 0, 0, 0, long.MinValue, long.MaxValue),
            false, null, ["9223372036854775807"]),
        new(new("nTSecurityDescriptor", "2.5.5.15", 66, true, false, 0, 0, 0),
            false, 4, [projectedDescriptor])
    ]), true);
var fixtures = new Dictionary<string, JsonElement>
{
    ["status"] = Wire(new DirectoryStatus(true, true, "The directory connector is available.", selected.Identity.Fqdn, true, true)),
    ["user_page"] = Wire(new UserPage([summary])),
    ["user_detail"] = Wire(detail),
    ["operation"] = Wire(operation),
    ["operation_page"] = Wire(new OperationPage([operation, indeterminate, passwordChange, reset, ordinary, rename, legacy, notSubmitted, rejected])),
    ["attribute_preview"] = Wire(preview),
    ["password_change_operation"] = Wire(passwordChange),
    ["reset_operation"] = Wire(reset),
    ["ordinary_attributes_operation"] = Wire(ordinary),
    ["rename_operation"] = Wire(rename),
    ["legacy_operation"] = Wire(legacy),
    ["not_submitted_operation"] = Wire(notSubmitted),
    ["rejected_operation"] = Wire(rejected)
};

var bytes = AgentApi.ResponseJson.Serialize(fixtures);
var outputPath = Path.GetFullPath(args[0]);
var temporaryPath = outputPath + "." + Guid.NewGuid().ToString("N") + ".tmp";
try
{
    using (var output = new FileStream(temporaryPath, FileMode.CreateNew, FileAccess.Write,
               FileShare.None, 4096, FileOptions.WriteThrough))
    {
        output.Write(bytes);
        output.Flush(true);
    }
    File.Move(temporaryPath, outputPath, overwrite: true);
}
finally { if (File.Exists(temporaryPath)) File.Delete(temporaryPath); }
Console.WriteLine($"Exported {fixtures.Count} production-serialized fixture documents ({bytes.Length} bytes).");
return 0;

static JsonElement Wire<T>(T value)
{
    using var document = JsonDocument.Parse(AgentApi.ResponseJson.Serialize(value));
    return document.RootElement.Clone();
}
