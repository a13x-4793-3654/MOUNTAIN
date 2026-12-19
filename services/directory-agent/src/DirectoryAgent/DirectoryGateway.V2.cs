using System.DirectoryServices.Protocols;
using System.Globalization;
using System.Security.Principal;
using System.Text;

namespace Mountain.DirectoryAgent;

public sealed partial class DirectoryGateway
{
    public UserDetail GetBySid(string subjectSid)
    {
        var sid = DirectorySid.Parse(subjectSid);
        return selector.Read(lease =>
        {
            var schema = Discover(lease.Session, lease.Selection.Identity.SchemaDn);
            EnsureSafeCore(schema);
            RequireDomainSid(lease, sid);
            Guid? found = null;
            foreach (var root in options.ManagedUserBaseDns)
            {
                var rows = lease.Session.Search(new(root,
                    $"(&(objectCategory=person)(objectClass=user)(objectSid={DirectorySid.Filter(sid)}))",
                    SearchScope.Subtree, CoreNames)).Rows;
                foreach (var row in rows)
                {
                    if (found is not null) throw AgentException.Conflict("ambiguous_subject");
                    if (!DistinguishedName.Parse(row.Dn).IsWithin(DistinguishedName.Parse(root)) ||
                        ReadSid(row).Value != subjectSid) throw AgentException.Forbidden("subject_mismatch");
                    var ids = row.Bytes("objectGUID");
                    if (ids.Count != 1 || ids[0].Length != 16 || new Guid(ids[0]) == Guid.Empty)
                        throw AgentException.Unavailable("invalid_directory_id");
                    found = new Guid(ids[0]);
                }
            }
            var detail = ReadUser(lease, found ?? throw AgentException.NotFound(), schema);
            var current = detail.Attributes.SingleOrDefault(a => a.Name.Equals("objectSid", StringComparison.OrdinalIgnoreCase));
            if (current?.Values.Count != 1 || current.Values[0] != subjectSid)
                throw AgentException.Forbidden("subject_mismatch");
            return detail;
        });
    }

    public AttributePreview Preview(Guid user, PreviewAttributes request)
    {
        Contract.Validate(request);
        var proof = proofs.Verify(request.ExpectedVersion, user);
        var selected = selector.RequireSnapshot(proof);
        var budget = selector.NewBudget();
        using var lease = selector.OpenPinned(selected, budget);
        try
        {
            var schema = Discover(lease.Session, selected.Identity.SchemaDn);
            EnsureSafeCore(schema);
            var snapshot = Snapshot(lease.Session, schema, user);
            if (!VersionEquals(snapshot.Version, proof.Usn)) throw AgentException.Conflict();
            var definitions = ValidateAttributes(schema, snapshot, request.Changes, readableOnly: true);
            var canonical = new List<AttributeChange>();
            foreach (var change in request.Changes.OrderBy(c => c.Name, StringComparer.OrdinalIgnoreCase))
            {
                var attribute = schema.Attributes[change.Name];
                var encoded = EncodeChange(attribute, change, snapshot.Required.Contains(attribute.Name), snapshot.SdRights);
                canonical.Add(new()
                {
                    Name = attribute.Name,
                    Values = encoded.Select(v => ValueCodec.Decode(attribute, v is byte[] bytes ? bytes : Encoding.UTF8.GetBytes((string)v)))
                        .Order(StringComparer.Ordinal).ToList(),
                    SecurityDescriptorFlags = change.SecurityDescriptorFlags
                });
            }
            var detail = ReadUser(lease, user, schema, snapshot);
            var baselines = new List<AttributeBaseline>();
            foreach (var change in canonical)
            {
                var attribute = schema.Attributes[change.Name];
                var current = detail.Attributes.Single(a => a.Name.Equals(change.Name, StringComparison.OrdinalIgnoreCase));
                if (current.ValueState == "write_only") throw AgentException.Forbidden("preview_unreadable_attribute");
                var values = current.Values.Select(v => attribute.Syntax == "security_descriptor"
                    ? Convert.ToBase64String(DescriptorProjection.Project(Convert.FromBase64String(v), change.SecurityDescriptorFlags!.Value))
                    : v).Order(StringComparer.Ordinal).ToArray();
                baselines.Add(new(attribute, snapshot.Required.Contains(attribute.Name), change.SecurityDescriptorFlags, values));
            }
            var subject = ReadSid(Find(lease.Session, user));
            var domainSid = RequireDomainSid(lease, subject);
            VerifyUnchanged(lease.Session, user, proof.Usn);
            selector.Revalidate(lease, lease.Budget);
            proofs.AssertFresh(proof);
            return new(detail, canonical, PreviewBaseline.Hash(selected.Identity.DomainGuid, domainSid, detail, subject.Value, baselines),
                definitions.Any(a => a.Syntax == "security_descriptor"));
        }
        catch (Exception error) when (LdapFailures.Retryable(error))
        {
            selector.RecoverBeforeWrite(selected, error, budget);
            throw AgentException.Conflict("dc_changed");
        }
        catch (AgentException error) when (error.Code == "failover_budget_exceeded")
        {
            selector.RecoverBeforeWrite(selected, new DcUnavailableException("dc_candidate_budget_exceeded"), budget);
            throw AgentException.Conflict("dc_changed");
        }
    }

