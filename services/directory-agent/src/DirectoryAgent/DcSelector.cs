using System.DirectoryServices.Protocols;
using Microsoft.Extensions.Logging.Abstractions;

namespace Mountain.DirectoryAgent;

public sealed class DcLease(ILdapSession session, DcSelection selection, ReadBudget budget) : IDisposable
{
    public ILdapSession Session { get; } = session;
    public DcSelection Selection { get; } = selection;
    public ReadBudget Budget { get; } = budget;
    public bool RetainAfterRead { get; set; }
    public void Dispose() => Session.Dispose();
}

public sealed class DcSelector : IDisposable
{
    private readonly AgentOptions options;
    private readonly ILdapSessionFactory factory;
    private readonly TimeProvider clock;
    private readonly ILogger<DcSelector> log;
    private readonly object stateGate = new();
    private readonly ReaderWriterLockSlim submissionGate = new();
    private readonly Dictionary<string, Candidate> candidates;
    private readonly Guid processEpoch = Guid.NewGuid();
    private DcSelection? active;
    public event Action<DcSelection?>? SelectionChanged;

    public DcSelector(AgentOptions options, ILdapSessionFactory factory, ILogger<DcSelector>? logger = null, TimeProvider? time = null)
    {
        options.ValidateDirectory();
        this.options = options;
        this.factory = factory;
        clock = time ?? TimeProvider.System;
        log = logger ?? NullLogger<DcSelector>.Instance;
        candidates = options.Controllers.ToDictionary(n => n, _ => new Candidate(), StringComparer.OrdinalIgnoreCase);
    }
    public ReadBudget NewBudget() => new(TimeSpan.FromSeconds(options.ReadBudgetSeconds), clock);
    public ReadBudget SubmissionBudget() => new(TimeSpan.FromSeconds(options.CandidateBudgetSeconds), clock);
    public DcSelection? Current => Volatile.Read(ref active);
    public bool IsCurrent(DcSelection selection)
    {
        lock (stateGate)
            return ReferenceEquals(active, selection) && candidates[selection.Identity.Fqdn].Failure is null;
    }
    public void AssertCurrent(DcSelection selection)
    {
        if (!IsCurrent(selection)) throw AgentException.Conflict("dc_changed");
    }
    public DcSelection RequireSnapshot(SnapshotProvenance snapshot)
    {
        var selected = Current;
        if (selected is not null && selected.Identity.Fqdn.Equals(snapshot.Fqdn, StringComparison.OrdinalIgnoreCase) &&
            (selected.Identity.DomainGuid != snapshot.DomainGuid || selected.Identity.InvocationId != snapshot.InvocationId))
            throw AgentException.Conflict("dc_identity_changed");
        if (selected is null || !IsCurrent(selected) || selected.ProcessEpoch != snapshot.ProcessEpoch ||
            selected.SelectionEpoch != snapshot.SelectionEpoch ||
            !selected.Identity.Fqdn.Equals(snapshot.Fqdn, StringComparison.OrdinalIgnoreCase))
            throw AgentException.Conflict("dc_changed");
        return selected;
    }
    public DirectoryStatus Status(DcSelection selected)
    {
        AssertCurrent(selected);
        lock (stateGate)
            return new(true, true, "The directory connector is available.", selected.Identity.Fqdn,
                options.Controllers.Count > 1,
                !selected.Identity.Fqdn.Equals(options.Controllers[0], StringComparison.OrdinalIgnoreCase) ||
                candidates.Values.Any(c => c.Failure is not null));
    }

    public T Read<T>(Func<DcLease, T> fetch, ReadBudget? existingBudget = null)
    {
        var budget = existingBudget ?? NewBudget();
        var attempted = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        for (var attempt = 0; attempt < options.Controllers.Count; attempt++)
        {
            budget.Check();
            var observed = Current;
            string? endpoint;
            lock (stateGate)
            {
                var order = observed is null ? options.Controllers : new[] { observed.Identity.Fqdn }
                    .Concat(options.Controllers.Where(n => !n.Equals(observed.Identity.Fqdn, StringComparison.OrdinalIgnoreCase))).ToArray();
                endpoint = order.FirstOrDefault(n => !attempted.Contains(n) && candidates[n].RetryAfter <= clock.GetUtcNow());
            }
            if (endpoint is null) throw AgentException.Unavailable("no_healthy_domain_controller");
            attempted.Add(endpoint);
            DcLease? lease = null;
            var success = false;
            try
            {
                var attemptBudget = budget.Slice(TimeSpan.FromSeconds(options.CandidateBudgetSeconds));
                var (session, identity) = OpenValidated(endpoint, attemptBudget);
                try { lease = new(session, Install(identity, observed, attemptBudget), attemptBudget); }
                catch { session.Dispose(); throw; }
                var result = fetch(lease);
                attemptBudget.Check();
                if (!IsCurrent(lease.Selection)) continue;
                budget.Check();
                success = true;
                return result;
            }
            catch (Exception error) when (LdapFailures.Retryable(error))
            {
                Fail(endpoint, lease?.Selection ?? observed, LdapFailures.Code(error), budget);
            }
            catch (AgentException error) when (error.Code == "failover_budget_exceeded")
            {
                Fail(endpoint, lease?.Selection ?? observed, "dc_candidate_budget_exceeded", budget);
                budget.Check();
            }
            catch (SelectionMovedException) { }
            catch (SelectionTransitionTimeoutException) { throw AgentException.Unavailable("failover_budget_exceeded"); }
            catch (AgentException error) when (error.Code == "dc_changed" && lease is not null && !IsCurrent(lease.Selection)) { }
            finally
            {
                if (!success || lease?.RetainAfterRead != true) lease?.Dispose();
            }
        }
        budget.Check();
        throw AgentException.Unavailable("no_healthy_domain_controller");
    }

