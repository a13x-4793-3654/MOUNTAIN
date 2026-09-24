using System.Text.Json;
using System.Text.Json.Serialization;
using System.Text.RegularExpressions;

namespace Mountain.DirectoryAgent;

public static partial class Contract
{
    public const long MaxBodyBytes = 2 * 1024 * 1024;
    public const int MaxResponseBytes = 8 * 1024 * 1024;
    public static readonly JsonSerializerOptions Json = new()
    {
        PropertyNamingPolicy = JsonNamingPolicy.SnakeCaseLower,
        PropertyNameCaseInsensitive = false,
        UnmappedMemberHandling = JsonUnmappedMemberHandling.Disallow,
        AllowDuplicateProperties = false,
        DefaultIgnoreCondition = JsonIgnoreCondition.WhenWritingNull,
        MaxDepth = 32
    };

    [GeneratedRegex("^[A-Za-z][A-Za-z0-9-]{0,255}$", RegexOptions.CultureInvariant)]
    public static partial Regex AttributeName();
    [GeneratedRegex(@"^dv1\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]{43}$", RegexOptions.CultureInvariant)]
    public static partial Regex Version();

    public static void Validate(Mutation request)
    {
        ValidateSubmissionId(request.SubmissionId);
        if (request.OperationId == Guid.Empty || request.Confirmed != true ||
            request.ExpectedVersion is null || request.ExpectedVersion.Length > 4096 || !Version().IsMatch(request.ExpectedVersion))
            throw AgentException.Validation();
        switch (request)
        {
            case UpdateAttributes update:
                ValidateChanges(update.Changes);
                if (update.ApprovalContext is { } approval &&
                    (approval.RequestId != update.OperationId || approval.RequesterId == Guid.Empty || approval.ApproverId == Guid.Empty))
                    throw AgentException.Forbidden("approval_context_invalid");
                break;
            case ResetPassword password:
                ValidatePassword(password.NewPassword);
                break;
            case ChangePassword password:
                ValidatePassword(password.CurrentPassword);
                ValidatePassword(password.NewPassword);
                _ = DirectorySid.Parse(password.SubjectSid);
                break;
            case RenameUser rename:
                if (rename.NewName is null && rename.NewParentDn is null ||
                    rename.NewName is not null && (rename.NewName.Length is < 1 or > 256 ||
                        rename.NewName.Contains('\0') || !ValueCodec.IsValidUnicode(rename.NewName)) ||
                    rename.NewParentDn is not null && rename.NewParentDn.Length is < 1 or > 2048)
                    throw AgentException.Validation();
                if (rename.NewParentDn is not null)
                    DistinguishedName.Parse(rename.NewParentDn);
                break;
            default:
                throw AgentException.Validation();
        }
    }

    public static void ValidateSubmissionId(Guid value)
    {
        Span<byte> bytes = stackalloc byte[16];
        value.TryWriteBytes(bytes, bigEndian: true, out _);
        if ((bytes[6] >> 4) != 4 || (bytes[8] & 0xc0) != 0x80)
            throw AgentException.Validation();
    }

    public static void Validate(PreviewAttributes request)
    {
        if (request.ExpectedVersion is null || request.ExpectedVersion.Length > 4096 || !Version().IsMatch(request.ExpectedVersion))
            throw AgentException.Validation();
        ValidateChanges(request.Changes);
    }
    private static void ValidatePassword(string value)
    {
        if (string.IsNullOrEmpty(value) || value.Length > 256 || value.Contains('\0') || !ValueCodec.IsValidUnicode(value))
            throw AgentException.Validation();
    }
    private static void ValidateChanges(List<AttributeChange> changes)
    {
        if (changes is null || changes.Count is < 1 or > 200) throw AgentException.Validation();
        var names = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        foreach (var change in changes)
            if (change is null || change.Name is null || !AttributeName().IsMatch(change.Name) ||
                !names.Add(change.Name) || change.Values is null || change.Values.Count > 5000 ||
                change.Values.Any(v => v is null || v.Length > 1_048_576) || change.SecurityDescriptorFlags is < 1 or > 15)
                throw AgentException.Validation();
    }

    public static void ValidatePage(string query, int limit, string? cursor)
    {
        if (query.Length > 100 || query.Contains('\0') || !ValueCodec.IsValidUnicode(query) ||
            limit is < 1 or > 100 || cursor?.Length > 4096)
            throw AgentException.Validation();
    }
    public static void RejectComputedInputs(ReadOnlySpan<byte> json)
    {
        var reader = new Utf8JsonReader(json);
        while (reader.Read())
            if (reader.TokenType == JsonTokenType.PropertyName && reader.CurrentDepth == 1 &&
                (reader.ValueTextEquals("action"u8) || reader.ValueTextEquals("attribute_names"u8)))
                throw AgentException.Validation();
    }
}

