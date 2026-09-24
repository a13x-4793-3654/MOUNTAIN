using System.DirectoryServices.Protocols;
using System.Globalization;
using System.Text;

namespace Mountain.DirectoryAgent;

public sealed partial class DirectoryGateway : IDirectoryGateway, IDisposable
{
    private readonly AgentOptions options;
    private readonly DcSelector selector;
    private readonly SnapshotProtector proofs;
    private readonly CursorProtector cursors;
    private readonly UserSearchStore searches;
    private readonly bool ownsSearches;
    public DirectoryGateway(AgentOptions options, DcSelector selector, SnapshotProtector proofs, CursorProtector cursors,
        UserSearchStore? retainedSearches = null)
    {
        this.options = options;
        this.selector = selector;
        this.proofs = proofs;
        this.cursors = cursors;
        searches = retainedSearches ?? new();
        ownsSearches = retainedSearches is null;
        selector.SelectionChanged += searches.InvalidateSelection;
    }
    private static readonly string[] CoreNames = ["objectGUID", "objectSid", "distinguishedName", "uSNChanged"];
    private static readonly string[] SummaryNames = ["sAMAccountName", "displayName", "userPrincipalName"];
    private static readonly string[] RightsNames = ["allowedAttributes", "allowedAttributesEffective", "objectClass", "sDRightsEffective"];

    public DirectoryStatus CheckAvailable() => selector.Read(lease => selector.Status(lease.Selection));
    public UserPage Search(string query, int limit, string? cursor)
    {
        Contract.ValidatePage(query, limit, cursor);
        var context = CursorProtector.Context(query, limit.ToString(CultureInfo.InvariantCulture), options.ScopeBinding);
        var position = cursor is null ? null : cursors.Unprotect(cursor, "users", context);
        if (position is not null && (position.SessionId is null || position.SessionId == Guid.Empty ||
            position.BaseIndex != 0 || position.Cookie is not null || position.After < 1))
            throw AgentException.Validation();
        var budget = selector.NewBudget();
        return searches.Execute(context, position?.Expires ?? cursors.Expiry, position?.SessionId,
            position?.After ?? 0, state =>
        {
            if (position is null)
                return selector.Read(lease =>
                {
                    state.Connection = lease.Session;
                    state.Selection = lease.Selection;
                    state.Invalidated = false;
                    state.BaseIndex = 0;
                    state.Cookie = [];
                    state.SummaryAttributes = null;
                    var first = ReadPage(state);
                    lease.RetainAfterRead = first.NextCursor is not null;
                    return first;
                }, budget);
            var selected = state.Selection ?? throw AgentException.Conflict("dc_changed");
            try
            {
                var session = state.Connection ?? throw AgentException.Unavailable("search_session_lost");
                selector.Revalidate(new(session, selected, budget), budget);
                var page = ReadPage(state);
                budget.Check();
                selector.AssertCurrent(selected);
                return page;
            }
            catch (Exception error) when (LdapFailures.Retryable(error))
            {
                selector.InvalidateRead(selected, error, budget);
                _ = selector.Read(lease => lease.Selection, budget);
                throw AgentException.Conflict("dc_changed");
            }
        }, state =>
        {
            if (state.Selection is not null) selector.AssertCurrent(state.Selection);
        });

        UserPage ReadPage(UserSearchStore.SearchState state)
        {
            var session = state.Connection ?? throw AgentException.Unavailable("search_session_lost");
            var selected = state.Selection ?? throw AgentException.Conflict("dc_changed");
            var schema = Discover(session, selected.Identity.SchemaDn);
            var safeNames = SummaryNames.Where(n => schema.Attributes.TryGetValue(n, out var attr) && !attr.Secret).ToArray();
            EnsureSafeCore(schema);
            if (state.SummaryAttributes is not null && !state.SummaryAttributes.SequenceEqual(safeNames))
                throw AgentException.Conflict("search_projection_changed");
            state.SummaryAttributes = safeNames;
            var searchPart = query.Length == 0 ? "" : "(|" +
                string.Concat(safeNames.Select(name => $"({name}=*{LdapNames.Filter(query)}*)")) + ")";
            if (query.Length != 0 && safeNames.Length == 0) throw AgentException.Unavailable("search_attributes_unavailable");
            var filter = "(&(objectCategory=person)(objectClass=user)" + searchPart + ")";
            var users = new List<UserSummary>();
            var index = state.BaseIndex;
            var cookie = state.Cookie;
            for (; index < options.ManagedUserBaseDns.Length; index++)
            {
                var page = session.Search(new(options.ManagedUserBaseDns[index], filter, SearchScope.Subtree,
                    [.. CoreNames, .. safeNames], limit - users.Count, cookie));
                if (page.Rows.Count > limit - users.Count || page.Cookie is null)
                    throw AgentException.Unavailable("invalid_paging_result");
                users.AddRange(page.Rows.Select(Summary));
                cookie = page.Cookie;
                if (cookie.Length != 0) break;
                if (users.Count == limit) { index++; break; }
            }
            state.BaseIndex = index;
            state.Cookie = cookie;
            var next = index < options.ManagedUserBaseDns.Length
                ? cursors.Protect(new("users", context, state.Expires, After: state.NextPage + 1, SessionId: state.Id))
                : null;
            return new(users, next);
        }
    }

