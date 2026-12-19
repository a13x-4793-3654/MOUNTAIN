using System.DirectoryServices.Protocols;
using System.Globalization;
using System.Net;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using Mountain.DirectoryAgent;
using Xunit;

namespace DirectoryAgent.Tests;

public sealed class PaginationTests
{
    [Fact]
    public async Task SeparateHttpRequestsUseTheOriginalBoundConnection()
    {
        using var paging = new PagingFixture(3);
        await using var api = await ApiFixture.Create(paging.Gateway);
        var ids = new List<Guid>();
        string? cursor = null;
        do
        {
            var url = "/v1/users?q=example&limit=1" +
                (cursor is null ? "" : "&cursor=" + Uri.EscapeDataString(cursor));
            using var response = await api.Client.GetAsync(url);
            Assert.Equal(HttpStatusCode.OK, response.StatusCode);
            Assert.True(response.Headers.CacheControl!.NoStore);
            var page = JsonSerializer.Deserialize<UserPage>(await response.Content.ReadAsStringAsync(), Contract.Json)!;
            ids.Add(Assert.Single(page.Items).Id);
            cursor = page.NextCursor;
        } while (cursor is not null);
        Assert.Equal(3, ids.Distinct().Count());
        Assert.Single(paging.Server.Connections);
        Assert.Equal(3, paging.Server.PageReads);
        Assert.True(paging.Server.Connections[0].Disposed);
        Assert.Equal(2, paging.Server.SuccessfulContinuations);
    }

    [Fact]
    public void CookiesStayServerSideAndBaseTraversalContinuesWithoutSkippingRows()
    {
        using var paging = new PagingFixture(1, 3);
        var first = paging.Gateway.Search("example", 2, null);
        Assert.Equal(2, first.Items.Count);
        Assert.NotNull(first.NextCursor);
        var position = paging.Cursors.Unprotect(first.NextCursor, "users", paging.Context("example", 2));
        Assert.NotNull(position.SessionId);
        Assert.Null(position.Cookie);
        Assert.Equal(0, position.BaseIndex);
        Assert.Equal(1, position.After);
        var next = paging.Gateway.Search("example", 2, first.NextCursor);
        Assert.Equal(2, next.Items.Count);
        Assert.Null(next.NextCursor);
        Assert.Equal(4, first.Items.Concat(next.Items).Select(u => u.Id).Distinct().Count());
        Assert.Single(paging.Server.Connections);
        Assert.Equal([2, 1, 2], paging.Server.PageSizes);
        Assert.Equal([PagingFixture.BaseOne, PagingFixture.BaseTwo, PagingFixture.BaseTwo], paging.Server.PageBases);
    }

    [Fact]
    public void MostRecentContinuationCanBeReplayedWithoutReusingConsumedLdapCookie()
    {
        using var paging = new PagingFixture(4);
        var first = paging.Gateway.Search("", 1, null);
        var second = paging.Gateway.Search("", 1, first.NextCursor);
        var reads = paging.Server.PageReads;
        var replay = paging.Gateway.Search("", 1, first.NextCursor);
        Assert.Same(second, replay);
        Assert.Equal(reads, paging.Server.PageReads);
        var third = paging.Gateway.Search("", 1, second.NextCursor);
        Assert.Equal("cursor_consumed", Assert.Throws<AgentException>(() =>
            paging.Gateway.Search("", 1, first.NextCursor)).Code);
        var last = paging.Gateway.Search("", 1, third.NextCursor);
        Assert.Null(last.NextCursor);
        Assert.Same(last, paging.Gateway.Search("", 1, third.NextCursor));
        Assert.Single(paging.Server.Connections);
        Assert.True(paging.Server.Connections[0].Disposed);
    }

    [Fact]
    public void QueryLimitBaseAndControllerBindingCannotBeChanged()
    {
        using var paging = new PagingFixture(3);
        var first = paging.Gateway.Search("example", 1, null);
        Assert.Throws<AgentException>(() => paging.Gateway.Search("different", 1, first.NextCursor));
        Assert.Throws<AgentException>(() => paging.Gateway.Search("example", 2, first.NextCursor));
        using var otherBase = new DirectoryGateway(new AgentOptions
        {
            DomainControllerFqdn = PagingFixture.Controller, ManagedUserBaseDns = [PagingFixture.BaseTwo]
        }, paging.Selector, paging.Proofs, paging.Cursors, paging.Store);
        Assert.Throws<AgentException>(() => otherBase.Search("example", 1, first.NextCursor));
        using var otherController = new DirectoryGateway(new AgentOptions
        {
            DomainControllerFqdn = "other-dc.example.invalid", ManagedUserBaseDns = [PagingFixture.BaseOne]
        }, paging.Selector, paging.Proofs, paging.Cursors, paging.Store);
        Assert.Throws<AgentException>(() => otherController.Search("example", 1, first.NextCursor));
        Assert.Single(paging.Server.Connections);
        Assert.Equal(1, paging.Server.PageReads);
    }

