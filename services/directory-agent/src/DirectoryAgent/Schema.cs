using System.Globalization;
using System.Security.AccessControl;
using System.Security.Principal;
using System.Text;
using System.Text.RegularExpressions;

namespace Mountain.DirectoryAgent;

public sealed record AttributeSchema(
    string Name, string AttributeSyntax, int OmSyntax, bool SingleValued,
    bool SystemOnly, int SystemFlags, int LinkId, int SearchFlags,
    long? RangeLower = null, long? RangeUpper = null, string? OmObjectClass = null)
{
    public bool Constructed => (SystemFlags & 4) != 0;
    public bool Backlink => (LinkId & 1) != 0;
    public bool Secret => (SearchFlags & 128) != 0 || SensitiveAttributes.IsSensitive(Name);
    public string Syntax => AttributeSyntax switch
    {
        "2.5.5.1" => "dn",
        "2.5.5.2" => "oid",
        "2.5.5.3" or "2.5.5.4" or "2.5.5.5" or "2.5.5.6" or "2.5.5.12" => "text",
        "2.5.5.7" when OmObjectClass == "2A864886F7140101010B" => "dn_binary",
        "2.5.5.8" => "boolean",
        "2.5.5.9" => "integer",
        "2.5.5.11" => "time",
        "2.5.5.14" when OmObjectClass == "2A864886F7140101010C" => "dn_string",
        "2.5.5.15" => "security_descriptor",
        "2.5.5.16" => "large_integer",
        "2.5.5.17" => "sid",
        _ => "binary"
    };
}

public static partial class SensitiveAttributes
{
    [GeneratedRegex("password|passwd|credential|secret|pwd$|pwdhistory|peklist|trustauth|initialauth|currentvalue|priorvalue|privatekey|cleartext",
        RegexOptions.IgnoreCase | RegexOptions.CultureInvariant)]
    private static partial Regex SensitiveName();
    public static bool IsSensitive(string name) => SensitiveName().IsMatch(name);
}

public static class SchemaPolicy
{
    public static int WritableSdFlags(int effective) => (effective & 12) | ((effective & 1) != 0 ? 3 : 0);
    public static string? SpecialAction(string name, string rdnAttribute) =>
        name.Equals("unicodePwd", StringComparison.OrdinalIgnoreCase) ? "password" :
        name.Equals("distinguishedName", StringComparison.OrdinalIgnoreCase) ? "move" :
        name.Equals("name", StringComparison.OrdinalIgnoreCase) ||
        name.Equals(rdnAttribute, StringComparison.OrdinalIgnoreCase) ? "rename" : null;
    public static string? ReadonlyReason(AttributeSchema schema, ISet<string> effective, string rdnAttribute, int sdRights)
    {
        if (SpecialAction(schema.Name, rdnAttribute) is not null) return "dedicated_operation_required";
        if (schema.SystemOnly) return "schema_system_only";
        if (schema.Constructed) return "schema_constructed";
        if (schema.Backlink) return "schema_backlink";
        if (schema.Name.Equals("nTSecurityDescriptor", StringComparison.OrdinalIgnoreCase))
            return WritableSdFlags(sdRights) == 0 ? "no_effective_security_descriptor_rights" : null;
        return effective.Contains(schema.Name) ? null : "not_in_allowed_attributes_effective";
    }
}

public static partial class ValueCodec
{
    private static readonly UTF8Encoding StrictUtf8 = new(false, true);
    [GeneratedRegex(@"^-?(?:0|[1-9][0-9]*)$")]
    private static partial Regex Decimal();
    [GeneratedRegex(@"^[0-2](?:\.(?:0|[1-9][0-9]*))+$")]
    private static partial Regex Oid();
    [GeneratedRegex(@"^([0-9]{14})(?:\.([0-9]{1,7}))?(Z|[+-][0-9]{4})$")]
    private static partial Regex GeneralizedTime();
    [GeneratedRegex(@"^[0-9]{12}(?:Z|[+-][0-9]{4})$")]
    private static partial Regex UtcTime();

