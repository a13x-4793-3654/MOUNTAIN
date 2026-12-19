using System.DirectoryServices.Protocols;
using System.Globalization;
using System.Security.Authentication;
using System.Security.Cryptography;
using System.Text;
using Microsoft.Data.Sqlite;
using Microsoft.Extensions.Logging;
using Mountain.DirectoryAgent;
using Xunit;

namespace DirectoryAgent.Tests;

public sealed class FailoverTests
{
    [Fact]
    public void OfflinePrimarySelectsValidatedSecondaryAndRemainsSticky()
    {
        using var world = new DcWorld();
        world.Primary.Offline = true;
        var detail = world.Gateway.Get(world.User);
        Assert.Equal(DcWorld.SecondaryName, detail.DomainController);
        Assert.Equal("secondary-value", Assert.Single(detail.Attributes, a => a.Name == "customAttribute").Values[0]);
        var proof = world.Proofs.Verify(detail.Version, world.User);
        Assert.Equal(world.Secondary.Data.InvocationId, proof.InvocationId);
        Assert.Equal(DcWorld.DomainId, proof.DomainGuid);
        Assert.Equal("123", proof.Usn);
        world.Primary.Offline = false;
        world.Clock.Now = world.Clock.Now.AddMinutes(2);
        var status = world.Gateway.CheckAvailable();
        Assert.Equal(DcWorld.SecondaryName, status.ActiveDomainController);
        Assert.True(status.FailoverEnabled);
        Assert.True(status.Degraded);
        Assert.Equal(1, world.Primary.Opens);
        Assert.Equal(0, world.Server.TotalWrites);
    }

    [Fact]
    public void RangeFailureRestartsEntireSnapshotWithoutMixingDcValues()
    {
        using var world = new DcWorld();
        world.Primary.Data.BeforeSearch = request =>
        {
            if (request.BaseDn != LdapNames.GuidBinding(world.User)) return null;
            if (request.Attributes.Contains("customAttribute"))
                return new([new(world.Primary.Data.UserDn, new Dictionary<string, IReadOnlyList<byte[]>>
                { ["customAttribute;range=0-0"] = [Encoding.UTF8.GetBytes("partial-primary-value")] })]);
            if (request.Attributes.Contains("customAttribute;range=1-*")) throw new LdapException(81);
            return null;
        };
        var detail = world.Gateway.Get(world.User);
        Assert.Equal(DcWorld.SecondaryName, detail.DomainController);
        Assert.Equal("Secondary", detail.DisplayName);
        Assert.Equal(["secondary-value"], Assert.Single(detail.Attributes, a => a.Name == "customAttribute").Values);
        Assert.All(world.Primary.Connections, connection => Assert.True(connection.Disposed));
    }

    [Theory]
    [InlineData("rodc")]
    [InlineData("domain")]
    [InlineData("hostname")]
    [InlineData("invocation")]
    [InlineData("certificate")]
    [InlineData("scope")]
    public void InvalidCandidateIsDisqualifiedWithoutWeakeningValidation(string fault)
    {
        using var world = new DcWorld();
        switch (fault)
        {
            case "rodc": world.Primary.Data.ReadOnlyController = true; break;
            case "domain": world.Primary.Data.DomainGuid = Guid.NewGuid(); break;
            case "hostname": world.Primary.Data.ReportedHostName = "alias.example.invalid"; break;
            case "invocation": world.Primary.Data.InvocationId = Guid.Empty; break;
            case "certificate": world.Primary.BindFailure = new AuthenticationException("synthetic certificate rejection"); break;
            case "scope": world.Primary.Data.DomainDn = "DC=other,DC=invalid"; break;
        }
        var status = world.Gateway.CheckAvailable();
        Assert.Equal(DcWorld.SecondaryName, status.ActiveDomainController);
        Assert.True(status.Degraded);
        Assert.All(world.Primary.Connections, connection => Assert.True(connection.Disposed));
        Assert.Equal(0, world.Server.TotalWrites);
    }