    [Fact]
    public void MissingStateAfterRestartNeverCreatesANewBindForAnOldCookie()
    {
        using var paging = new PagingFixture(3);
        var first = paging.Gateway.Search("", 1, null);
        using var restartedStore = new UserSearchStore();
        var restartedServer = new ConnectionBoundServer(new Dictionary<string, int> { [PagingFixture.BaseOne] = 3 });
        using var restartedSelector = new DcSelector(paging.Options, restartedServer);
        using var restarted = new DirectoryGateway(paging.Options, restartedSelector, paging.Proofs, paging.Cursors, restartedStore);
        var error = Assert.Throws<AgentException>(() => restarted.Search("", 1, first.NextCursor));
        Assert.Equal(409, error.Status);
        Assert.Equal("cursor_expired", error.Code);
        Assert.Empty(restartedServer.Connections);
    }

    [Fact]
    public void ConnectionLossInvalidatesTheCursorAndNeverRebindsOrReplays()
    {
        using var paging = new PagingFixture(3);
        var first = paging.Gateway.Search("", 1, null);
        paging.Server.FailNextPage = true;
        Assert.Equal("no_healthy_domain_controller", Assert.Throws<AgentException>(() =>
            paging.Gateway.Search("", 1, first.NextCursor)).Code);
        Assert.True(paging.Server.Connections[0].Disposed);
        Assert.Equal("cursor_expired", Assert.Throws<AgentException>(() =>
            paging.Gateway.Search("", 1, first.NextCursor)).Code);
        Assert.Single(paging.Server.Connections);
        Assert.Equal(0, paging.Server.SuccessfulContinuations);
    }

    [Fact]
    public void LegacyRawCookieCursorIsRejectedBeforeOpeningAConnection()
    {
        using var paging = new PagingFixture(3);
        var token = paging.Cursors.Protect(new("users", paging.Context("", 1), paging.Cursors.Expiry,
            Cookie: Convert.ToBase64String("synthetic-connection-cookie"u8)));
        Assert.Equal(422, Assert.Throws<AgentException>(() => paging.Gateway.Search("", 1, token)).Status);
        Assert.Empty(paging.Server.Connections);
    }

    [Fact]
    public void ExpiryClosesIdleConnectionsWithoutFurtherHttpRequests()
    {
        var clock = new PagingTime();
        using var paging = new PagingFixture(3, clock: clock);
        var first = paging.Gateway.Search("", 1, null);
        Assert.False(paging.Server.Connections[0].Disposed);
        clock.Advance(TimeSpan.FromMinutes(16));
        Assert.True(paging.Server.Connections[0].Disposed);
        Assert.Throws<AgentException>(() => paging.Gateway.Search("", 1, first.NextCursor));
        Assert.Single(paging.Server.Connections);
    }

    [Fact]
    public void CapacityLimitRejectsBeforeOpeningAnotherLdapConnection()
    {
        using var paging = new PagingFixture(3);
        for (var i = 0; i < UserSearchStore.MaximumSearches; i++)
            Assert.NotNull(paging.Gateway.Search(i.ToString(CultureInfo.InvariantCulture), 1, null).NextCursor);
        var error = Assert.Throws<AgentException>(() => paging.Gateway.Search("one-too-many", 1, null));
        Assert.Equal(503, error.Status);
        Assert.Equal("search_capacity_exceeded", error.Code);
        Assert.Equal(UserSearchStore.MaximumSearches, paging.Server.Connections.Count);
    }

    [Fact]
    public async Task ConcurrentConsumptionIsExplicitlyRejectedWithoutInterleavingLdapRequests()
    {
        using var paging = new PagingFixture(3);
        var first = paging.Gateway.Search("", 1, null);
        using var entered = new ManualResetEventSlim();
        using var release = new ManualResetEventSlim();
        paging.Server.BeforeContinuation = () =>
        {
            entered.Set();
            if (!release.Wait(TimeSpan.FromSeconds(10))) throw new TimeoutException("Isolated test synchronization failed.");
        };
        var continuing = Task.Run(() => paging.Gateway.Search("", 1, first.NextCursor));
        try
        {
            Assert.True(entered.Wait(TimeSpan.FromSeconds(10)));
            var error = Assert.Throws<AgentException>(() => paging.Gateway.Search("", 1, first.NextCursor));
            Assert.Equal("cursor_in_use", error.Code);
        }
        finally { release.Set(); }
        Assert.Single((await continuing).Items);
        Assert.Single(paging.Server.Connections);
        Assert.Equal(1, paging.Server.SuccessfulContinuations);
    }