    private static AttributeSchema[] ValidateAttributes(SchemaCatalog schema, UserSnapshot snapshot,
        IReadOnlyList<AttributeChange> changes, bool readableOnly)
    {
        var rdn = DistinguishedName.Parse(snapshot.User.Dn).RdnAttribute;
        return changes.Select(change =>
        {
            if (!schema.Attributes.TryGetValue(change.Name, out var attribute) || !snapshot.Allowed.Contains(change.Name))
                throw AgentException.Forbidden("unknown_or_inapplicable_attribute");
            if (SchemaPolicy.ReadonlyReason(attribute, snapshot.Effective, rdn, snapshot.SdRights) is not null)
                throw AgentException.Forbidden();
            if (readableOnly && attribute.Secret) throw AgentException.Forbidden("preview_unreadable_attribute");
            return attribute;
        }).ToArray();
    }

    private static object[] EncodeChange(AttributeSchema schema, AttributeChange change, bool required, int sdRights)
    {
        var encoded = ValueCodec.ValidateAndEncode(schema, change, required, sdRights);
        if (schema.Syntax == "security_descriptor")
            encoded = encoded.Select(v => (object)DescriptorProjection.Project((byte[])v, change.SecurityDescriptorFlags!.Value)).ToArray();
        var canonical = encoded.Select(v => ValueCodec.Decode(schema, v is byte[] b ? b : Encoding.UTF8.GetBytes((string)v))).ToArray();
        if (canonical.Distinct(StringComparer.Ordinal).Count() != canonical.Length) throw AgentException.Validation();
        return encoded;
    }