    [Theory]
    [InlineData(49)]
    [InlineData(50)]
    [InlineData(19)]
    [InlineData(21)]
    public void AuthenticationPermissionAndPolicyFailuresNeverTryAnotherDc(int code)
    {
        using var world = new DcWorld();
        if (code == 49) world.Primary.BindFailure = new LdapException(code);
        else world.Primary.BeforeRead = _ => throw new LdapException(code);
        Assert.ThrowsAny<Exception>(() => world.Gateway.Get(world.User));
        Assert.Equal(1, world.Primary.Opens);
        Assert.Equal(0, world.Secondary.Opens);
        Assert.Equal(0, world.Server.TotalWrites);
    }

    [Theory]
    [InlineData(51)]
    [InlineData(52)]
    [InlineData(81)]
    [InlineData(85)]
    [InlineData(91)]
    public void RecognizedReadAvailabilityFailuresCanSelectAnotherDc(int code)
    {
        using var world = new DcWorld();
        world.Primary.BeforeRead = _ => throw new LdapException(code);
        Assert.Equal(DcWorld.SecondaryName, world.Gateway.Get(world.User).DomainController);
    }

    [Fact]
    public async Task NotFoundAndVersionConflictDoNotFailOverOrReserveAWritingOperation()
    {
        using var world = new DcWorld();
        Assert.Equal(404, Assert.Throws<AgentException>(() => world.Gateway.Get(Guid.NewGuid())).Status);
        var detail = world.Gateway.Get(world.User);
        world.Primary.Data.Version = "124";
        var mutation = world.Change(detail.Version);
        Assert.Equal("version_conflict", (await Assert.ThrowsAsync<AgentException>(() =>
            world.Coordinator.Execute(world.Actor, world.User, mutation))).Code);
        Assert.Equal(0, world.Secondary.Opens);
        Assert.Empty(world.Journal.Journal.List(null, 50, null).Items);
        Assert.Equal(0, world.Server.TotalWrites);
    }

    [Fact]
    public async Task EqualUsnOnDifferentDcsCannotAuthorizeOldSnapshotButFreshSecondaryProofCan()
    {
        using var world = new DcWorld();
        var original = world.Gateway.Get(world.User);
        world.Primary.Offline = true;
        var request = world.Change(original.Version);
        Assert.Equal("dc_changed", (await Assert.ThrowsAsync<AgentException>(() =>
            world.Coordinator.Execute(world.Actor, world.User, request))).Code);
        Assert.Equal(DcWorld.SecondaryName, world.Selector.Current!.Identity.Fqdn);
        Assert.Equal("123", world.Secondary.Data.Version);
        Assert.Empty(world.Journal.Journal.List(null, 50, null).Items);
        Assert.Equal(0, world.Server.TotalWrites);
        var reviewed = world.Gateway.Get(world.User);
        var result = await world.Coordinator.Execute(world.Actor, world.User, world.Change(reviewed.Version));
        Assert.Equal("succeeded", result.Status);
        Assert.Equal(DcWorld.SecondaryName, result.DomainController);
        Assert.Equal("reviewed-change", world.Secondary.Data.CustomValue);
        Assert.Equal(1, world.Secondary.Writes);
        Assert.Equal(0, world.Primary.Writes);
    }

    [Fact]
    public async Task TamperedExpiredWrongTargetAndLegacyProofsCannotWrite()
    {
        using var world = new DcWorld();
        var detail = world.Gateway.Get(world.User);
        var parts = detail.Version.Split('.');
        parts[2] = (parts[2][0] == 'A' ? "B" : "A") + parts[2][1..];
        Assert.Equal("snapshot_invalid", (await Assert.ThrowsAsync<AgentException>(() =>
            world.Coordinator.Execute(world.Actor, world.User, world.Change(string.Join('.', parts))))).Code);
        Assert.Equal("snapshot_invalid", (await Assert.ThrowsAsync<AgentException>(() =>
            world.Coordinator.Execute(world.Actor, Guid.NewGuid(), world.Change(detail.Version)))).Code);
        Assert.Equal(422, (await Assert.ThrowsAsync<AgentException>(() =>
            world.Coordinator.Execute(world.Actor, world.User, world.Change("123")))).Status);
        world.Clock.Now = world.Clock.Now.AddSeconds(world.Options.SnapshotLifetimeSeconds + 1);
        Assert.Equal("snapshot_expired", (await Assert.ThrowsAsync<AgentException>(() =>
            world.Coordinator.Execute(world.Actor, world.User, world.Change(detail.Version)))).Code);
        Assert.Empty(world.Journal.Journal.List(null, 50, null).Items);
        Assert.Equal(0, world.Server.TotalWrites);
    }