    [Fact]
    public void ChangedSafeProjectionInvalidatesSearchRatherThanChangingAnActivePagedQuery()
    {
        using var paging = new PagingFixture(3);
        var first = paging.Gateway.Search("", 1, null);
        paging.Server.HideDisplayName = true;
        Assert.Equal("search_projection_changed", Assert.Throws<AgentException>(() =>
            paging.Gateway.Search("", 1, first.NextCursor)).Code);
        Assert.Equal(1, paging.Server.PageReads);
        Assert.True(paging.Server.Connections[0].Disposed);
    }

    [Theory]
    [InlineData(0, 0)]
    [InlineData(0, 3)]
    [InlineData(2, 3)]
    public void EmptyBasesAndExactPageBoundariesDoNotTruncateTraversal(int firstCount, int secondCount)
    {
        using var paging = new PagingFixture(firstCount, secondCount);
        var ids = new List<Guid>();
        string? cursor = null;
        do
        {
            var page = paging.Gateway.Search("", 2, cursor);
            ids.AddRange(page.Items.Select(item => item.Id));
            cursor = page.NextCursor;
        } while (cursor is not null);
        Assert.Equal(firstCount + secondCount, ids.Count);
        Assert.Equal(ids.Count, ids.Distinct().Count());
        Assert.Single(paging.Server.Connections);
        Assert.True(paging.Server.Connections[0].Disposed);
    }

    [Fact]
    public void ShutdownDisposesEveryAbandonedSearchConnection()
    {
        using var paging = new PagingFixture(3);
        paging.Gateway.Search("first", 1, null);
        paging.Gateway.Search("second", 1, null);
        paging.Store.Dispose();
        Assert.Equal(2, paging.Server.Connections.Count);
        Assert.All(paging.Server.Connections, connection => Assert.True(connection.Disposed));
    }
}

public sealed class PagingFixture : IDisposable
{
    public const string Controller = "dc.example.invalid";
    public const string BaseOne = "OU=People,DC=example,DC=invalid";
    public const string BaseTwo = "OU=Other People,DC=example,DC=invalid";
    public AgentOptions Options { get; }
    public CursorProtector Cursors { get; }
    public UserSearchStore Store { get; }
    public ConnectionBoundServer Server { get; }
    public DirectoryGateway Gateway { get; }
    public DcSelector Selector { get; }
    public SnapshotProtector Proofs { get; }
    public PagingFixture(int firstCount, int? secondCount = null, TimeProvider? clock = null)
    {
        var counts = new Dictionary<string, int> { [BaseOne] = firstCount };
        if (secondCount is not null) counts.Add(BaseTwo, secondCount.Value);
        Options = new() { DomainControllerFqdn = Controller, ManagedUserBaseDns = counts.Keys.ToArray() };
        var key = RandomNumberGenerator.GetBytes(32);
        Cursors = new(key, clock);
        Store = new(time: clock);
        Server = new(counts);
        Selector = new(Options, Server, time: clock);
        Proofs = new(key, Options, clock);
        Gateway = new(Options, Selector, Proofs, Cursors, Store);
    }
    public string Context(string query, int limit) => CursorProtector.Context(
        query, limit.ToString(CultureInfo.InvariantCulture), Options.ScopeBinding);
    public void Dispose()
    {
        Gateway.Dispose();
        Store.Dispose();
        Selector.Dispose();
    }
}

public sealed class ConnectionBoundServer(IReadOnlyDictionary<string, int> counts) : ILdapSessionFactory
{
    private readonly IReadOnlyDictionary<string, int> countsByBase = counts;
    private readonly DirectoryFixture metadata = new();
    public List<BoundConnection> Connections { get; } = [];
    public List<int> PageSizes { get; } = [];
    public List<string> PageBases { get; } = [];
    public int PageReads { get; private set; }
    public int SuccessfulContinuations { get; private set; }
    public bool FailNextPage { get; set; }
    public bool HideDisplayName { get; set; }
    public Action? BeforeContinuation { get; set; }
    public ILdapSession Open(string domainController, ReadBudget budget)
    {
        var connection = new BoundConnection(this);
        Connections.Add(connection);
        return connection;
    }