    public static bool IsValidUnicode(string value)
    {
        try { StrictUtf8.GetByteCount(value); return true; }
        catch (EncoderFallbackException) { return false; }
    }
    public static object[] ValidateAndEncode(AttributeSchema schema, AttributeChange change, bool required, int sdRights)
    {
        if (schema.SingleValued && change.Values.Count > 1 || required && change.Values.Count == 0 ||
            change.Values.Distinct(StringComparer.Ordinal).Count() != change.Values.Count)
            throw AgentException.Validation();
        if (schema.Syntax == "security_descriptor")
        {
            if (change.SecurityDescriptorFlags is null || change.Values.Count != 1)
                throw AgentException.Validation();
            if (schema.Name.Equals("nTSecurityDescriptor", StringComparison.OrdinalIgnoreCase) &&
                (change.SecurityDescriptorFlags.Value & ~SchemaPolicy.WritableSdFlags(sdRights)) != 0)
                throw AgentException.Forbidden("security_descriptor_rights");
            // LDAP_SERVER_SD_FLAGS_OID only applies to nTSecurityDescriptor.
            if (!schema.Name.Equals("nTSecurityDescriptor", StringComparison.OrdinalIgnoreCase) &&
                change.SecurityDescriptorFlags != 15)
                throw new AgentException(422, "unsupported_partial_sd_attribute", "Partial edits require the object security descriptor.");
        }
        else if (change.SecurityDescriptorFlags is not null) throw AgentException.Validation();
        return change.Values.Select(value => Encode(schema, value, change.SecurityDescriptorFlags)).ToArray();
    }
    public static object Encode(AttributeSchema schema, string value, int? sdFlags = null)
    {
        if (!IsValidUnicode(value)) throw AgentException.Validation();
        object encoded;
        long length;
        try
        {
            switch (schema.Syntax)
            {
                case "integer":
                    if (!Decimal().IsMatch(value) || !int.TryParse(value, CultureInfo.InvariantCulture, out var number))
                        throw AgentException.Validation();
                    encoded = number.ToString(CultureInfo.InvariantCulture); length = number; break;
                case "large_integer":
                    if (!Decimal().IsMatch(value) || !long.TryParse(value, CultureInfo.InvariantCulture, out var large))
                        throw AgentException.Validation();
                    encoded = large.ToString(CultureInfo.InvariantCulture); length = large; break;
                case "boolean":
                    if (!bool.TryParse(value, out var boolean)) throw AgentException.Validation();
                    encoded = boolean ? "TRUE" : "FALSE"; length = 0; break;
                case "binary":
                    encoded = DecodeBase64(value); length = ((byte[])encoded).Length; break;
                case "security_descriptor":
                    var bytes = DecodeBase64(value);
                    ValidateSecurityDescriptor(bytes, sdFlags,
                        schema.Name.Equals("nTSecurityDescriptor", StringComparison.OrdinalIgnoreCase));
                    encoded = bytes; length = bytes.Length; break;
                case "sid":
                    var sid = new SecurityIdentifier(value);
                    var sidBytes = new byte[sid.BinaryLength];
                    sid.GetBinaryForm(sidBytes, 0);
                    encoded = sidBytes; length = sidBytes.Length; break;
                case "dn":
                    DistinguishedName.Parse(value);
                    encoded = value; length = value.Length; break;
                case "dn_binary":
                    ValidateDnComposite(value, true);
                    encoded = value; length = value.Length; break;
                case "dn_string":
                    ValidateDnComposite(value, false);
                    encoded = value; length = value.Length; break;
                case "oid":
                    if (!Oid().IsMatch(value) && !Contract.AttributeName().IsMatch(value))
                        throw AgentException.Validation();
                    var arcs = value.Split('.');
                    if (arcs.Length > 1 && arcs[0] != "2" && (!int.TryParse(arcs[1], out var second) || second > 39))
                        throw AgentException.Validation();
                    encoded = value; length = value.Length; break;
                case "time":
                    ValidateTime(value, schema.OmSyntax);
                    encoded = value; length = value.Length; break;
                default:
                    if (value.Contains('\0')) throw AgentException.Validation();
                    if (schema.OmSyntax == 22 && value.Any(c => c > 127) ||
                        schema.OmSyntax == 18 && value.Any(c => c is not (>= '0' and <= '9') and not ' ') ||
                        schema.OmSyntax == 19 && value.Any(c => !(char.IsAsciiLetterOrDigit(c) || " '()+,-./:=?".Contains(c))))
                        throw AgentException.Validation();
                    encoded = value; length = value.Length; break;
            }
            if (schema.Syntax != "boolean" &&
                (schema.RangeLower is not null && length < schema.RangeLower ||
                 schema.RangeUpper is not null && length > schema.RangeUpper))
                throw AgentException.Validation();
            return encoded;
        }
        catch (Exception e) when (e is FormatException or ArgumentException or OverflowException)
        {
            throw AgentException.Validation();
        }
    }
    public static string Decode(AttributeSchema schema, byte[] value) => schema.Syntax switch
    {
        "binary" or "security_descriptor" => Convert.ToBase64String(value),
        "sid" => new SecurityIdentifier(value, 0).Value,
        "boolean" => StrictUtf8.GetString(value).Equals("TRUE", StringComparison.OrdinalIgnoreCase) ? "true" :
            StrictUtf8.GetString(value).Equals("FALSE", StringComparison.OrdinalIgnoreCase) ? "false" :
            throw AgentException.Unavailable("invalid_directory_value"),
        _ => StrictUtf8.GetString(value)
    };
    private static byte[] DecodeBase64(string value)
    {
        var bytes = Convert.FromBase64String(value);
        if (Convert.ToBase64String(bytes) != value) throw AgentException.Validation();
        return bytes;
    }
    private static void ValidateSecurityDescriptor(byte[] bytes, int? flags, bool requireSelectedComponents)
    {
        var sd = new RawSecurityDescriptor(bytes, 0);
        if (sd.BinaryLength != bytes.Length || (sd.ControlFlags & ControlFlags.SelfRelative) == 0 ||
            flags is null or < 1 or > 15 || requireSelectedComponents && (
            (flags & 1) != 0 && sd.Owner is null || (flags & 2) != 0 && sd.Group is null ||
            (flags & 4) != 0 && (sd.ControlFlags & ControlFlags.DiscretionaryAclPresent) == 0 ||
            (flags & 8) != 0 && (sd.ControlFlags & ControlFlags.SystemAclPresent) == 0))
            throw AgentException.Validation();
    }
    private static void ValidateDnComposite(string value, bool binary)
    {
        var separator = value.IndexOf(':', 2);
        if (!value.StartsWith(binary ? "B:" : "S:", StringComparison.Ordinal) || separator < 3 ||
            !int.TryParse(value.AsSpan(2, separator - 2), NumberStyles.None, CultureInfo.InvariantCulture, out var length) ||
            length < 0 || length > value.Length - separator - 2)
            throw AgentException.Validation();
        var start = separator + 1;
        if (value[start + length] != ':' || binary &&
            (length % 2 != 0 || value.Substring(start, length).Any(c => !Uri.IsHexDigit(c))))
            throw AgentException.Validation();
        DistinguishedName.Parse(value[(start + length + 1)..]);
    }
    private static void ValidateTime(string value, int omSyntax)
    {
        if (omSyntax == 23)
        {
            if (!UtcTime().IsMatch(value)) throw AgentException.Validation();
            var expanded = (int.Parse(value[..2], CultureInfo.InvariantCulture) >= 50 ? "19" : "20") + value;
            ValidateTime(expanded, 24);
            return;
        }
        var match = GeneralizedTime().Match(value);
        if (!match.Success || !DateTime.TryParseExact(match.Groups[1].Value, "yyyyMMddHHmmss",
                CultureInfo.InvariantCulture, DateTimeStyles.None, out _))
            throw AgentException.Validation();
        var offset = match.Groups[3].Value;
        if (offset != "Z" && (int.Parse(offset.Substring(1, 2), CultureInfo.InvariantCulture) > 23 ||
            int.Parse(offset.Substring(3, 2), CultureInfo.InvariantCulture) > 59))
            throw AgentException.Validation();
    }
}