    [Fact]
    public void ManagedConfigurationAndRestoreEpochArePartOfTheProof()
    {
        using var world = new DcWorld();
        var original = world.Gateway.Get(world.User);
        var changedConfiguration = new AgentOptions
        {
            DomainControllerFqdns = [DcWorld.PrimaryName, DcWorld.SecondaryName],
            ExpectedDomainGuid = DcWorld.DomainId,
            ManagedUserBaseDns = ["OU=Different,DC=example,DC=invalid"]
        };
        var changedProtector = new SnapshotProtector(world.Journal.Key, changedConfiguration, world.Clock);
        Assert.Equal("snapshot_invalid", Assert.Throws<AgentException>(() =>
            changedProtector.Verify(original.Version, world.User)).Code);
        world.Primary.Data.InvocationId = Guid.NewGuid();
        Assert.Equal("dc_identity_changed", Assert.Throws<AgentException>(() =>
            world.Gateway.Prepare(world.User, world.Change(original.Version))).Code);
        Assert.Equal(0, world.Server.TotalWrites);
        Assert.Equal(0, world.Secondary.Opens);
        var fresh = world.Gateway.Get(world.User);
        Assert.Equal(world.Primary.Data.InvocationId, world.Proofs.Verify(fresh.Version, world.User).InvocationId);
    }

    [Fact]
    public void RestartRejectsOldProofEvenWhenDomainInvocationAndUsnAreUnchanged()
    {
        using var world = new DcWorld();
        var old = world.Gateway.Get(world.User);
        using var restarted = new DcSelector(world.Options, world.Server, time: world.Clock);
        using var gateway = new DirectoryGateway(world.Options, restarted, world.Proofs, world.Cursors);
        _ = gateway.Get(world.User);
        Assert.Equal("dc_changed", Assert.Throws<AgentException>(() =>
            gateway.Prepare(world.User, world.Change(old.Version))).Code);
        Assert.Equal(0, world.Server.TotalWrites);
    }

    [Fact]
    public void AToBToACannotResurrectAnOldProof()
    {
        using var world = new DcWorld();
        var old = world.Gateway.Get(world.User);
        var oldEpoch = world.Selector.Current!.SelectionEpoch;
        world.Primary.Offline = true;
        Assert.Equal(DcWorld.SecondaryName, world.Gateway.Get(world.User).DomainController);
        world.Primary.Offline = false;
        world.Secondary.Offline = true;
        world.Clock.Now = world.Clock.Now.AddSeconds(world.Options.CandidateCooldownSeconds + 1);
        Assert.Equal(DcWorld.PrimaryName, world.Gateway.Get(world.User).DomainController);
        Assert.NotEqual(oldEpoch, world.Selector.Current!.SelectionEpoch);
        Assert.Equal("dc_changed", Assert.Throws<AgentException>(() =>
            world.Gateway.Prepare(world.User, world.Change(old.Version))).Code);
    }

    [Fact]
    public async Task SelectionChangeAfterJournalReservationProducesDefiniteNotSubmittedOutcome()
    {
        using var world = new DcWorld();
        var request = world.Change(world.Gateway.Get(world.User).Version);
        var journal = new JournalHook(world.Journal.Journal, () =>
        {
            world.Primary.Offline = true;
            Assert.Equal(DcWorld.SecondaryName, world.Gateway.Get(world.User).DomainController);
        });
        var coordinator = new OperationCoordinator(world.Gateway, journal, world.Loggers.CreateLogger<OperationCoordinator>());
        var result = await coordinator.Execute(world.Actor, world.User, request);
        Assert.Equal("failed", result.Status);
        Assert.Equal("write_not_submitted", result.Code);
        Assert.Equal(DcWorld.PrimaryName, result.DomainController);
        Assert.Equal(0, world.Server.TotalWrites);
        var opens = world.Server.TotalOpens;
        Assert.Equal("write_not_submitted", (await coordinator.Execute(world.Actor, world.User, request)).Code);
        Assert.Equal(opens, world.Server.TotalOpens);
    }