    public sealed class BoundConnection(ConnectionBoundServer server) : ILdapSession
    {
        private readonly Dictionary<string, (string Base, string Filter, string[] Attributes, int Offset)> cookies = [];
        public bool Disposed { get; private set; }
        public LdapPage Search(LdapSearch request)
        {
            ObjectDisposedException.ThrowIf(Disposed, this);
            if (request.Scope == SearchScope.Base && server.countsByBase.ContainsKey(request.BaseDn) &&
                request.Filter.Contains("(objectClass=organizationalUnit)", StringComparison.Ordinal))
                return new([new(request.BaseDn, new Dictionary<string, IReadOnlyList<byte[]>>())]);
            if (request.Scope != SearchScope.Subtree || request.PageSize is null ||
                !request.Filter.Contains("(objectCategory=person)(objectClass=user)", StringComparison.Ordinal))
            {
                var result = server.metadata.Session.Search(request);
                if (!server.HideDisplayName) return result;
                return result with
                {
                    Rows = result.Rows.Select(row =>
                    {
                        if (row.Text("lDAPDisplayName") != "displayName") return row;
                        var attrs = row.Attributes.ToDictionary(p => p.Key, p => p.Value, StringComparer.OrdinalIgnoreCase);
                        attrs["searchFlags"] = [Encoding.UTF8.GetBytes("128")];
                        return row with { Attributes = attrs };
                    }).ToArray()
                };
            }
            server.PageReads++;
            server.PageSizes.Add(request.PageSize.Value);
            server.PageBases.Add(request.BaseDn);
            if (server.FailNextPage)
            {
                server.FailNextPage = false;
                throw new IOException("Simulated lost LDAP connection.");
            }
            var offset = 0;
            if (request.Cookie is { Length: > 0 })
            {
                server.BeforeContinuation?.Invoke();
                if (!cookies.Remove(Convert.ToBase64String(request.Cookie), out var expected))
                    throw new InvalidOperationException("Paging cookie belongs to another connection or was already consumed.");
                Assert.Equal(expected.Base, request.BaseDn);
                Assert.Equal(expected.Filter, request.Filter);
                Assert.Equal(expected.Attributes, request.Attributes);
                offset = expected.Offset;
                server.SuccessfulContinuations++;
            }
            var total = server.countsByBase[request.BaseDn];
            var number = Math.Min(request.PageSize.Value, total - offset);
            var rows = Enumerable.Range(offset, number).Select(index =>
            {
                var prefix = request.BaseDn == PagingFixture.BaseOne ? 1 : 2;
                var id = Guid.Parse($"{prefix:D8}-0000-4000-8000-{index + 1:D12}");
                var dn = $"CN=Example {index + 1},{request.BaseDn}";
                return new LdapRow(dn, new Dictionary<string, IReadOnlyList<byte[]>>(StringComparer.OrdinalIgnoreCase)
                {
                    ["objectGUID"] = [id.ToByteArray()],
                    ["distinguishedName"] = [Encoding.UTF8.GetBytes(dn)],
                    ["uSNChanged"] = [Encoding.UTF8.GetBytes("123")],
                    ["sAMAccountName"] = [Encoding.UTF8.GetBytes($"example.{prefix}.{index + 1}")],
                    ["displayName"] = [Encoding.UTF8.GetBytes($"Example {index + 1}")]
                });
            }).ToArray();
            byte[] next = [];
            if (offset + number < total)
            {
                next = RandomNumberGenerator.GetBytes(24);
                cookies.Add(Convert.ToBase64String(next),
                    (request.BaseDn, request.Filter, request.Attributes.ToArray(), offset + number));
            }
            return new(rows, next);
        }
        public WriteOutcome Write(DirectoryRequest request) => throw new InvalidOperationException("No writes in paging tests.");
        public void Dispose() { Disposed = true; cookies.Clear(); }
    }
}

public sealed class PagingTime : TimeProvider
{
    private DateTimeOffset now = DateTimeOffset.UtcNow;
    private readonly List<ManualTimer> timers = [];
    public override DateTimeOffset GetUtcNow() => now;
    public override ITimer CreateTimer(TimerCallback callback, object? state, TimeSpan dueTime, TimeSpan period)
    {
        var timer = new ManualTimer(callback, state);
        timers.Add(timer);
        return timer;
    }
    public void Advance(TimeSpan duration)
    {
        now += duration;
        foreach (var timer in timers.ToArray()) timer.Fire();
    }
    private sealed class ManualTimer(TimerCallback callback, object? state) : ITimer
    {
        private bool disposed;
        public void Fire() { if (!disposed) callback(state); }
        public bool Change(TimeSpan dueTime, TimeSpan period) => !disposed;
        public void Dispose() => disposed = true;
        public ValueTask DisposeAsync() { Dispose(); return ValueTask.CompletedTask; }
    }
}
