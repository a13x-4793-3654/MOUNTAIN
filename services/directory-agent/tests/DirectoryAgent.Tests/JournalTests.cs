using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using Microsoft.Data.Sqlite;
using Microsoft.Extensions.Logging.Abstractions;
using Mountain.DirectoryAgent;
using Xunit;

namespace DirectoryAgent.Tests;

public sealed class JournalTests
{
    internal static ResetPassword Password(Guid? id = null, string value = "isolated-fake-password-never-send-to-ad",
        string? version = null, Guid? submissionId = null) => new()
    { OperationId = id ?? Guid.NewGuid(), SubmissionId = submissionId ?? Guid.NewGuid(),
        ExpectedVersion = version ?? TestProofs.Sample, Confirmed = true, NewPassword = value };
    [Fact]
    public async Task MatchingRetryReturnsPreviousOutcomeWithoutAnotherLdapWrite()
    {
        using var fixture = new JournalFixture();
        var directory = new FakeGateway();
        var coordinator = new OperationCoordinator(directory, fixture.Journal, NullLogger<OperationCoordinator>.Instance);
        var actor = Guid.NewGuid(); var user = Guid.NewGuid(); var request = Password();
        var first = await coordinator.Execute(actor, user, request);
        var second = await coordinator.Execute(actor, user, request);
        Assert.Equal("succeeded", first.Status);
        Assert.Equal(first.OperationId, second.OperationId);
        Assert.Equal(first.Status, second.Status);
        Assert.Equal(1, directory.Writes);
        Assert.Equal(1, directory.Prepares);
    }
    [Fact]
    public async Task OperationIdCannotBeReusedWithDifferentPayloadActorOrTarget()
    {
        using var fixture = new JournalFixture();
        var directory = new FakeGateway();
        var coordinator = new OperationCoordinator(directory, fixture.Journal, NullLogger<OperationCoordinator>.Instance);
        var actor = Guid.NewGuid(); var user = Guid.NewGuid(); var request = Password();
        await coordinator.Execute(actor, user, request);
        Assert.Equal(409, (await Assert.ThrowsAsync<AgentException>(() =>
            coordinator.Execute(actor, user, Password(request.OperationId, "different-fake-value")))).Status);
        Assert.Equal(409, (await Assert.ThrowsAsync<AgentException>(() =>
            coordinator.Execute(Guid.NewGuid(), user, request))).Status);
        Assert.Equal(409, (await Assert.ThrowsAsync<AgentException>(() =>
            coordinator.Execute(actor, Guid.NewGuid(), request))).Status);
        Assert.Equal(1, directory.Writes);
    }
    [Fact]
    public async Task ConcurrentDuplicatesAreSerialized()
    {
        using var fixture = new JournalFixture();
        var directory = new FakeGateway();
        var coordinator = new OperationCoordinator(directory, fixture.Journal, NullLogger<OperationCoordinator>.Instance);
        var actor = Guid.NewGuid(); var user = Guid.NewGuid(); var request = Password();
        var results = await Task.WhenAll(Enumerable.Range(0, 8).Select(_ => Task.Run(() => coordinator.Execute(actor, user, request))));
        Assert.All(results, r => Assert.Equal("succeeded", r.Status));
        Assert.Equal(1, directory.Writes);
    }
    [Fact]
    public async Task StaleVersionAndJournalFailureCannotSubmitLdap()
    {
        using var fixture = new JournalFixture();
        var directory = new FakeGateway { PrepareFailure = AgentException.Conflict() };
        var coordinator = new OperationCoordinator(directory, fixture.Journal, NullLogger<OperationCoordinator>.Instance);
        var request = Password();
        Assert.Equal(409, (await Assert.ThrowsAsync<AgentException>(() => coordinator.Execute(Guid.NewGuid(), Guid.NewGuid(), request))).Status);
        Assert.Throws<AgentException>(() => fixture.Journal.Get(request.OperationId));
        directory.PrepareFailure = null;
        var failing = new FailingJournal(fixture.Journal) { FailBegin = true };
        coordinator = new(directory, failing, NullLogger<OperationCoordinator>.Instance);
        await Assert.ThrowsAsync<IOException>(() => coordinator.Execute(Guid.NewGuid(), Guid.NewGuid(), request));
        Assert.Equal(0, directory.Writes);
    }
    [Fact]
    public async Task CrashRecoveryIsUnknownAndNeverAutomaticallyRetries()
    {
        using var fixture = new JournalFixture();
        var actor = Guid.NewGuid(); var user = Guid.NewGuid(); var request = Password();
        fixture.Journal.Begin(actor, user, request, fixture.Journal.Digest(actor, user, request));
        var recovered = new SqliteOperationJournal(fixture.DatabasePath, fixture.Key, fixture.Cursors);
        Assert.Equal("unknown", recovered.Get(request.OperationId).Status);
        var directory = new FakeGateway();
        var coordinator = new OperationCoordinator(directory, recovered, NullLogger<OperationCoordinator>.Instance);
        Assert.Equal("unknown", (await coordinator.Execute(actor, user, request)).Status);
        Assert.Equal(0, directory.Writes);
    }
    [Theory]
    [InlineData("failed")]
    [InlineData("unknown")]
    public async Task DefinitiveFailureAndUncertainSubmissionAreJournaledWithoutReplay(string state)
    {
        using var fixture = new JournalFixture();
        var directory = new FakeGateway { Outcome = state == "failed" ? WriteOutcome.Rejected : WriteOutcome.Unknown };
        var coordinator = new OperationCoordinator(directory, fixture.Journal, NullLogger<OperationCoordinator>.Instance);
        var actor = Guid.NewGuid(); var user = Guid.NewGuid(); var request = Password();
        Assert.Equal(state, (await coordinator.Execute(actor, user, request)).Status);
        Assert.Equal(state, fixture.Journal.Get(request.OperationId).Status);
        Assert.Equal(state, (await coordinator.Execute(actor, user, request)).Status);
        Assert.Equal(1, directory.Writes);
    }
    [Fact]
    public async Task PostSubmissionPersistenceFailureReturnsUnknownAndPreservesIndeterminateRecord()
    {
        using var fixture = new JournalFixture();
        var directory = new FakeGateway();
        var faulty = new FailingJournal(fixture.Journal) { FailComplete = true };
        var coordinator = new OperationCoordinator(directory, faulty, NullLogger<OperationCoordinator>.Instance);
        var actor = Guid.NewGuid(); var user = Guid.NewGuid(); var request = Password();
        var response = await coordinator.Execute(actor, user, request);
        Assert.Equal("unknown", response.Status);
        Assert.Equal("unknown", fixture.Journal.Get(request.OperationId).Status);
        Assert.Equal("unknown", (await coordinator.Execute(actor, user, request)).Status);
        Assert.Equal(1, directory.Writes);
    }
    [Fact]
    public async Task UnexpectedSubmissionExceptionBecomesUnknownWithoutProviderText()
    {
        using var fixture = new JournalFixture();
        var directory = new FakeGateway { SubmissionFailure = new InvalidOperationException("sensitive-provider-body") };
        var coordinator = new OperationCoordinator(directory, fixture.Journal, NullLogger<OperationCoordinator>.Instance);
        var response = await coordinator.Execute(Guid.NewGuid(), Guid.NewGuid(), Password());
        Assert.Equal("unknown", response.Status);
        Assert.DoesNotContain("sensitive-provider-body", response.Message);
    }
    [Fact]
    public void JournalContainsOnlyRedactedMetadataAndKeyedDigest()
    {
        using var fixture = new JournalFixture();
        var actor = Guid.NewGuid(); var user = Guid.NewGuid(); var request = Password();
        var digest = fixture.Journal.Digest(actor, user, request);
        Assert.NotEqual(SHA256.HashData(Encoding.UTF8.GetBytes(request.NewPassword)), digest);
        fixture.Journal.Begin(actor, user, request, digest);
        foreach (var file in Directory.EnumerateFiles(fixture.DirectoryPath))
            Assert.DoesNotContain(request.NewPassword, Encoding.Latin1.GetString(File.ReadAllBytes(file)));
        Assert.Equal(["unicodePwd", "pwdLastSet"], fixture.Journal.Get(request.OperationId).AttributeNames);
    }
    [Fact]
    public void JournalPagingIsBoundedAndBoundToUserAndLimit()
    {
        using var fixture = new JournalFixture();
        var actor = Guid.NewGuid(); var user = Guid.NewGuid();
        for (var i = 0; i < 3; i++)
        {
            var request = Password();
            fixture.Journal.Begin(actor, user, request, fixture.Journal.Digest(actor, user, request));
        }
        var first = fixture.Journal.List(user, 2, null);
        Assert.Equal(2, first.Items.Count);
        Assert.NotNull(first.NextCursor);
        var next = fixture.Journal.List(user, 2, first.NextCursor);
        Assert.Single(next.Items);
        Assert.Null(next.NextCursor);
        Assert.Throws<AgentException>(() => fixture.Journal.List(Guid.NewGuid(), 2, first.NextCursor));
        Assert.Throws<AgentException>(() => fixture.Journal.List(user, 1, first.NextCursor));
    }
    [Fact]
    public void CursorsRequireAuthenticationContextAndUnexpiredTime()
    {
        var time = new TestTime();
        var protector = new CursorProtector(RandomNumberGenerator.GetBytes(32), time);
        var cursor = protector.Protect(new("users", "context", protector.Expiry, 1, "AA=="));
        Assert.Equal(1, protector.Unprotect(cursor, "users", "context").BaseIndex);
        Assert.Throws<AgentException>(() => protector.Unprotect("A" + cursor[1..], "users", "context"));
        Assert.Throws<AgentException>(() => protector.Unprotect(cursor, "users", "different"));
        Assert.Throws<AgentException>(() => protector.Unprotect(cursor, "operations", "context"));
        time.Now = time.Now.AddMinutes(16);
        Assert.Throws<AgentException>(() => protector.Unprotect(cursor, "users", "context"));
    }
}