    public DcLease OpenPinned(DcSelection selected, ReadBudget budget)
    {
        AssertCurrent(selected);
        try
        {
            var attemptBudget = budget.Slice(TimeSpan.FromSeconds(options.CandidateBudgetSeconds));
            var (session, identity) = OpenValidated(selected.Identity.Fqdn, attemptBudget);
            try
            {
                if (identity != selected.Identity)
                {
                    _ = Install(identity, selected, attemptBudget);
                    throw AgentException.Conflict("dc_identity_changed");
                }
                AssertCurrent(selected);
                return new(session, selected, attemptBudget);
            }
            catch { session.Dispose(); throw; }
        }
        catch (Exception error) when (LdapFailures.Retryable(error))
        {
            RecoverBeforeWrite(selected, error, budget);
            throw AgentException.Conflict("dc_changed");
        }
        catch (AgentException error) when (error.Code == "failover_budget_exceeded")
        {
            RecoverBeforeWrite(selected, new DcUnavailableException("dc_candidate_budget_exceeded"), budget);
            throw AgentException.Conflict("dc_changed");
        }
        catch (SelectionMovedException) { throw AgentException.Conflict("dc_changed"); }
        catch (SelectionTransitionTimeoutException) { throw AgentException.Unavailable("failover_budget_exceeded"); }
    }

    public void RecoverBeforeWrite(DcSelection selected, Exception error, ReadBudget budget)
    {
        Fail(selected.Identity.Fqdn, selected, LdapFailures.Code(error), budget);
        _ = Read(lease => lease.Selection, budget);
    }
    public void Revalidate(DcLease lease, ReadBudget budget)
    {
        AssertCurrent(lease.Selection);
        lease.Session.SetReadBudget(budget);
        var identity = ValidateIdentity(lease.Session, lease.Selection.Identity.Fqdn);
        if (identity != lease.Selection.Identity)
        {
            try { _ = Install(identity, lease.Selection, budget); }
            catch (SelectionMovedException) { throw AgentException.Conflict("dc_changed"); }
            catch (SelectionTransitionTimeoutException) { throw AgentException.Unavailable("failover_budget_exceeded"); }
            throw AgentException.Conflict("dc_identity_changed");
        }
        AssertCurrent(lease.Selection);
    }
    public WriteOutcome SubmitIfCurrent(DcSelection selected, ReadBudget budget, Func<WriteOutcome> submit)
    {
        // Only actual writes hold this shared gate. Ordinary directory reads never hold it.
        // A selection transition cannot interleave between admission and the one LDAP submission.
        if (!submissionGate.TryEnterReadLock(budget.Remaining)) return WriteOutcome.NotSubmitted;
        try { return IsCurrent(selected) ? submit() : WriteOutcome.NotSubmitted; }
        finally { submissionGate.ExitReadLock(); }
    }
    public void NoteNotSubmitted(string endpoint)
    {
        log.LogWarning("Directory write was not submitted. Endpoint {Endpoint}; code write_not_submitted.", endpoint);
    }
    public void InvalidateRead(DcSelection selected, Exception error, ReadBudget budget)
    {
        if (LdapFailures.Retryable(error))
            Fail(selected.Identity.Fqdn, selected, LdapFailures.Code(error), budget);
    }