    [Theory]
    [InlineData("expiry")]
    [InlineData("invocation")]
    [InlineData("usn")]
    public async Task FinalSubmissionChecksCannotSendAStalePreparedWrite(string change)
    {
        using var world = new DcWorld();
        var request = world.Change(world.Gateway.Get(world.User).Version);
        var journal = new JournalHook(world.Journal.Journal, () =>
        {
            if (change == "expiry") world.Clock.Now = world.Clock.Now.AddMinutes(10);
            if (change == "invocation") world.Primary.Data.InvocationId = Guid.NewGuid();
            if (change == "usn") world.Primary.Data.Version = "124";
        });
        var coordinator = new OperationCoordinator(world.Gateway, journal, world.Loggers.CreateLogger<OperationCoordinator>());
        var result = await coordinator.Execute(world.Actor, world.User, request);
        Assert.Equal("write_not_submitted", result.Code);
        Assert.Equal("failed", result.Status);
        Assert.Equal(0, world.Server.TotalWrites);
    }

    [Theory]
    [InlineData("timeout")]
    [InlineData("server_down")]
    [InlineData("rejected")]
    [InlineData("succeeded")]
    public async Task SubmittedWritesAreNeverResentEvenAfterSwitchAndRestart(string failure)
    {
        using var world = new DcWorld();
        var request = world.Change(world.Gateway.Get(world.User).Version);
        world.Primary.OnWrite = _ =>
        {
            if (failure == "rejected") return WriteOutcome.Rejected;
            if (failure == "succeeded") return WriteOutcome.Success;
            world.Primary.Data.CustomValue = "possibly-applied";
            if (failure == "timeout") throw new TimeoutException("synthetic-provider-body");
            throw new LdapException(81);
        };
        var result = await world.Coordinator.Execute(world.Actor, world.User, request);
        Assert.Equal(failure == "succeeded" ? "succeeded" : failure == "rejected" ? "failed" : "unknown", result.Status);
        Assert.Equal(DcWorld.PrimaryName, result.DomainController);
        Assert.Equal(1, world.Primary.Writes);
        Assert.Equal(0, world.Secondary.Opens);
        world.Primary.Offline = true;
        _ = world.Gateway.Get(world.User);
        world.Clock.Now = world.Clock.Now.AddMinutes(10);
        var opens = world.Server.TotalOpens;
        using var restarted = new DcSelector(world.Options, world.Server, time: world.Clock);
        using var gateway = new DirectoryGateway(world.Options, restarted, world.Proofs, world.Cursors);
        var recovered = new SqliteOperationJournal(world.Journal.DatabasePath, world.Journal.Key, world.Cursors);
        var coordinator = new OperationCoordinator(gateway, recovered, world.Loggers.CreateLogger<OperationCoordinator>());
        var retried = await coordinator.Execute(world.Actor, world.User, request);
        Assert.Equal(result.Status, retried.Status);
        Assert.Equal(opens, world.Server.TotalOpens);
        Assert.Equal(1, world.Server.TotalWrites);
        Assert.DoesNotContain(world.Logs.Messages, text => text.Contains("synthetic-provider-body") || text.Contains(request.ExpectedVersion));
    }

    [Fact]
    public async Task EveryCandidateDownLeavesJournalAndWritesUntouchedButAuditReadsAvailable()
    {
        using var world = new DcWorld();
        var request = world.Change(world.Gateway.Get(world.User).Version);
        world.Primary.Offline = true;
        world.Secondary.Offline = true;
        Assert.Equal("no_healthy_domain_controller", (await Assert.ThrowsAsync<AgentException>(() =>
            world.Coordinator.Execute(world.Actor, world.User, request))).Code);
        Assert.Equal(0, world.Server.TotalWrites);
        Assert.Empty(world.Journal.Journal.List(null, 50, null).Items);
        await using var api = await ApiFixture.Create(world.Gateway);
        using var list = await api.Client.GetAsync("/v1/operations");
        Assert.Equal(System.Net.HttpStatusCode.OK, list.StatusCode);
        using var status = await api.Client.GetAsync("/v1/status");
        Assert.Equal(System.Net.HttpStatusCode.ServiceUnavailable, status.StatusCode);
    }

