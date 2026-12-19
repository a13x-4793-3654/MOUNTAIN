using System.Collections.Concurrent;
using System.DirectoryServices.Protocols;
using System.Text;
using Microsoft.Extensions.Logging;
using Mountain.DirectoryAgent;
using Xunit;

namespace DirectoryAgent.Tests;

public sealed class NativeRetirementTests
{
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task LateBindCompletionCannotPublishAnOldSelection(bool lateFailure)
    {
        using var harness = new NativeHarness();
        using var entered = new ManualResetEventSlim();
        using var release = new ManualResetEventSlim();
        harness.BeforeBind = connection =>
        {
            if (connection.Endpoint != DcWorld.PrimaryName) return;
            entered.Set();
            WaitForRelease(release);
            Assert.False(connection.Disposed);
            if (lateFailure) throw new LdapException(81, "synthetic-late-bind-diagnostic");
        };
        var reading = Task.Run(() => harness.Gateway.Get(harness.World.User));
        NativeConnection? original = null;
        DcSelection? selected = null;
        try
        {
            Assert.True(entered.Wait(TimeSpan.FromSeconds(10)));
            var detail = await reading.WaitAsync(TimeSpan.FromSeconds(15));
            Assert.Equal(DcWorld.SecondaryName, detail.DomainController);
            Assert.Equal("Secondary", detail.DisplayName);
            selected = harness.Selector.Current;
            Assert.Equal(selected!.SelectionEpoch, harness.World.Proofs.Verify(detail.Version, detail.Id).SelectionEpoch);
            original = Assert.Single(harness.Connections, c => c.Endpoint == DcWorld.PrimaryName);
            Assert.False(original.Disposed);
            Assert.Equal(0, original.Searches);
            Assert.Null(original.Session);
        }
        finally
        {
            release.Set();
            await reading.WaitAsync(TimeSpan.FromSeconds(15));
        }
        await original!.Closed.Task.WaitAsync(TimeSpan.FromSeconds(5));
        Assert.Same(selected, harness.Selector.Current);
        Assert.Equal(0, original.Searches);
        Assert.Equal(0, original.Writes);
        Assert.Equal(1, original.DisposeCount);
        Assert.False(original.PrematureDisposal);
        Assert.False(original.AccessAfterDisposal);
        Assert.DoesNotContain(harness.World.Logs.Messages, text => text.Contains("synthetic-late-bind-diagnostic"));
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task LateSearchCompletionCannotReuseSessionOrPublishAnOldSelection(bool lateFailure)
    {
        using var harness = new NativeHarness();
        using var entered = new ManualResetEventSlim();
        using var release = new ManualResetEventSlim();
        harness.BeforeSearch = (connection, search) =>
        {
            if (connection.Endpoint != DcWorld.PrimaryName || !search.Attributes.Contains("customAttribute")) return;
            entered.Set();
            WaitForRelease(release);
            Assert.False(connection.Disposed);
            if (lateFailure) throw new LdapException(85, "synthetic-late-search-diagnostic");
        };
        var reading = Task.Run(() => harness.Gateway.Get(harness.World.User));
        NativeConnection? original = null;
        DcSelection? selected = null;
        try
        {
            Assert.True(entered.Wait(TimeSpan.FromSeconds(10)));
            var originalSelection = harness.Selector.Current;
            var detail = await reading.WaitAsync(TimeSpan.FromSeconds(15));
            Assert.Equal(DcWorld.SecondaryName, detail.DomainController);
            Assert.Equal("Secondary", detail.DisplayName);
            selected = harness.Selector.Current;
            Assert.NotSame(originalSelection, selected);
            Assert.Equal(selected!.SelectionEpoch, harness.World.Proofs.Verify(detail.Version, detail.Id).SelectionEpoch);
            original = Assert.Single(harness.Connections, c => c.Endpoint == DcWorld.PrimaryName);
            Assert.False(original.Disposed);
            AssertUnavailableSessionCannotBeReassigned(original);
            original.Session!.Dispose();
            Assert.False(original.Disposed);
        }
        finally
        {
            release.Set();
            await reading.WaitAsync(TimeSpan.FromSeconds(15));
        }
        await original!.Closed.Task.WaitAsync(TimeSpan.FromSeconds(5));
        AssertUnavailableSessionCannotBeReassigned(original);
        original.Session!.Dispose();
        Assert.Same(selected, harness.Selector.Current);
        Assert.Equal(1, original.DisposeCount);
        Assert.False(original.PrematureDisposal);
        Assert.False(original.AccessAfterDisposal);
        Assert.DoesNotContain(harness.World.Logs.Messages, text => text.Contains("synthetic-late-search-diagnostic"));
    }

    [Theory]
    [InlineData(85, false)]
    [InlineData(81, false)]
    [InlineData(85, true)]
    [InlineData(81, true)]
    public async Task SubmittedPasswordWriteOutlivesCallerDeadlineWithoutEarlyCleanupOrReplay(int ldapError, bool ownPassword)
    {
        using var harness = new NativeHarness();
        using var entered = new ManualResetEventSlim();
        using var release = new ManualResetEventSlim();
        var world = harness.World;
        world.Primary.Data.Descriptor = V2Tests.Sd();
        world.Secondary.Data.Descriptor = V2Tests.Sd();
        var detail = harness.Gateway.Get(world.User);
        Mutation request = ownPassword ? V2Tests.Own(world.Primary.Data, detail.Version) : JournalTests.Password(version: detail.Version);
        var expectedPasswords = request is ChangePassword own ? new[] { own.CurrentPassword, own.NewPassword }
            : [((ResetPassword)request).NewPassword];
        NativeConnection? connection = null;
        byte[]? passwordBytes = null;
        var allPasswordBytes = new List<byte[]>();
        ModifyRequest? nativeRequest = null;
        var buffersAliveAtNativeReturn = false;
        harness.OnWrite = (current, submitted) =>
        {
            connection = current;
            nativeRequest = Assert.IsType<ModifyRequest>(submitted);
            passwordBytes = Assert.IsType<byte[]>(nativeRequest.Modifications[0][0]);
            allPasswordBytes.AddRange(nativeRequest.Modifications.Cast<DirectoryAttributeModification>()
                .Where(c => c.Name == "unicodePwd").Select(c => Assert.IsType<byte[]>(c[0])));
            Assert.Equal(expectedPasswords.Length, allPasswordBytes.Count);
            entered.Set();
            WaitForRelease(release);
            buffersAliveAtNativeReturn = allPasswordBytes.Select(Encoding.Unicode.GetString)
                .SequenceEqual(expectedPasswords.Select(p => "\"" + p + "\""));
            Assert.False(current.Disposed);
            throw new LdapException(ldapError, "synthetic-submitted-write-diagnostic");
        };
        var writing = Task.Run(() => harness.Coordinator.Execute(world.Actor, world.User, request));
        try
        {
            Assert.True(entered.Wait(TimeSpan.FromSeconds(10)));
            Assert.Equal("unknown", world.Journal.Journal.Get(request.OperationId).Status);
            await Assert.ThrowsAsync<TimeoutException>(() =>
                writing.WaitAsync(TimeSpan.FromSeconds(world.Options.LdapTimeoutSeconds + 0.25)));
            Assert.False(writing.IsCompleted);
            Assert.NotNull(passwordBytes);
            Assert.Equal("\"" + expectedPasswords[0] + "\"", Encoding.Unicode.GetString(passwordBytes));
            Assert.Equal(expectedPasswords.Select(p => "\"" + p + "\""), allPasswordBytes.Select(Encoding.Unicode.GetString));
            Assert.Single(nativeRequest!.Modifications[0]);

            AssertUnavailableSessionCannotBeReassigned(connection!);
            connection!.Session!.Dispose();
            await Assert.ThrowsAsync<TimeoutException>(() => connection.Closed.Task.WaitAsync(TimeSpan.FromMilliseconds(100)));
            Assert.False(connection.Disposed);
            Assert.False(writing.IsCompleted);
            Assert.Equal("\"" + expectedPasswords[0] + "\"", Encoding.Unicode.GetString(passwordBytes));
            Assert.Equal(expectedPasswords.Select(p => "\"" + p + "\""), allPasswordBytes.Select(Encoding.Unicode.GetString));
            Assert.DoesNotContain(harness.Connections, c => c.Endpoint == DcWorld.SecondaryName);
        }
        finally
        {
            release.Set();
            await writing.WaitAsync(TimeSpan.FromSeconds(15));
        }
        var result = await writing;
        Assert.True(buffersAliveAtNativeReturn);
        Assert.Equal("unknown", result.Status);
        Assert.Equal("outcome_unknown", result.Code);
        Assert.Equal(DcWorld.PrimaryName, result.DomainController);
        Assert.Equal("unknown", world.Journal.Journal.Get(request.OperationId).Status);
        Assert.All(passwordBytes!, value => Assert.Equal((byte)0, value));
        Assert.All(allPasswordBytes.SelectMany(b => b), value => Assert.Equal((byte)0, value));
        Assert.Empty(nativeRequest!.Modifications[0]);
        await connection!.Closed.Task.WaitAsync(TimeSpan.FromSeconds(5));
        Assert.Equal(1, connection.DisposeCount);
        Assert.False(connection.PrematureDisposal);
        Assert.False(connection.AccessAfterDisposal);

        world.Primary.Offline = true;
        Assert.Equal(DcWorld.SecondaryName, harness.Gateway.Get(world.User).DomainController);
        var opens = harness.Connections.Count;
        var previous = await harness.Coordinator.Execute(world.Actor, world.User, request);
        Assert.Equal("unknown", previous.Status);
        Assert.Equal(opens, harness.Connections.Count);
        Assert.Equal(1, harness.Connections.Sum(c => c.Writes));
        Assert.All(harness.Connections.Where(c => c.Endpoint == DcWorld.SecondaryName), c => Assert.Equal(0, c.Writes));
        Assert.DoesNotContain(world.Logs.Messages, text => text.Contains("synthetic-submitted-write-diagnostic") ||
            expectedPasswords.Any(text.Contains) || text.Contains(request.ExpectedVersion));
    }

    private static void AssertUnavailableSessionCannotBeReassigned(NativeConnection connection)
    {
        var reads = connection.Searches;
        var writes = connection.Writes;
        connection.Session!.SetReadBudget(new(TimeSpan.FromSeconds(5)));
        Assert.Equal("dc_session_lost", Assert.Throws<DcUnavailableException>(() =>
            connection.Session.Search(new("", "(objectClass=*)", SearchScope.Base, ["objectGUID"]))).Code);
        Assert.Equal("dc_session_lost", Assert.Throws<DcUnavailableException>(() =>
            connection.Session.Write(new ModifyRequest())).Code);
        Assert.Equal(reads, connection.Searches);
        Assert.Equal(writes, connection.Writes);
    }

    private static void WaitForRelease(ManualResetEventSlim release)
    {
        if (!release.Wait(TimeSpan.FromSeconds(20))) throw new TimeoutException("Isolated synchronization timeout.");
    }

    private sealed class NativeHarness : ILdapSessionFactory, IDisposable
    {
        public DcWorld World { get; } = new(new AgentOptions
        {
            DomainControllerFqdns = [DcWorld.PrimaryName, DcWorld.SecondaryName],
            ExpectedDomainGuid = DcWorld.DomainId,
            ManagedUserBaseDns = [DirectoryFixture.BaseDn],
            ConnectTimeoutSeconds = 1, LdapTimeoutSeconds = 1, CandidateBudgetSeconds = 5, ReadBudgetSeconds = 10
        });
        public ConcurrentQueue<NativeConnection> Connections { get; } = new();
        public Action<NativeConnection>? BeforeBind { get; set; }
        public Action<NativeConnection, LdapSearch>? BeforeSearch { get; set; }
        public Func<NativeConnection, DirectoryRequest, WriteOutcome>? OnWrite { get; set; }
        public DcSelector Selector { get; }
        public DirectoryGateway Gateway { get; }
        public OperationCoordinator Coordinator { get; }
        public NativeHarness()
        {
            Selector = new(World.Options, this, time: World.Clock);
            Gateway = new(World.Options, Selector, World.Proofs, World.Cursors);
            Coordinator = new(Gateway, World.Journal.Journal, World.Loggers.CreateLogger<OperationCoordinator>());
        }
        public ILdapSession Open(string domainController, ReadBudget budget)
        {
            var connection = new NativeConnection(this, World.Server.Dcs[domainController]);
            Connections.Enqueue(connection);
            connection.Session = NativeLdapSession.Open(World.Options, domainController, budget,
                World.Loggers.CreateLogger<NativeLdapSession>(), () => connection);
            return connection.Session;
        }
        public void Dispose()
        {
            Gateway.Dispose();
            foreach (var connection in Connections) connection.Session?.Dispose();
            foreach (var connection in Connections)
                if (!connection.Closed.Task.Wait(TimeSpan.FromSeconds(10)))
                    throw new TimeoutException("Isolated native connection did not retire.");
            Selector.Dispose();
            World.Dispose();
        }
    }

    private sealed class NativeConnection(NativeHarness harness, FakeDc dc) : INativeLdapConnection
    {
        private int active;
        private int disposed;
        public string Endpoint => dc.Data.Endpoint;
        public NativeLdapSession? Session { get; set; }
        public TaskCompletionSource Closed { get; } = new(TaskCreationOptions.RunContinuationsAsynchronously);
        public bool Disposed => Volatile.Read(ref disposed) != 0;
        public bool PrematureDisposal { get; private set; }
        public bool AccessAfterDisposal { get; private set; }
        public int Searches;
        public int Writes;
        public int DisposeCount;
        public void Bind() => Run(() =>
        {
            harness.BeforeBind?.Invoke(this);
            if (dc.Offline) throw new LdapException(81);
            return true;
        });
        public LdapPage Search(LdapSearch search, TimeSpan timeout) => Run(() =>
        {
            Interlocked.Increment(ref Searches);
            harness.BeforeSearch?.Invoke(this, search);
            if (dc.Offline) throw new LdapException(81);
            return dc.Data.Session.Search(search);
        });
        public WriteOutcome Write(DirectoryRequest request, TimeSpan timeout) => Run(() =>
        {
            Assert.Equal(TimeSpan.FromSeconds(harness.World.Options.LdapTimeoutSeconds), timeout);
            Interlocked.Increment(ref Writes);
            return harness.OnWrite?.Invoke(this, request) ?? WriteOutcome.Success;
        });
        private T Run<T>(Func<T> action)
        {
            if (Disposed)
            {
                AccessAfterDisposal = true;
                throw new ObjectDisposedException(nameof(NativeConnection));
            }
            Interlocked.Increment(ref active);
            try { return action(); }
            finally { Interlocked.Decrement(ref active); }
        }
        public void Dispose()
        {
            if (Volatile.Read(ref active) != 0) PrematureDisposal = true;
            Interlocked.Increment(ref DisposeCount);
            Interlocked.Exchange(ref disposed, 1);
            Closed.TrySetResult();
        }
    }
}
