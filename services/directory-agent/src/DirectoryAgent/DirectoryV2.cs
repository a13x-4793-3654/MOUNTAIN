using System.Globalization;
using System.Security.AccessControl;
using System.Security.Cryptography;
using System.Security.Principal;
using System.Text;
using System.Text.Json;

namespace Mountain.DirectoryAgent;

public static class DirectorySid
{
    public static SecurityIdentifier Parse(string value)
    {
        try
        {
            if (value is null || value.Length is < 1 or > 184) throw AgentException.Validation();
            var sid = new SecurityIdentifier(value);
            if (sid.Value != value || value.Split('-').Length != 8 || sid.AccountDomainSid is null || sid.Value == sid.AccountDomainSid.Value ||
                !sid.Value.StartsWith("S-1-5-21-", StringComparison.Ordinal))
                throw AgentException.Validation();
            return sid;
        }
        catch (ArgumentException) { throw AgentException.Validation(); }
    }
    public static SecurityIdentifier Decode(byte[] bytes)
    {
        try
        {
            var sid = new SecurityIdentifier(bytes, 0);
            if (sid.BinaryLength != bytes.Length) throw AgentException.Unavailable("invalid_directory_sid");
            return sid;
        }
        catch (ArgumentException) { throw AgentException.Unavailable("invalid_directory_sid"); }
    }
    public static byte[] Bytes(SecurityIdentifier sid)
    {
        var bytes = new byte[sid.BinaryLength];
        sid.GetBinaryForm(bytes, 0);
        return bytes;
    }
    public static string Filter(SecurityIdentifier sid) =>
        string.Concat(Bytes(sid).Select(value => "\\" + value.ToString("x2", CultureInfo.InvariantCulture)));
}

public static class DescriptorProjection
{
    public static byte[] Project(byte[] bytes, int flags)
    {
        try
        {
            var source = new RawSecurityDescriptor(bytes, 0);
            if (source.BinaryLength != bytes.Length || (source.ControlFlags & ControlFlags.SelfRelative) == 0)
                throw AgentException.Unavailable("invalid_directory_value");
            var mask = ControlFlags.SelfRelative;
            if ((flags & 1) != 0) mask |= ControlFlags.OwnerDefaulted;
            if ((flags & 2) != 0) mask |= ControlFlags.GroupDefaulted;
            if ((flags & 4) != 0) mask |= ControlFlags.DiscretionaryAclPresent | ControlFlags.DiscretionaryAclDefaulted |
                ControlFlags.DiscretionaryAclAutoInheritRequired | ControlFlags.DiscretionaryAclAutoInherited |
                ControlFlags.DiscretionaryAclProtected | ControlFlags.DiscretionaryAclUntrusted | ControlFlags.ServerSecurity;
            if ((flags & 8) != 0) mask |= ControlFlags.SystemAclPresent | ControlFlags.SystemAclDefaulted |
                ControlFlags.SystemAclAutoInheritRequired | ControlFlags.SystemAclAutoInherited |
                ControlFlags.SystemAclProtected | ControlFlags.RMControlValid;
            var projected = new RawSecurityDescriptor(source.ControlFlags & mask,
                (flags & 1) != 0 ? source.Owner : null, (flags & 2) != 0 ? source.Group : null,
                (flags & 8) != 0 ? source.SystemAcl : null, (flags & 4) != 0 ? source.DiscretionaryAcl : null);
            if ((flags & 8) != 0) projected.ResourceManagerControl = source.ResourceManagerControl;
            var result = new byte[projected.BinaryLength];
            projected.GetBinaryForm(result, 0);
            return result;
        }
        catch (ArgumentException) { throw AgentException.Unavailable("invalid_directory_value"); }
    }
}

internal sealed record AttributeBaseline(AttributeSchema Schema, bool Required, int? SecurityDescriptorFlags,
    IReadOnlyList<string> CurrentValues);

internal static class PreviewBaseline
{
    public static string Hash(Guid domain, string domainSid, UserDetail user, string userSid,
        IReadOnlyList<AttributeBaseline> attributes)
    {
        var bytes = JsonSerializer.SerializeToUtf8Bytes(new
        {
            Purpose = "mountain-directory-approval-baseline-v2",
            DomainGuid = domain, DomainSid = domainSid, UserId = user.Id, UserSid = userSid, user.Dn,
            Attributes = attributes.OrderBy(a => a.Schema.Name, StringComparer.OrdinalIgnoreCase)
                .Select(a => a with { Schema = a.Schema with { Name = a.Schema.Name.ToLowerInvariant() } })
        }, Contract.Json);
        try { return Convert.ToHexStringLower(SHA256.HashData(bytes)); }
        finally { CryptographicOperations.ZeroMemory(bytes); }
    }
}

public static class PasswordChangeRights
{
    public static readonly Guid ChangePasswordRight = new("ab721a53-1e2f-11d0-9819-00aa0040529b");
    public static void Require(byte[] descriptor, SecurityIdentifier subject, IEnumerable<SecurityIdentifier> memberships)
    {
        RawSecurityDescriptor sd;
        try { sd = new(descriptor, 0); }
        catch (ArgumentException) { throw AgentException.Forbidden("password_change_rights_unavailable"); }
        if (sd.BinaryLength != descriptor.Length || (sd.ControlFlags & ControlFlags.DiscretionaryAclPresent) == 0)
            throw AgentException.Forbidden("password_change_rights_unavailable");
        if (sd.DiscretionaryAcl is null) return;
        var sids = memberships.Select(s => s.Value).ToHashSet(StringComparer.Ordinal);
        sids.UnionWith([subject.Value, "S-1-1-0", "S-1-5-10", "S-1-5-11", "S-1-5-15"]);
        var applicable = new List<QualifiedAce>();
        foreach (GenericAce ace in sd.DiscretionaryAcl)
        {
            if ((ace.AceFlags & AceFlags.InheritOnly) != 0) continue;
            if (ace is not KnownAce known) throw AgentException.Forbidden("password_change_rights_unavailable");
            if ((known.AccessMask & (0x100 | 0x10000000)) == 0) continue;
            if (ace is ObjectAce objectAce && (objectAce.ObjectAceFlags & ObjectAceFlags.ObjectAceTypePresent) != 0 &&
                objectAce.ObjectAceType != Guid.Empty && objectAce.ObjectAceType != ChangePasswordRight) continue;
            // Conditional claims and OWNER RIGHTS cannot be reconstructed from tokenGroups/DACL-only reads.
            if (ace is not QualifiedAce qualified || qualified.IsCallback || known.SecurityIdentifier.Value == "S-1-3-4" ||
                qualified.AceQualifier is not (AceQualifier.AccessAllowed or AceQualifier.AccessDenied))
                throw AgentException.Forbidden("password_change_rights_unavailable");
            if (sids.Contains(known.SecurityIdentifier.Value)) applicable.Add(qualified);
        }
        foreach (var ace in applicable)
        {
            if (ace.AceQualifier == AceQualifier.AccessDenied) throw AgentException.Forbidden("password_change_not_permitted");
            if (ace.AceQualifier == AceQualifier.AccessAllowed) return;
        }
        throw AgentException.Forbidden("password_change_not_permitted");
    }
    public static byte[] EncodeQuoted(string password)
    {
        var result = new byte[checked((password.Length + 2) * 2)];
        result[0] = result[^2] = (byte)'"';
        Encoding.Unicode.GetBytes(password.AsSpan(), result.AsSpan(2, result.Length - 4));
        return result;
    }
}