    [Fact]
    public void MigrationAddsDcColumnWithoutLosingHistoricalOutcomeOrDigest()
    {
        using var journal = new JournalFixture();
        var actor = Guid.NewGuid(); var user = Guid.NewGuid(); var request = JournalTests.Password();
        var digest = journal.Journal.Digest(actor, user, request);
        var (row, _) = journal.Journal.Begin(actor, user, request, digest);
        journal.Journal.Complete(row, WriteOutcome.Success);
        using (var connection = new SqliteConnection("Data Source=" + journal.DatabasePath + ";Pooling=False"))
        {
            connection.Open();
            using var command = connection.CreateCommand();
            command.CommandText = "ALTER TABLE operations DROP COLUMN domain_controller;";
            command.ExecuteNonQuery();
        }
        var migrated = new SqliteOperationJournal(journal.DatabasePath, journal.Key, journal.Cursors);
        var previous = migrated.FindMatching(request.OperationId, digest)!;
        Assert.Equal("succeeded", previous.Status);
        Assert.Null(previous.DomainController);
        Assert.Equal(actor, previous.ActorId);
        Assert.Single(migrated.List(null, 50, null).Items);
        var next = JournalTests.Password();
        migrated.Begin(actor, user, next, migrated.Digest(actor, user, next), DcWorld.SecondaryName);
        Assert.Equal(DcWorld.SecondaryName, migrated.Get(next.OperationId).DomainController);
    }

    [Fact]
    public void OverallBudgetAndShortConnectSlicesBoundFiniteAttempts()
    {
        var names = Enumerable.Range(1, 8).Select(i => $"dc{i}.example.invalid").ToArray();
        using var world = new DcWorld(new AgentOptions
        {
            DomainControllerFqdns = names, ExpectedDomainGuid = DcWorld.DomainId,
            ManagedUserBaseDns = [DirectoryFixture.BaseDn], ConnectTimeoutSeconds = 2,
            LdapTimeoutSeconds = 1, ReadBudgetSeconds = 10, CandidateBudgetSeconds = 5
        });
        foreach (var dc in world.Server.Dcs.Values) dc.ConnectDelay = TimeSpan.FromSeconds(20);
        var started = world.Clock.Now;
        Assert.Equal("failover_budget_exceeded", Assert.Throws<AgentException>(() => world.Gateway.CheckAvailable()).Code);
        Assert.Equal(TimeSpan.FromSeconds(10), world.Clock.Now - started);
        Assert.Equal(5, world.Server.TotalOpens);
        Assert.All(world.Server.Dcs.Values, dc => Assert.InRange(dc.Opens, 0, 1));
    }

    [Fact]
    public void RuntimeCandidateBudgetLeavesTimeForAnotherCompleteRead()
    {
        using var world = new DcWorld();
        world.Primary.ReadDelay = TimeSpan.FromSeconds(2);
        var started = world.Clock.Now;
        var detail = world.Gateway.Get(world.User);
        Assert.Equal(DcWorld.SecondaryName, detail.DomainController);
        Assert.True(world.Clock.Now - started <= TimeSpan.FromSeconds(world.Options.ReadBudgetSeconds));
        Assert.All(world.Primary.Connections, connection => Assert.True(connection.Disposed));
    }

    [Fact]
    public void CooldownSuppressesRepeatedFailedBinds()
    {
        using var world = new DcWorld();
        world.Primary.Offline = true;
        world.Secondary.Offline = true;
        Assert.Throws<AgentException>(() => world.Gateway.CheckAvailable());
        var attempts = world.Server.TotalOpens;
        Assert.Throws<AgentException>(() => world.Gateway.CheckAvailable());
        Assert.Equal(attempts, world.Server.TotalOpens);
        world.Clock.Now = world.Clock.Now.AddSeconds(world.Options.CandidateCooldownSeconds + 1);
        world.Secondary.Offline = false;
        Assert.Equal(DcWorld.SecondaryName, world.Gateway.CheckAvailable().ActiveDomainController);
    }
}