public sealed record DirectoryStatus(bool Enabled, bool Available, string Message,
    string? ActiveDomainController = null, bool FailoverEnabled = false, bool Degraded = false, int ProtocolVersion = 3);
public record UserSummary(Guid Id, string Dn, string AccountName, string DisplayName, string? UserPrincipalName);
public sealed record UserPage(IReadOnlyList<UserSummary> Items, string? NextCursor = null);
public sealed record DirectoryAttribute(
    string Name, string Syntax, bool SingleValued, bool Writable, bool Required,
    long? RangeLower, long? RangeUpper, IReadOnlyList<string> Values, string ValueState,
    string? SpecialAction = null, string? ReadonlyReason = null, int? SecurityDescriptorFlags = null);
public sealed record UserDetail(
    Guid Id, string Dn, string AccountName, string DisplayName, string? UserPrincipalName,
    string Version, IReadOnlyList<DirectoryAttribute> Attributes, string? DomainController = null)
    : UserSummary(Id, Dn, AccountName, DisplayName, UserPrincipalName);

// Classes intentionally do not synthesize record ToString() methods containing request values.
public abstract class Mutation
{
    public required Guid OperationId { get; init; }
    public required Guid SubmissionId { get; init; }
    public required string ExpectedVersion { get; init; }
    public required bool Confirmed { get; init; }
    [JsonIgnore] public abstract string Action { get; }
    [JsonIgnore] public abstract IReadOnlyList<string> AttributeNames { get; }
}
public sealed class AttributeChange
{
    public required string Name { get; init; }
    public required List<string> Values { get; init; }
    public int? SecurityDescriptorFlags { get; init; }
}
public sealed class UpdateAttributes : Mutation
{
    public required List<AttributeChange> Changes { get; init; }
    public ApprovalContext? ApprovalContext { get; init; }
    [JsonIgnore] public override string Action => "attributes";
    [JsonIgnore] public override IReadOnlyList<string> AttributeNames => Changes.Select(c => c.Name).ToArray();
}
public sealed class ApprovalContext
{
    public required Guid RequestId { get; init; }
    public required Guid RequesterId { get; init; }
    public required Guid ApproverId { get; init; }
}
public sealed class PreviewAttributes
{
    public required string ExpectedVersion { get; init; }
    public required List<AttributeChange> Changes { get; init; }
}
public sealed record AttributePreview(UserDetail User, IReadOnlyList<AttributeChange> Changes,
    string BaselineHash, bool RequiresApproval);
public sealed class ResetPassword : Mutation
{
    public required string NewPassword { get; init; }
    [JsonIgnore] public override string Action => "password";
    [JsonIgnore] public override IReadOnlyList<string> AttributeNames => ["unicodePwd", "pwdLastSet"];
}
public sealed class ChangePassword : Mutation
{
    public required string SubjectSid { get; init; }
    public required string CurrentPassword { get; init; }
    public required string NewPassword { get; init; }
    [JsonIgnore] public override string Action => "password_change";
    [JsonIgnore] public override IReadOnlyList<string> AttributeNames => ["unicodePwd"];
}
public sealed class RenameUser : Mutation
{
    public string? NewName { get; init; }
    public string? NewParentDn { get; init; }
    [JsonIgnore] public override string Action => "rename";
    [JsonIgnore] public override IReadOnlyList<string> AttributeNames => NewName is null
        ? ["distinguishedName"] : NewParentDn is null ? ["name"] : ["name", "distinguishedName"];
}
public sealed record Operation(
    Guid OperationId, Guid UserId, Guid ActorId, string Action, string Status,
    IReadOnlyList<string> AttributeNames, string StartedAt, string? CompletedAt,
    string? Code, string Message, string? DomainController = null,
    Guid? ApprovalRequestId = null, Guid? RequesterId = null, Guid? ApproverId = null,
    Guid? SubmissionId = null);
public sealed record OperationPage(IReadOnlyList<Operation> Items, string? NextCursor = null);
public sealed record ApiError(string Code, string Message);
public sealed record ErrorEnvelope(ApiError Error);

public sealed class AgentException(int status, string code, string safeMessage) : Exception(safeMessage)
{
    public int Status { get; } = status;
    public string Code { get; } = code;
    public static AgentException Validation() => new(422, "invalid_request", "The request is not valid.");
    public static AgentException Forbidden(string code = "attribute_not_writable") =>
        new(403, code, "The requested operation is not permitted.");
    public static AgentException NotFound() => new(404, "not_found", "The requested resource was not found.");
    public static AgentException Conflict(string code = "version_conflict") =>
        new(409, code, "The request conflicts with the current state.");
    public static AgentException Unavailable(string code = "directory_unavailable") =>
        new(503, code, "The directory service is unavailable.");
}
