using System.DirectoryServices.Protocols;
using Mountain.DirectoryAgent;
using Xunit;

namespace DirectoryAgent.Tests;

public sealed class FailoverConcurrencyTests
{
    [Fact]
    public async Task LongReadDoesNotHoldTheGlobalSelectionLock()
    {
        using var world = new DcWorld();
        using var entered = new ManualResetEventSlim();
        using var release = new ManualResetEventSlim();
        world.Primary.BeforeRead = request =>
        {
            if (request.BaseDn == LdapNames.GuidBinding(world.User) && request.Attributes.Contains("customAttribute"))
            {
                entered.Set();
                if (!release.Wait(TimeSpan.FromSeconds(10))) throw new TimeoutException("Isolated synchronization timeout.");
            }
            return null;
        };
        var read = Task.Run(() => world.Gateway.Get(world.User));
        try
        {
            Assert.True(entered.Wait(TimeSpan.FromSeconds(10)));
            var status = await Task.Run(world.Gateway.CheckAvailable).WaitAsync(TimeSpan.FromSeconds(3));
            Assert.Equal(DcWorld.PrimaryName, status.ActiveDomainController);
        }
        finally { release.Set(); }
        Assert.Equal(DcWorld.PrimaryName, (await read).DomainController);
    }

    [Fact]
    public async Task ConcurrentSwitchRestartsWholeReadInsteadOfReturningAnOldDcProof()
    {
        using var world = new DcWorld();
        using var entered = new ManualResetEventSlim();
        using var release = new ManualResetEventSlim();
        world.Primary.BeforeRead = request =>
        {
            if (request.BaseDn == LdapNames.GuidBinding(world.User) && request.Attributes.Contains("customAttribute"))
            {
                entered.Set();
                if (!release.Wait(TimeSpan.FromSeconds(10))) throw new TimeoutException("Isolated synchronization timeout.");
            }
            return null;
        };
        var read = Task.Run(() => world.Gateway.Get(world.User));
        try
        {
            Assert.True(entered.Wait(TimeSpan.FromSeconds(10)));
            world.Primary.Offline = true;
            Assert.Equal(DcWorld.SecondaryName, world.Gateway.CheckAvailable().ActiveDomainController);
        }
        finally { release.Set(); }
        var result = await read;
        Assert.Equal(DcWorld.SecondaryName, result.DomainController);
        Assert.Equal("Secondary", result.DisplayName);
        Assert.Equal(DcWorld.SecondaryName, world.Proofs.Verify(result.Version, world.User).Fqdn);
    }

    [Fact]
    public async Task SelectionTransitionCannotInterleaveWithAnAdmittedWrite()
    {
        using var world = new DcWorld();
        using var submitted = new ManualResetEventSlim();
        using var release = new ManualResetEventSlim();
        using var secondaryValidated = new ManualResetEventSlim();
        var request = world.Change(world.Gateway.Get(world.User).Version);
        world.Primary.OnWrite = _ =>
        {
            submitted.Set();
            if (!release.Wait(TimeSpan.FromSeconds(10))) throw new TimeoutException("Isolated synchronization timeout.");
            return WriteOutcome.Success;
        };
        world.Secondary.BeforeRead = read =>
        {
            if (read.BaseDn == DirectoryFixture.BaseDn && read.Scope == SearchScope.Base)
                secondaryValidated.Set();
            return null;
        };
        var writing = Task.Run(() => world.Coordinator.Execute(world.Actor, world.User, request));
        Task<DirectoryStatus>? switching = null;
        try
        {
            Assert.True(submitted.Wait(TimeSpan.FromSeconds(10)));
            world.Primary.Offline = true;
            switching = Task.Run(world.Gateway.CheckAvailable);
            Assert.True(secondaryValidated.Wait(TimeSpan.FromSeconds(10)));
            await Task.Delay(100);
            Assert.False(switching.IsCompleted);
            Assert.Equal(DcWorld.PrimaryName, world.Selector.Current!.Identity.Fqdn);
        }
        finally { release.Set(); }
        var result = await writing;
        Assert.Equal("succeeded", result.Status);
        Assert.Equal(DcWorld.PrimaryName, result.DomainController);
        Assert.Equal(DcWorld.SecondaryName, (await switching!).ActiveDomainController);
        Assert.Equal(1, world.Primary.Writes);
        Assert.Equal(0, world.Secondary.Writes);
    }