    private static SecurityIdentifier ReadSid(LdapRow row, string attribute = "objectSid")
    {
        var values = row.Bytes(attribute);
        if (values.Count != 1) throw AgentException.Unavailable("invalid_directory_sid");
        return DirectorySid.Decode(values[0]);
    }
    private static void RequireSafe(SchemaCatalog schema, params string[] names)
    {
        if (names.Any(n => !schema.Attributes.TryGetValue(n, out var attr) || attr.Secret))
            throw AgentException.Unavailable("required_metadata_unavailable");
    }
    private static string RequireDomainSid(DcLease lease, SecurityIdentifier subject)
    {
        var rows = lease.Session.Search(new(lease.Selection.Identity.DomainDn, "(objectClass=domainDNS)", SearchScope.Base,
            ["objectGUID", "objectSid"])).Rows;
        if (rows.Count != 1 || rows[0].Bytes("objectGUID").Count != 1 ||
            rows[0].Bytes("objectGUID")[0].Length != 16 ||
            new Guid(rows[0].Bytes("objectGUID")[0]) != lease.Selection.Identity.DomainGuid)
            throw AgentException.Conflict("dc_identity_changed");
        var domain = ReadSid(rows[0]);
        if (subject.AccountDomainSid is null || subject.AccountDomainSid.Value != domain.Value || subject.Value == domain.Value)
            throw AgentException.Forbidden("subject_mismatch");
        return domain.Value;
    }
    private static void RequirePasswordSchema(SchemaCatalog schema, UserSnapshot snapshot)
    {
        if (!schema.Attributes.TryGetValue("unicodePwd", out var attribute) || !snapshot.Allowed.Contains("unicodePwd") ||
            attribute.SystemOnly || attribute.Constructed || attribute.Backlink)
            throw AgentException.Forbidden();
    }
    private static long NumberRequired(LdapRow row, string name)
    {
        if (!long.TryParse(row.Text(name), NumberStyles.None, CultureInfo.InvariantCulture, out var value))
            throw AgentException.Unavailable("required_metadata_unavailable");
        return value;
    }
    private static void RequireResetState(DcLease lease, SchemaCatalog schema, UserSnapshot snapshot)
    {
        RequireSafe(schema, "userAccountControl", "pwdLastSet");
        if (!snapshot.Allowed.Contains("pwdLastSet") ||
            SchemaPolicy.ReadonlyReason(schema.Attributes["pwdLastSet"], snapshot.Effective,
                DistinguishedName.Parse(snapshot.User.Dn).RdnAttribute, snapshot.SdRights) is not null)
            throw AgentException.Forbidden("password_reset_not_permitted");
        var row = new LdapRow(snapshot.User.Dn, LdapRead.Complete(lease.Session, LdapNames.GuidBinding(snapshot.User.Id),
            ["userAccountControl"], LdapNames.UserFilter(snapshot.User.Id)));
        var control = NumberRequired(row, "userAccountControl");
        if ((control & 0x200) == 0 || (control & 0x10000) != 0)
            throw AgentException.Forbidden("password_reset_not_permitted");
    }
    private static void RequireOwnPasswordState(DcLease lease, SchemaCatalog schema, UserSnapshot snapshot, string subjectSid)
    {
        string[] names = ["objectSid", "userAccountControl", "msDS-User-Account-Control-Computed", "accountExpires",
            "tokenGroups", "sIDHistory"];
        RequireSafe(schema, [.. names, "nTSecurityDescriptor"]);
        var row = new LdapRow(snapshot.User.Dn, LdapRead.Complete(lease.Session, LdapNames.GuidBinding(snapshot.User.Id),
            names, LdapNames.UserFilter(snapshot.User.Id)));
        var subject = DirectorySid.Parse(subjectSid);
        if (ReadSid(row).Value != subject.Value) throw AgentException.Forbidden("subject_mismatch");
        RequireDomainSid(lease, subject);
        var control = NumberRequired(row, "userAccountControl");
        var computed = NumberRequired(row, "msDS-User-Account-Control-Computed");
        var expires = NumberRequired(row, "accountExpires");
        if ((control & 0x200) == 0 || (control & (2 | 0x40)) != 0 || (computed & 0x10) != 0 ||
            expires is not (0 or long.MaxValue) && expires <= DateTime.UtcNow.ToFileTimeUtc())
            throw AgentException.Forbidden("password_change_not_permitted");
        var groups = row.Bytes("tokenGroups");
        if (groups.Count == 0) throw AgentException.Forbidden("password_change_rights_unavailable");
        var descriptors = LdapRead.Complete(lease.Session, LdapNames.GuidBinding(snapshot.User.Id),
            ["nTSecurityDescriptor"], LdapNames.UserFilter(snapshot.User.Id), 4)["nTSecurityDescriptor"];
        if (descriptors.Count != 1) throw AgentException.Forbidden("password_change_rights_unavailable");
        PasswordChangeRights.Require(descriptors[0], subject, groups.Concat(row.Bytes("sIDHistory")).Select(DirectorySid.Decode));
    }
}