public sealed class DcWorld : IDisposable
{
    public const string PrimaryName = "primary.example.invalid";
    public const string SecondaryName = "secondary.example.invalid";
    public static readonly Guid DomainId = Guid.Parse("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa");
    public Guid User { get; } = Guid.NewGuid();
    public Guid Actor { get; } = Guid.NewGuid();
    public TestTime Clock { get; } = new();
    public AgentOptions Options { get; }
    public JournalFixture Journal { get; } = new();
    public SafeTestLogger Logs { get; } = new();
    public ILoggerFactory Loggers { get; }
    public MultiDcServer Server { get; }
    public FakeDc Primary => Server.Dcs[Options.Controllers[0]];
    public FakeDc Secondary => Server.Dcs[Options.Controllers[1]];
    public DcSelector Selector { get; }
    public SnapshotProtector Proofs { get; }
    public CursorProtector Cursors { get; }
    public UserSearchStore Searches { get; }
    public DirectoryGateway Gateway { get; }
    public OperationCoordinator Coordinator { get; }
    public DcWorld(AgentOptions? options = null)
    {
        Options = options ?? new AgentOptions
        {
            DomainControllerFqdns = [PrimaryName, SecondaryName], ExpectedDomainGuid = DomainId,
            ManagedUserBaseDns = [DirectoryFixture.BaseDn]
        };
        Loggers = LoggerFactory.Create(builder => builder.AddProvider(Logs));
        Server = new(User, Options, Clock);
        Selector = new(Options, Server, Loggers.CreateLogger<DcSelector>(), Clock);
        Proofs = new(Journal.Key, Options, Clock);
        Cursors = new(Journal.Key, Clock);
        Searches = new(time: Clock);
        Gateway = new(Options, Selector, Proofs, Cursors, Searches);
        Coordinator = new(Gateway, Journal.Journal, Loggers.CreateLogger<OperationCoordinator>());
    }
    public UpdateAttributes Change(string proof) => new()
    {
        OperationId = Guid.NewGuid(), SubmissionId = Guid.NewGuid(), ExpectedVersion = proof, Confirmed = true,
        Changes = [new() { Name = "customAttribute", Values = ["reviewed-change"] }]
    };
    public void Dispose()
    {
        Gateway.Dispose(); Searches.Dispose(); Selector.Dispose(); Server.Dispose(); Loggers.Dispose(); Journal.Dispose();
    }
}

public sealed class FakeDc(Guid user, string name) : IDisposable
{
    public DirectoryFixture Data { get; } = new(user, name)
    {
        DomainGuid = DcWorld.DomainId,
        DisplayName = name == DcWorld.PrimaryName ? "Primary" : "Secondary",
        CustomValue = name == DcWorld.PrimaryName ? "primary-value" : "secondary-value"
    };
    public int Opens;
    public int Writes;
    public bool Offline { get; set; }
    public Exception? BindFailure { get; set; }
    public Func<LdapSearch, LdapPage?>? BeforeRead { get; set; }
    public Func<DirectoryRequest, WriteOutcome>? OnWrite { get; set; }
    public TimeSpan ConnectDelay { get; set; }
    public TimeSpan ReadDelay { get; set; }
    public bool Paged { get; set; }
    public List<MultiDcServer.Session> Connections { get; } = [];
    public void Dispose() { foreach (var connection in Connections) connection.Dispose(); Data.Dispose(); }
}