    [Fact]
    public async Task SubmissionGateTimeoutDoesNotQuarantineAValidatedHealthyFallback()
    {
        using var world = new DcWorld();
        using var submitted = new ManualResetEventSlim();
        using var release = new ManualResetEventSlim();
        var request = world.Change(world.Gateway.Get(world.User).Version);
        world.Primary.OnWrite = _ =>
        {
            submitted.Set();
            if (!release.Wait(TimeSpan.FromSeconds(10))) throw new TimeoutException("Isolated synchronization timeout.");
            return WriteOutcome.Success;
        };
        var writing = Task.Run(() => world.Coordinator.Execute(world.Actor, world.User, request));
        try
        {
            Assert.True(submitted.Wait(TimeSpan.FromSeconds(10)));
            world.Primary.Offline = true;
            var error = Assert.Throws<AgentException>(() => world.Selector.Read(
                lease => world.Selector.Status(lease.Selection),
                new ReadBudget(TimeSpan.FromMilliseconds(150), world.Clock)));
            Assert.Equal("failover_budget_exceeded", error.Code);
            Assert.Equal(DcWorld.PrimaryName, world.Selector.Current!.Identity.Fqdn);
            Assert.Equal(1, world.Secondary.Opens);
            Assert.All(world.Secondary.Connections, connection => Assert.True(connection.Disposed));
        }
        finally { release.Set(); }
        Assert.Equal("succeeded", (await writing).Status);
        Assert.Equal(DcWorld.SecondaryName, world.Gateway.CheckAvailable().ActiveDomainController);
        Assert.Equal(2, world.Secondary.Opens);
        Assert.Equal(1, world.Primary.Writes);
        Assert.Equal(0, world.Secondary.Writes);
    }

    [Fact]
    public void MidSearchLossSelectsFallbackButRequiresCursorFreeRestart()
    {
        using var world = new DcWorld();
        world.Primary.Paged = true;
        world.Secondary.Paged = true;
        var first = world.Gateway.Search("", 1, null);
        Assert.Equal("Primary", Assert.Single(first.Items).DisplayName);
        world.Primary.Offline = true;
        Assert.Equal("dc_changed", Assert.Throws<AgentException>(() =>
            world.Gateway.Search("", 1, first.NextCursor)).Code);
        Assert.Equal(DcWorld.SecondaryName, world.Selector.Current!.Identity.Fqdn);
        Assert.All(world.Primary.Connections, connection => Assert.True(connection.Disposed));
        var fresh = world.Gateway.Search("", 1, null);
        Assert.Equal("Secondary", Assert.Single(fresh.Items).DisplayName);
        var final = world.Gateway.Search("", 1, fresh.NextCursor);
        Assert.Equal("Secondary", Assert.Single(final.Items).DisplayName);
        Assert.Null(final.NextCursor);
    }

    [Fact]
    public void SelectionChangeInvalidatesCachedReplayBeforeReturningOldDcRows()
    {
        using var world = new DcWorld();
        world.Primary.Paged = true;
        var first = world.Gateway.Search("", 1, null);
        _ = world.Gateway.Search("", 1, first.NextCursor);
        world.Primary.Offline = true;
        _ = world.Gateway.CheckAvailable();
        var secondaryOpens = world.Secondary.Opens;
        Assert.Equal("cursor_expired", Assert.Throws<AgentException>(() =>
            world.Gateway.Search("", 1, first.NextCursor)).Code);
        Assert.Equal(secondaryOpens, world.Secondary.Opens);
    }

    [Fact]
    public void FirstPageCanRestartOnAnotherDcWithoutTransferringItsCookie()
    {
        using var world = new DcWorld();
        world.Primary.BeforeRead = request =>
        {
            if (request.Scope == SearchScope.Subtree && request.PageSize is not null) throw new LdapException(81);
            return null;
        };
        world.Secondary.Paged = true;
        var first = world.Gateway.Search("", 1, null);
        Assert.Equal("Secondary", Assert.Single(first.Items).DisplayName);
        var final = world.Gateway.Search("", 1, first.NextCursor);
        Assert.Null(final.NextCursor);
        Assert.All(world.Primary.Connections, connection => Assert.True(connection.Disposed));
    }