    private (ILdapSession Session, DcIdentity Identity) OpenValidated(string endpoint, ReadBudget budget)
    {
        ILdapSession raw;
        try { raw = factory.Open(endpoint, budget); }
        catch (Exception error) when (!ReferenceEquals(error, LdapFailures.ReadFailure(error)))
        {
            throw LdapFailures.ReadFailure(error);
        }
        var session = new BudgetedLdapSession(raw, budget);
        try
        {
            var identity = ValidateIdentity(session, endpoint);
            budget.Check();
            return (session, identity);
        }
        catch { session.Dispose(); throw; }
    }
    private DcIdentity ValidateIdentity(ILdapSession session, string endpoint)
    {
        var roots = session.Search(new("", "(objectClass=*)", SearchScope.Base,
            ["schemaNamingContext", "dsServiceName", "isSynchronized", "dnsHostName", "defaultNamingContext"])).Rows;
        if (roots.Count != 1) throw new DcRejectedException("dc_metadata_invalid");
        var root = roots[0];
        if (!endpoint.Equals(root.Text("dnsHostName"), StringComparison.OrdinalIgnoreCase))
            throw new DcRejectedException("dc_hostname_mismatch");
        if (!string.Equals(root.Text("isSynchronized"), "TRUE", StringComparison.OrdinalIgnoreCase))
            throw new DcUnavailableException("dc_not_synchronized");
        var domainDn = root.Text("defaultNamingContext") ?? throw new DcRejectedException("dc_metadata_invalid");
        var ntdsDn = root.Text("dsServiceName") ?? throw new DcRejectedException("dc_metadata_invalid");
        var schemaDn = root.Text("schemaNamingContext") ?? throw new DcRejectedException("dc_metadata_invalid");
        try
        {
            var domainName = DistinguishedName.Parse(domainDn);
            if (options.ManagedUserBaseDns.Any(n => !DistinguishedName.Parse(n).IsWithin(domainName)))
                throw new DcRejectedException("dc_scope_domain_mismatch");
        }
        catch (AgentException) { throw new DcRejectedException("dc_metadata_invalid"); }
        var domain = session.Search(new(domainDn, "(objectClass=domainDNS)", SearchScope.Base, ["objectGUID"])).Rows;
        var ntds = session.Search(new(ntdsDn, "(objectClass=nTDSDSA)", SearchScope.Base, ["msDS-isRODC", "invocationId"])).Rows;
        if (domain.Count != 1 || ntds.Count != 1) throw new DcRejectedException("dc_metadata_invalid");
        if (!string.Equals(ntds[0].Text("msDS-isRODC"), "FALSE", StringComparison.OrdinalIgnoreCase))
            throw new DcRejectedException("writable_dc_required");
        var domainGuid = MetadataGuid(domain[0], "objectGUID");
        var invocation = MetadataGuid(ntds[0], "invocationId");
        if (options.ExpectedDomainGuid is { } expected && domainGuid != expected)
            throw new DcRejectedException("dc_domain_mismatch");
        foreach (var managed in options.ManagedUserBaseDns)
        {
            var containers = session.Search(new(managed,
                "(|(objectClass=organizationalUnit)(objectClass=container)(objectClass=domainDNS))",
                SearchScope.Base, ["distinguishedName"])).Rows;
            if (containers.Count != 1) throw new DcRejectedException("invalid_managed_base");
        }
        return new(endpoint.ToLowerInvariant(), domainGuid, invocation, domainDn, schemaDn);
    }
    private static Guid MetadataGuid(LdapRow row, string name)
    {
        var values = row.Bytes(name);
        if (values.Count != 1 || values[0].Length != 16 || new Guid(values[0]) == Guid.Empty)
            throw new DcRejectedException("dc_identity_invalid");
        return new(values[0]);
    }
    private DcSelection Install(DcIdentity identity, DcSelection? observed, ReadBudget budget)
    {
        lock (stateGate)
            if (active is not null && active.Identity == identity && candidates[identity.Fqdn].Failure is null)
                return active;
        if (!submissionGate.TryEnterWriteLock(budget.Remaining)) throw new SelectionTransitionTimeoutException();
        DcSelection? changed = null;
        try
        {
            lock (stateGate)
            {
                if (active is not null && active != observed && active.Identity != identity)
                    throw new SelectionMovedException();
                var candidate = candidates[identity.Fqdn];
                var unchanged = active is not null && active.Identity == identity && candidate.Failure is null;
                candidate.Failure = null;
                candidate.RetryAfter = DateTimeOffset.MinValue;
                if (unchanged) return active!;
                var selected = new DcSelection(identity, processEpoch, Guid.NewGuid());
                Volatile.Write(ref active, selected);
                changed = selected;
                log.LogWarning("Directory selection changed. Endpoint {Endpoint}; code dc_selected.", identity.Fqdn);
                return selected;
            }
        }
        finally
        {
            submissionGate.ExitWriteLock();
            if (changed is not null) SelectionChanged?.Invoke(changed);
        }
    }
    private void Fail(string endpoint, DcSelection? observed, string code, ReadBudget budget)
    {
        var invalidatedActive = false;
        // Invalidate proofs immediately, without waiting for an admitted write to finish.
        lock (stateGate)
        {
            if (active?.Identity.Fqdn.Equals(endpoint, StringComparison.OrdinalIgnoreCase) == true &&
                observed is not null && !ReferenceEquals(active, observed))
                return;
            candidates[endpoint].Failure = code;
            candidates[endpoint].RetryAfter = clock.GetUtcNow().AddSeconds(options.CandidateCooldownSeconds);
            invalidatedActive = active?.Identity.Fqdn.Equals(endpoint, StringComparison.OrdinalIgnoreCase) == true;
        }
        if (invalidatedActive) SelectionChanged?.Invoke(null);
        log.LogWarning("Directory candidate unavailable. Endpoint {Endpoint}; code {Code}.", endpoint, code);
        // The next validated selection receives a new epoch, including A -> unavailable -> A.
        budget.Check();
    }
    public void Dispose() => submissionGate.Dispose();
    private sealed class Candidate
    {
        public DateTimeOffset RetryAfter { get; set; }
        public string? Failure { get; set; }
    }
    private sealed class SelectionMovedException : Exception;
    private sealed class SelectionTransitionTimeoutException : Exception;
}