public sealed class JournalFixture : IDisposable
{
    public string DirectoryPath { get; } = Path.Combine(Path.GetTempPath(), "mountain-directory-tests-" + Guid.NewGuid().ToString("N"));
    public string DatabasePath => Path.Combine(DirectoryPath, "operations.db");
    public byte[] Key { get; } = RandomNumberGenerator.GetBytes(32);
    public CursorProtector Cursors { get; }
    public SqliteOperationJournal Journal { get; }
    public JournalFixture()
    {
        Directory.CreateDirectory(DirectoryPath);
        Cursors = new(Key);
        Journal = new(DatabasePath, Key, Cursors);
    }
    public void SeedLegacy(Guid actor, Guid user, Mutation request, byte[] digest, string status = "succeeded")
    {
        using var connection = new SqliteConnection("Data Source=" + DatabasePath + ";Pooling=False");
        connection.Open();
        using var command = connection.CreateCommand();
        command.CommandText = """
            INSERT INTO operations(operation_id,user_id,actor_id,action,attribute_names,request_hmac,status,started_at,completed_at,message)
            VALUES($id,$user,$actor,$action,$names,$digest,$status,$time,$completed,'Historical operation');
            """;
        command.Parameters.AddWithValue("$id", request.OperationId.ToString("D"));
        command.Parameters.AddWithValue("$user", user.ToString("D"));
        command.Parameters.AddWithValue("$actor", actor.ToString("D"));
        command.Parameters.AddWithValue("$action", request.Action);
        command.Parameters.AddWithValue("$names", JsonSerializer.Serialize(
            request is ResetPassword ? new[] { "unicodePwd" } : request.AttributeNames, Contract.Json));
        command.Parameters.AddWithValue("$digest", digest);
        command.Parameters.AddWithValue("$status", status);
        command.Parameters.AddWithValue("$time", DateTimeOffset.UtcNow.ToString("O"));
        command.Parameters.AddWithValue("$completed", status == "pending" ? DBNull.Value : DateTimeOffset.UtcNow.ToString("O"));
        command.ExecuteNonQuery();
    }
    public void Dispose()
    {
        foreach (var file in Directory.EnumerateFiles(DirectoryPath)) File.Delete(file);
        Directory.Delete(DirectoryPath);
        CryptographicOperations.ZeroMemory(Key);
    }
}
public sealed class TestTime : TimeProvider
{
    public DateTimeOffset Now { get; set; } = DateTimeOffset.UtcNow;
    public override DateTimeOffset GetUtcNow() => Now;
    public override long GetTimestamp() => Now.UtcTicks;
    public override long TimestampFrequency => TimeSpan.TicksPerSecond;
}
public sealed class FakeGateway : IDirectoryGateway
{
    public int Writes;
    public int Prepares;
    public Exception? PrepareFailure { get; set; }
    public Exception? SubmissionFailure { get; set; }
    public Exception? ReadFailure { get; set; }
    public UserDetail? Detail { get; set; }
    public WriteOutcome Outcome { get; set; } = WriteOutcome.Success;
    public DirectoryStatus CheckAvailable()
    {
        if (ReadFailure is not null) throw ReadFailure;
        return new(true, true, "The directory connector is available.");
    }
    public UserPage Search(string query, int limit, string? cursor) => new([]);
    public UserDetail Get(Guid user) => Detail ?? new(user, "CN=Example,OU=People,DC=example,DC=invalid",
        "example", "Example", null, TestProofs.For(user), []);
    public UserDetail GetBySid(string sid) => Get(Detail?.Id ?? Guid.NewGuid());
    public AttributePreview Preview(Guid user, PreviewAttributes request) =>
        new(Get(user), request.Changes, new string('a', 64), request.Changes.Any(c => c.SecurityDescriptorFlags is not null));
    public IPreparedWrite Prepare(Guid user, Mutation request)
    {
        Interlocked.Increment(ref Prepares);
        if (PrepareFailure is not null) throw PrepareFailure;
        return new FakePrepared(this);
    }
    private sealed class FakePrepared(FakeGateway gateway) : IPreparedWrite
    {
        public string? DomainController => null;
        public WriteOutcome Submit()
        {
            Interlocked.Increment(ref gateway.Writes);
            if (gateway.SubmissionFailure is not null) throw gateway.SubmissionFailure;
            return gateway.Outcome;
        }
        public void Dispose() { }
    }
}
public sealed class FailingJournal(IOperationJournal inner) : IOperationJournal
{
    public bool FailBegin { get; set; }
    public bool FailComplete { get; set; }
    public byte[] Digest(Guid actor, Guid target, Mutation request) => inner.Digest(actor, target, request);
    public Operation? FindMatching(Guid id, byte[] digest) => inner.FindMatching(id, digest);
    public (Operation Operation, bool Created) Begin(Guid actor, Guid target, Mutation request, byte[] digest, string? domainController = null) =>
        FailBegin ? throw new IOException("test journal failure") : inner.Begin(actor, target, request, digest, domainController);
    public Operation Complete(Operation operation, WriteOutcome outcome) => FailComplete
        ? throw new IOException("test journal failure") : inner.Complete(operation, outcome);
    public Operation Get(Guid id) => inner.Get(id);
    public OperationPage List(Guid? user, int limit, string? cursor) => inner.List(user, limit, cursor);
}

public static class TestProofs
{
    private static readonly SnapshotProtector Signer = new(RandomNumberGenerator.GetBytes(32), new AgentOptions
    {
        DomainControllerFqdn = "dc.example.invalid", ManagedUserBaseDns = [DirectoryFixture.BaseDn]
    });
    private static readonly DcSelection Selection = new(
        new("dc.example.invalid", Guid.NewGuid(), Guid.NewGuid(), "DC=example,DC=invalid",
            "CN=Schema,CN=Configuration,DC=example,DC=invalid"), Guid.NewGuid(), Guid.NewGuid());
    public static string Sample { get; } = For(Guid.Parse("11111111-1111-4111-8111-111111111111"));
    public static string For(Guid user) => Signer.Sign(user, Selection, "123");
}