    [Fact]
    public void ReturningToSameDcDoesNotRestoreOldPagingEpoch()
    {
        using var world = new DcWorld();
        world.Primary.Paged = true;
        var first = world.Gateway.Search("", 1, null);
        world.Primary.Offline = true;
        _ = world.Gateway.CheckAvailable();
        world.Primary.Offline = false;
        world.Secondary.Offline = true;
        world.Clock.Now = world.Clock.Now.AddSeconds(world.Options.CandidateCooldownSeconds + 1);
        Assert.Equal(DcWorld.PrimaryName, world.Gateway.CheckAvailable().ActiveDomainController);
        Assert.Equal("cursor_expired", Assert.Throws<AgentException>(() =>
            world.Gateway.Search("", 1, first.NextCursor)).Code);
    }

    [Fact]
    public void SwitchingDcReleasesAbandonedPagingCapacityImmediately()
    {
        using var world = new DcWorld();
        world.Primary.Paged = true;
        for (var i = 0; i < UserSearchStore.MaximumSearches; i++)
            _ = world.Gateway.Search(i.ToString(), 1, null);
        world.Primary.Offline = true;
        Assert.Equal(DcWorld.SecondaryName, world.Gateway.CheckAvailable().ActiveDomainController);
        Assert.All(world.Primary.Connections, connection => Assert.True(connection.Disposed));
        Assert.Single(world.Gateway.Search("", 1, null).Items);
    }

    [Theory]
    [InlineData("ambiguous")]
    [InlineData("missing_pin")]
    [InlineData("empty_pin")]
    [InlineData("duplicate")]
    [InlineData("empty")]
    [InlineData("ip")]
    [InlineData("short")]
    [InlineData("too_many")]
    public void MultiDcConfigurationFailsClosed(string mode)
    {
        var names = mode switch
        {
            "duplicate" => new[] { DcWorld.PrimaryName, DcWorld.PrimaryName.ToUpperInvariant() },
            "empty" => [],
            "ip" => ["10.0.0.1"],
            "short" => ["DC01"],
            "too_many" => Enumerable.Range(1, 9).Select(i => $"dc{i}.example.invalid").ToArray(),
            _ => [DcWorld.PrimaryName, DcWorld.SecondaryName]
        };
        var options = new AgentOptions
        {
            DomainControllerFqdns = names,
            DomainControllerFqdn = mode == "ambiguous" ? DcWorld.PrimaryName : "",
            ExpectedDomainGuid = mode == "missing_pin" ? null : mode == "empty_pin" ? Guid.Empty : DcWorld.DomainId,
            ManagedUserBaseDns = [DirectoryFixture.BaseDn]
        };
        Assert.Throws<InvalidOperationException>(options.ValidateDirectory);
    }

    [Fact]
    public void LegacySingleDcStillRequiresASignedCurrentProof()
    {
        using var legacy = new DirectoryFixture();
        var detail = legacy.Gateway.Get(legacy.User);
        Assert.StartsWith("dv1.", detail.Version);
        var status = legacy.Gateway.CheckAvailable();
        Assert.False(status.FailoverEnabled);
        Assert.False(status.Degraded);
        Assert.Equal(legacy.Endpoint, status.ActiveDomainController);
        Assert.Equal(422, Assert.Throws<AgentException>(() =>
            legacy.Gateway.Prepare(legacy.User, JournalTests.Password(version: "123"))).Status);
        using var prepared = legacy.Gateway.Prepare(legacy.User, JournalTests.Password(version: detail.Version));
        Assert.Equal("succeeded", prepared.Submit().Status);
    }

    [Fact]
    public void CallerDeadlineReturnsWithoutPretendingToCancelNativeWork()
    {
        var underlying = new TaskCompletionSource<int>(TaskCreationOptions.RunContinuationsAsynchronously);
        Assert.Throws<TimeoutException>(() => NativeCallDeadline.Wait(underlying.Task, TimeSpan.FromMilliseconds(25)));
        Assert.False(underlying.Task.IsCompleted);
        underlying.SetResult(42);
        Assert.Equal(42, NativeCallDeadline.Wait(underlying.Task, TimeSpan.FromSeconds(1)));
    }

    [Fact]
    public void LegacyLdapTimeoutIsAcceptedButReadBudgetStillClampsEachCall()
    {
        var options = new AgentOptions
        {
            DomainControllerFqdn = DcWorld.PrimaryName,
            ManagedUserBaseDns = [DirectoryFixture.BaseDn], LdapTimeoutSeconds = 30
        };
        options.ValidateDirectory();
        var budget = new ReadBudget(TimeSpan.FromSeconds(options.CandidateBudgetSeconds));
        Assert.InRange(budget.Timeout(options.LdapTimeoutSeconds).TotalSeconds, 0.001, options.CandidateBudgetSeconds);
    }
}