    public void Dispose()
    {
        selector.SelectionChanged -= searches.InvalidateSelection;
        if (ownsSearches) searches.Dispose();
    }
    public UserDetail Get(Guid user) => selector.Read(lease => ReadUser(lease, user));
    private UserDetail ReadUser(DcLease lease, Guid user, SchemaCatalog? knownSchema = null, UserSnapshot? knownSnapshot = null)
    {
        var session = lease.Session;
        var schema = knownSchema ?? Discover(session, lease.Selection.Identity.SchemaDn);
        EnsureSafeCore(schema);
        var snapshot = knownSnapshot ?? Snapshot(session, schema, user);
        var rdn = DistinguishedName.Parse(snapshot.User.Dn).RdnAttribute;
        var names = snapshot.Allowed.Concat(CoreNames).Concat(SummaryNames).Distinct(StringComparer.OrdinalIgnoreCase).Order().ToArray();
        var safeNames = names.Where(n => schema.Attributes.TryGetValue(n, out var attr) &&
            !attr.Secret && !n.Equals("nTSecurityDescriptor", StringComparison.OrdinalIgnoreCase)).ToArray();
        var values = LdapRead.Complete(session, LdapNames.GuidBinding(user), safeNames, LdapNames.UserFilter(user));
        var sdWriteOnly = false;
        if (names.Contains("nTSecurityDescriptor", StringComparer.OrdinalIgnoreCase) &&
            schema.Attributes.TryGetValue("nTSecurityDescriptor", out var sdSchema) && !sdSchema.Secret)
        {
            try
            {
                var sdValues = LdapRead.Complete(session, LdapNames.GuidBinding(user), ["nTSecurityDescriptor"],
                    LdapNames.UserFilter(user), 7 | (SchemaPolicy.WritableSdFlags(snapshot.SdRights) & 8));
                values["nTSecurityDescriptor"] = sdValues["nTSecurityDescriptor"];
                sdWriteOnly = sdValues["nTSecurityDescriptor"].Count == 0;
            }
            catch (DirectoryOperationException error) when (error.Response?.ResultCode == ResultCode.InsufficientAccessRights)
            {
                sdWriteOnly = true;
            }
            catch (AgentException error) when (error.Code == "directory_access_denied")
            {
                sdWriteOnly = true;
            }
        }
        var attrs = new List<DirectoryAttribute>();
        foreach (var name in names)
        {
            if (!Contract.AttributeName().IsMatch(name))
                throw AgentException.Unavailable("invalid_schema_metadata");
            if (!schema.Attributes.TryGetValue(name, out var attr))
            {
                attrs.Add(new(name, "binary", false, false, false, null, null, [], "write_only",
                    ReadonlyReason: "unknown_schema_attribute_not_retrieved"));
                continue;
            }
            var reason = SchemaPolicy.ReadonlyReason(attr, snapshot.Effective, rdn, snapshot.SdRights);
            var hidden = attr.Secret || sdWriteOnly && name.Equals("nTSecurityDescriptor", StringComparison.OrdinalIgnoreCase);
            var encoded = hidden || !values.TryGetValue(name, out var raw) ? [] : raw.Select(v => ValueCodec.Decode(attr, v)).ToArray();
            attrs.Add(new(attr.Name, attr.Syntax, attr.SingleValued, reason is null,
                snapshot.Required.Contains(attr.Name), attr.RangeLower, attr.RangeUpper, encoded,
                hidden ? "write_only" : encoded.Length == 0 ? "absent" : "present",
                SchemaPolicy.SpecialAction(name, rdn), reason,
                attr.Syntax == "security_descriptor" ? name.Equals("nTSecurityDescriptor", StringComparison.OrdinalIgnoreCase)
                    ? SchemaPolicy.WritableSdFlags(snapshot.SdRights) : 15 : null));
        }
        VerifyUnchanged(session, user, snapshot.Version);
        selector.Revalidate(lease, lease.Budget);
        var version = proofs.Sign(user, lease.Selection, snapshot.Version);
        return new(snapshot.User.Id, snapshot.User.Dn, snapshot.User.AccountName, snapshot.User.DisplayName,
            snapshot.User.UserPrincipalName, version, attrs, lease.Selection.Identity.Fqdn);
    }
    public IPreparedWrite Prepare(Guid user, Mutation request)
    {
        Contract.Validate(request);
        var proof = proofs.Verify(request.ExpectedVersion, user);
        var selected = selector.RequireSnapshot(proof);
        var budget = selector.NewBudget();
        var lease = selector.OpenPinned(selected, budget);
        var session = lease.Session;
        DirectoryRequest? write = null;
        var transferred = false;
        try
        {
            var schema = Discover(session, selected.Identity.SchemaDn);
            EnsureSafeCore(schema);
            var snapshot = Snapshot(session, schema, user);
            if (!VersionEquals(snapshot.Version, proof.Usn)) throw AgentException.Conflict();
            var dn = DistinguishedName.Parse(snapshot.User.Dn);
            switch (request)
            {
                case UpdateAttributes update:
                    var modify = new ModifyRequest(LdapNames.GuidBinding(user));
                    write = modify;
                    var definitions = ValidateAttributes(schema, snapshot, update.Changes,
                        readableOnly: update.ApprovalContext is not null);
                    if (definitions.Any(a => a.Syntax == "security_descriptor") && update.ApprovalContext is null)
                        throw AgentException.Forbidden("approval_required");
                    foreach (var change in update.Changes)
                    {
                        var attribute = schema.Attributes[change.Name];
                        var encoded = EncodeChange(attribute, change, snapshot.Required.Contains(change.Name), snapshot.SdRights);
                        var modification = new DirectoryAttributeModification
                        {
                            Name = attribute.Name,
                            Operation = encoded.Length == 0 ? DirectoryAttributeOperation.Delete : DirectoryAttributeOperation.Replace
                        };
                        foreach (var value in encoded)
                        {
                            if (value is byte[] binary) modification.Add(binary);
                            else modification.Add((string)value);
                        }
                        modify.Modifications.Add(modification);
                        if (change.Name.Equals("nTSecurityDescriptor", StringComparison.OrdinalIgnoreCase))
                            modify.Controls.Add(new SecurityDescriptorFlagControl((SecurityMasks)change.SecurityDescriptorFlags!.Value)
                            { IsCritical = true });
                    }
                    break;
                case ResetPassword password:
                    RequirePasswordSchema(schema, snapshot);
                    RequireResetState(lease, schema, snapshot);
                    var reset = new ModifyRequest(LdapNames.GuidBinding(user));
                    write = reset;
                    var passwordChange = new DirectoryAttributeModification
                    {
                        Name = "unicodePwd", Operation = DirectoryAttributeOperation.Replace
                    };
                    reset.Modifications.Add(passwordChange);
                    passwordChange.Add(PasswordChangeRights.EncodeQuoted(password.NewPassword));
                    var forceChange = new DirectoryAttributeModification
                    {
                        Name = "pwdLastSet", Operation = DirectoryAttributeOperation.Replace
                    };
                    forceChange.Add("0");
                    reset.Modifications.Add(forceChange);
                    break;
                case ChangePassword password:
                    RequirePasswordSchema(schema, snapshot);
                    RequireOwnPasswordState(lease, schema, snapshot, password.SubjectSid);
                    var changeRequest = new ModifyRequest(LdapNames.GuidBinding(user));
                    write = changeRequest;
                    foreach (var (operation, value) in new[]
                    {
                        (DirectoryAttributeOperation.Delete, password.CurrentPassword),
                        (DirectoryAttributeOperation.Add, password.NewPassword)
                    })
                    {
                        var part = new DirectoryAttributeModification { Name = "unicodePwd", Operation = operation };
                        changeRequest.Modifications.Add(part);
                        part.Add(PasswordChangeRights.EncodeQuoted(value));
                    }
                    break;
                case RenameUser rename:
                    var parent = ResolveParent(session, rename.NewParentDn ?? dn.Parent);
                    if (rename.NewName is not null)
                    {
                        if (!schema.Attributes.TryGetValue(dn.RdnAttribute, out var rdnSchema))
                            throw AgentException.Forbidden("unknown_rdn_schema");
                        _ = ValueCodec.Encode(rdnSchema, rename.NewName);
                    }
                    var newRdn = rename.NewName is null ? dn.FirstRdn : dn.RdnAttribute + "=" + LdapNames.EscapeRdn(rename.NewName);
                    write = new ModifyDNRequest(LdapNames.GuidBinding(user), parent, newRdn) { DeleteOldRdn = true };
                    break;
                default:
                    throw AgentException.Validation();
            }
            VerifyUnchanged(session, user, proof.Usn);
            selector.Revalidate(lease, lease.Budget);
            var result = new PreparedLdapWrite(lease, write, selector, proofs, proof, () =>
            {
                VerifyUnchanged(session, user, proof.Usn);
                if (request is ChangePassword own) RequireOwnPasswordState(lease, schema, snapshot, own.SubjectSid);
                if (request is ResetPassword) RequireResetState(lease, schema, snapshot);
                VerifyUnchanged(session, user, proof.Usn);
            });
            transferred = true;
            return result;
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
        finally
        {
            if (!transferred)
            {
                PreparedLdapWrite.ClearValues(write);
                lease.Dispose();
            }
        }
    }
    private string ResolveParent(ILdapSession session, string requested)
    {
        DistinguishedName.Parse(requested);
        var filter = $"(&(|(objectClass=organizationalUnit)(objectClass=container)(objectClass=domainDNS))" +
            $"(distinguishedName={LdapNames.Filter(requested)}))";
        foreach (var root in options.ManagedUserBaseDns)
        {
            var rows = session.Search(new(root, filter, SearchScope.Subtree, ["distinguishedName"])).Rows;
            if (rows.Count > 1) throw AgentException.Unavailable("ambiguous_destination");
            if (rows.Count == 1)
            {
                if (!DistinguishedName.Parse(rows[0].Dn).IsWithin(DistinguishedName.Parse(root)))
                    throw AgentException.Forbidden("destination_out_of_scope");
                return rows[0].Dn;
            }
        }
        throw AgentException.Forbidden("destination_out_of_scope");
    }
    private LdapRow Find(ILdapSession session, Guid user, IReadOnlyList<string>? extra = null)
    {
        if (user == Guid.Empty) throw AgentException.Validation();
        foreach (var root in options.ManagedUserBaseDns)
        {
            var rows = session.Search(new(root, LdapNames.UserFilter(user), SearchScope.Subtree,
                [.. CoreNames, .. extra ?? []])).Rows;
            if (rows.Count > 1) throw AgentException.Unavailable("ambiguous_user");
            if (rows.Count == 1)
            {
                var guid = rows[0].Bytes("objectGUID").SingleOrDefault();
                if (guid is null || new Guid(guid) != user ||
                    !DistinguishedName.Parse(rows[0].Dn).IsWithin(DistinguishedName.Parse(root)))
                    throw AgentException.Forbidden("user_out_of_scope");
                return rows[0];
            }
        }
        throw AgentException.NotFound();
    }
    private void VerifyUnchanged(ILdapSession session, Guid user, string version)
    {
        if (!VersionEquals(Find(session, user).Text("uSNChanged"), version))
            throw AgentException.Conflict();
    }
    private static bool VersionEquals(string? actual, string expected) =>
        actual is not null && actual.All(char.IsAsciiDigit) &&
        actual.TrimStart('0').Equals(expected.TrimStart('0'), StringComparison.Ordinal);
    private UserSnapshot Snapshot(ILdapSession session, SchemaCatalog schema, Guid user)
    {
        var summaryAttrs = SummaryNames.Where(n => schema.Attributes.TryGetValue(n, out var attr) && !attr.Secret).ToArray();
        var row = Find(session, user, summaryAttrs);
        var rights = new LdapRow(row.Dn, LdapRead.Complete(session, LdapNames.GuidBinding(user), RightsNames, LdapNames.UserFilter(user)));
        var allowed = rights.Strings("allowedAttributes").ToHashSet(StringComparer.OrdinalIgnoreCase);
        var effective = rights.Strings("allowedAttributesEffective").ToHashSet(StringComparer.OrdinalIgnoreCase);
        if (allowed.Count == 0) throw AgentException.Unavailable("effective_metadata_unavailable");
        var required = schema.Required(rights.Strings("objectClass"));
        var version = row.Text("uSNChanged") ?? throw AgentException.Unavailable("version_unavailable");
        if (version.Length == 0 || !version.All(char.IsAsciiDigit)) throw AgentException.Unavailable("invalid_directory_version");
        var sdRightsText = rights.Text("sDRightsEffective");
        if (sdRightsText is null || !int.TryParse(sdRightsText, out var sdRights))
            throw AgentException.Unavailable("security_rights_unavailable");
        return new(Summary(row), version, allowed, effective, required, sdRights);
    }
    private static UserSummary Summary(LdapRow row)
    {
        var id = row.Bytes("objectGUID").SingleOrDefault() ?? throw AgentException.Unavailable("invalid_directory_id");
        return new(new Guid(id), row.Dn, row.Text("sAMAccountName") ?? "", row.Text("displayName") ?? "",
            row.Text("userPrincipalName"));
    }
    private static SchemaCatalog Discover(ILdapSession session, string schemaDn)
    {
        var attributes = new Dictionary<string, AttributeSchema>(StringComparer.OrdinalIgnoreCase);
        var classes = new Dictionary<string, SchemaClass>(StringComparer.OrdinalIgnoreCase);
        byte[] cookie = [];
        var pages = 0;
        do
        {
            if (++pages > 100) throw AgentException.Unavailable("schema_too_large");
            var page = session.Search(new(schemaDn, "(|(objectClass=attributeSchema)(objectClass=classSchema))", SearchScope.OneLevel,
                ["objectClass", "lDAPDisplayName", "attributeSyntax", "oMSyntax", "oMObjectClass",
                    "isSingleValued", "systemOnly", "systemFlags", "linkID", "searchFlags", "rangeLower", "rangeUpper",
                    "mustContain", "systemMustContain", "subClassOf", "auxiliaryClass", "systemAuxiliaryClass"], 500, cookie));
            foreach (var original in page.Rows)
            {
                var name = original.Text("lDAPDisplayName") ?? throw AgentException.Unavailable("invalid_schema_metadata");
                if (!Contract.AttributeName().IsMatch(name)) throw AgentException.Unavailable("invalid_schema_metadata");
                if (original.Strings("objectClass").Contains("attributeSchema", StringComparer.OrdinalIgnoreCase))
                {
                    if (original.Attributes.Keys.Any(k => k.Contains(";range=", StringComparison.OrdinalIgnoreCase)))
                        throw AgentException.Unavailable("invalid_schema_metadata");
                    attributes.Add(name, new(name,
                        original.Text("attributeSyntax") ?? throw AgentException.Unavailable("invalid_schema_metadata"),
                        Number(original, "oMSyntax"), Boolean(original, "isSingleValued"),
                        Boolean(original, "systemOnly"), Number(original, "systemFlags"), Number(original, "linkID"),
                        Number(original, "searchFlags"), OptionalNumber(original, "rangeLower"), OptionalNumber(original, "rangeUpper"),
                        original.Bytes("oMObjectClass").FirstOrDefault() is { } om ? Convert.ToHexString(om) : null));
                }
                else
                {
                    var row = original.Attributes.Keys.Any(k => k.Contains(";range=", StringComparison.OrdinalIgnoreCase))
                        ? new LdapRow(original.Dn, LdapRead.Complete(session, original.Dn,
                            ["mustContain", "systemMustContain", "subClassOf", "auxiliaryClass", "systemAuxiliaryClass"]))
                        : original;
                    classes.Add(name, new([.. row.Strings("mustContain"), .. row.Strings("systemMustContain")],
                        [.. row.Strings("subClassOf"), .. row.Strings("auxiliaryClass"), .. row.Strings("systemAuxiliaryClass")]));
                }
            }
            cookie = page.Cookie ?? throw AgentException.Unavailable("missing_paging_control");
        } while (cookie.Length != 0);
        if (attributes.Count == 0 || classes.Count == 0) throw AgentException.Unavailable("schema_unavailable");
        return new(attributes, classes);
    }
    private static void EnsureSafeCore(SchemaCatalog schema)
    {
        foreach (var name in CoreNames.Concat(RightsNames))
            if (!schema.Attributes.TryGetValue(name, out var attribute) || attribute.Secret)
                throw AgentException.Unavailable("required_metadata_unavailable");
    }
    private static int Number(LdapRow row, string name) => checked((int)(OptionalNumber(row, name) ?? 0));
    private static long? OptionalNumber(LdapRow row, string name) => row.Text(name) is { } value
        ? long.Parse(value, CultureInfo.InvariantCulture) : null;
    private static bool Boolean(LdapRow row, string name) => row.Text(name) is { } value && bool.Parse(value);
    private sealed record UserSnapshot(UserSummary User, string Version, ISet<string> Allowed,
        ISet<string> Effective, ISet<string> Required, int SdRights);
}

public sealed record SchemaClass(IReadOnlyList<string> RequiredAttributes, IReadOnlyList<string> Parents);
public sealed record SchemaCatalog(IReadOnlyDictionary<string, AttributeSchema> Attributes,
    IReadOnlyDictionary<string, SchemaClass> Classes)
{
    public ISet<string> Required(IEnumerable<string> classes)
    {
        var visited = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        var required = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        var pending = new Queue<string>(classes);
        while (pending.TryDequeue(out var name))
        {
            if (!visited.Add(name)) continue;
            if (!Classes.TryGetValue(name, out var item))
                throw AgentException.Unavailable("unknown_object_class");
            required.UnionWith(item.RequiredAttributes);
            foreach (var parent in item.Parents) pending.Enqueue(parent);
        }
        return required;
    }
}

public sealed class PreparedLdapWrite(DcLease lease, DirectoryRequest request, DcSelector selector,
    SnapshotProtector proofs, SnapshotProvenance proof, Action verifyVersion) : IPreparedWrite
{
    private bool submitted;
    public string DomainController => lease.Selection.Identity.Fqdn;
    public WriteOutcome Submit()
    {
        if (submitted) throw new InvalidOperationException("A prepared write cannot be submitted twice.");
        submitted = true;
        var submissionStarted = false;
        try
        {
            proofs.AssertFresh(proof);
            var budget = selector.SubmissionBudget();
            selector.Revalidate(lease, budget);
            verifyVersion();
            return selector.SubmitIfCurrent(lease.Selection, budget, () =>
            {
                proofs.AssertFresh(proof);
                submissionStarted = true;
                return lease.Session.Write(request);
            });
        }
        catch (Exception)
        {
            if (submissionStarted) return WriteOutcome.Unknown;
            selector.NoteNotSubmitted(DomainController);
            return WriteOutcome.NotSubmitted;
        }
    }
    public void Dispose()
    {
        ClearValues(request);
        lease.Dispose();
    }
    internal static void ClearValues(DirectoryRequest? request)
    {
        if (request is ModifyRequest modify)
        {
            foreach (DirectoryAttributeModification change in modify.Modifications)
            {
                foreach (var value in change)
                    if (value is byte[] bytes) System.Security.Cryptography.CryptographicOperations.ZeroMemory(bytes);
                change.Clear();
            }
        }
    }
}