public sealed class MultiDcServer : ILdapSessionFactory, IDisposable
{
    private readonly AgentOptions options;
    private readonly TestTime clock;
    public IReadOnlyDictionary<string, FakeDc> Dcs { get; }
    public int TotalOpens => Dcs.Values.Sum(dc => dc.Opens);
    public int TotalWrites => Dcs.Values.Sum(dc => dc.Writes);
    public MultiDcServer(Guid user, AgentOptions options, TestTime clock)
    {
        this.options = options; this.clock = clock;
        Dcs = options.Controllers.ToDictionary(n => n, n => new FakeDc(user, n), StringComparer.OrdinalIgnoreCase);
    }
    public ILdapSession Open(string domainController, ReadBudget budget)
    {
        var dc = Dcs[domainController];
        Interlocked.Increment(ref dc.Opens);
        Delay(dc.ConnectDelay, budget, options.ConnectTimeoutSeconds);
        if (dc.Offline) throw new LdapException(81);
        if (dc.BindFailure is not null) throw dc.BindFailure;
        var session = new Session(this, dc, budget);
        lock (dc.Connections) dc.Connections.Add(session);
        return session;
    }
    private void Delay(TimeSpan wanted, ReadBudget budget, int maximumSeconds)
    {
        if (wanted == TimeSpan.Zero) { budget.Check(); return; }
        var allowed = budget.Timeout(maximumSeconds);
        clock.Now += wanted > allowed ? allowed : wanted;
        budget.Check();
        if (wanted > allowed) throw new LdapException(85);
    }
    public void Dispose() { foreach (var dc in Dcs.Values) dc.Dispose(); }
    public sealed class Session(MultiDcServer server, FakeDc dc, ReadBudget initialBudget) : ILdapSession
    {
        private ReadBudget budget = initialBudget;
        private readonly byte[] cookie = RandomNumberGenerator.GetBytes(24);
        private int page;
        public bool Disposed { get; private set; }
        public void SetReadBudget(ReadBudget value) => budget = value;
        public LdapPage Search(LdapSearch request)
        {
            ObjectDisposedException.ThrowIf(Disposed, this);
            server.Delay(dc.ReadDelay, budget, server.options.LdapTimeoutSeconds);
            if (dc.Offline) throw new LdapException(81);
            if (dc.BeforeRead?.Invoke(request) is { } overridden) return overridden;
            var result = dc.Data.Session.Search(request);
            if (dc.Paged && request.PageSize is not null && request.Scope == SearchScope.Subtree &&
                request.Filter.Contains("(objectCategory=person)(objectClass=user)", StringComparison.Ordinal))
            {
                if (page++ == 0)
                {
                    Assert.Empty(request.Cookie ?? []);
                    return result with { Cookie = cookie };
                }
                Assert.Equal(cookie, request.Cookie);
                return result with { Cookie = [] };
            }
            return result;
        }
        public WriteOutcome Write(DirectoryRequest request)
        {
            ObjectDisposedException.ThrowIf(Disposed, this);
            Interlocked.Increment(ref dc.Writes);
            if (dc.OnWrite is not null) return dc.OnWrite(request);
            if (request is ModifyRequest modify)
                foreach (DirectoryAttributeModification change in modify.Modifications)
                    if (change.Name == "customAttribute" && change.Count == 1) dc.Data.CustomValue = (string)change[0];
            dc.Data.Version = (long.Parse(dc.Data.Version, CultureInfo.InvariantCulture) + 1).ToString(CultureInfo.InvariantCulture);
            return WriteOutcome.Success;
        }
        public void Dispose() => Disposed = true;
    }
}

public sealed class JournalHook(IOperationJournal inner, Action afterBegin) : IOperationJournal
{
    public byte[] Digest(Guid actor, Guid target, Mutation request) => inner.Digest(actor, target, request);
    public Operation? FindMatching(Guid id, byte[] digest) => inner.FindMatching(id, digest);
    public (Operation Operation, bool Created) Begin(Guid actor, Guid target, Mutation request, byte[] digest, string? domainController = null)
    {
        var result = inner.Begin(actor, target, request, digest, domainController);
        if (result.Created) afterBegin();
        return result;
    }
    public Operation Complete(Operation operation, WriteOutcome outcome) => inner.Complete(operation, outcome);
    public Operation Get(Guid id) => inner.Get(id);
    public OperationPage List(Guid? user, int limit, string? cursor) => inner.List(user, limit, cursor);
}
