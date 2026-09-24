using System.Net;
using System.Security.AccessControl;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using Microsoft.Data.Sqlite;
using Microsoft.Extensions.Logging.Abstractions;
using Mountain.DirectoryAgent;
using Xunit;

namespace DirectoryAgent.Tests;

public sealed class SubmissionBindingTests
{
    private static readonly string[] Families = ["attributes", "sd", "rename", "password", "password_change"];
    public static IEnumerable<object[]> FamilyCases => Families.Select(f => new object[] { f });
    public static IEnumerable<object[]> HistoricalCases =>
        from family in Families from legacy in new[] { false, true } select new object[] { family, legacy };
    public static IEnumerable<object[]> InvalidCases =>
        from family in Families
        from value in new string?[]
        {
            null, "missing", "", "00000000-0000-0000-0000-000000000000",
            "11111111-1111-1111-8111-111111111111", "11111111-1111-7111-8111-111111111111",
            "11111111-1111-4111-0111-111111111111", "11111111-1111-4111-c111-111111111111", "not-a-uuid"
        }
        select new object[] { family, value! };
    public static IEnumerable<object[]> OutcomeCases =>
        from family in Families from status in new[] { "succeeded", "failed", "unknown", "not_submitted" }
        select new object[] { family, status };

    private static Mutation Request(string family, Guid id, Guid binding, Guid actor, string marker = "original")
    {
        const string secret = "-synthetic-never-send-to-ad";
        return family switch
        {
            "attributes" or "sd" => new UpdateAttributes
            {
                OperationId = id, SubmissionId = binding, ExpectedVersion = TestProofs.Sample, Confirmed = true,
                Changes = [new()
                {
                    Name = family == "sd" ? "nTSecurityDescriptor" : "description",
                    Values = [family == "sd" ? Descriptor(marker != "original") : marker],
                    SecurityDescriptorFlags = family == "sd" ? 4 : null
                }],
                ApprovalContext = family == "sd" ? new() { RequestId = id, RequesterId = actor, ApproverId = actor } : null
            },
            "rename" => new RenameUser
            {
                OperationId = id, SubmissionId = binding, ExpectedVersion = TestProofs.Sample, Confirmed = true,
                NewName = marker
            },
            "password" => JournalTests.Password(id, marker + secret, submissionId: binding),
            "password_change" => new ChangePassword
            {
                OperationId = id, SubmissionId = binding, ExpectedVersion = TestProofs.Sample, Confirmed = true,
                SubjectSid = "S-1-5-21-1-2-3-1001", CurrentPassword = "old-" + marker + secret, NewPassword = marker + secret
            },
            _ => throw new ArgumentException(nameof(family))
        };
    }
    private static string Descriptor(bool changed)
    {
        var descriptor = new RawSecurityDescriptor(changed ? "D:(A;;RP;;;WD)" : "D:(A;;CR;;;WD)");
        var bytes = new byte[descriptor.BinaryLength];
        descriptor.GetBinaryForm(bytes, 0);
        return Convert.ToBase64String(bytes);
    }
    private static OperationCoordinator Coordinator(IDirectoryGateway gateway, IOperationJournal journal) =>
        new(gateway, journal, NullLogger<OperationCoordinator>.Instance);
    private static string Route(string family, Guid user) => $"/v1/users/{user}/" + (family switch
    {
        "sd" or "attributes" => "attributes", "password_change" => "password/change", _ => family
    });
    private static StringContent Body(Mutation request) =>
        new(JsonSerializer.Serialize(request, request.GetType(), Contract.Json), Encoding.UTF8, "application/json");
    private static byte[] StoredDigest(JournalFixture fixture, Guid id)
    {
        using var connection = new SqliteConnection("Data Source=" + fixture.DatabasePath + ";Pooling=False");
        connection.Open();
        using var command = connection.CreateCommand();
        command.CommandText = "SELECT request_hmac FROM operations WHERE operation_id=$id;";
        command.Parameters.AddWithValue("$id", id.ToString("D"));
        return (byte[])command.ExecuteScalar()!;
    }

    [Theory]
    [MemberData(nameof(HistoricalCases))]
    public async Task OldSuccessNeverCarriesNewReservationBindingEvenWhenConflictResponseIsLost(string family, bool legacy)
    {
        await using var api = await ApiFixture.Create();
        var actor = Guid.Parse(api.Client.DefaultRequestHeaders.GetValues("X-Mountain-Actor-Id").Single());
        var user = Guid.NewGuid(); var id = Guid.NewGuid();
        var old = Request(family, id, legacy ? Guid.Empty : Guid.NewGuid(), actor);
        if (legacy)
            api.Journal.SeedLegacy(actor, user, old, api.Journal.Journal.Digest(actor, user, old));
        else
            await Coordinator(api.Directory, api.Journal.Journal).Execute(actor, user, old);
        var digest = StoredDigest(api.Journal, id);
        var before = AgentApi.ResponseJson.Serialize(api.Journal.Journal.Get(id));
        var prepares = api.Directory.Prepares; var writes = api.Directory.Writes;
        var fresh = Request(family, id, Guid.NewGuid(), actor, "new-generated-different");
        using (var body = Body(fresh))
        using (var conflict = await api.Client.PostAsync(Route(family, user), body))
        {
            Assert.Equal(HttpStatusCode.Conflict, conflict.StatusCode);
            using var error = JsonDocument.Parse(await conflict.Content.ReadAsStringAsync());
            Assert.Equal("operation_id_conflict", error.RootElement.GetProperty("error").GetProperty("code").GetString());
        }
        // Simulate the caller losing that conflict response: only the original-ID GET remains.
        using var response = await api.Client.GetAsync($"/v1/operations/{id}");
        var text = await response.Content.ReadAsStringAsync();
        var historical = JsonSerializer.Deserialize<Operation>(text, Contract.Json)!;
        Assert.Equal("succeeded", historical.Status);
        Assert.Equal(id, historical.OperationId);
        Assert.Equal(actor, historical.ActorId);
        Assert.Equal(user, historical.UserId);
        Assert.Equal(fresh.Action, historical.Action);
        Assert.NotEqual(fresh.SubmissionId, historical.SubmissionId);
        Assert.Equal(legacy ? (Guid?)null : old.SubmissionId, historical.SubmissionId);
        Assert.DoesNotContain("new-generated-different", text);
        Assert.Equal(digest, StoredDigest(api.Journal, id));
        Assert.Equal(before, AgentApi.ResponseJson.Serialize(api.Journal.Journal.Get(id)));
        Assert.Equal(prepares, api.Directory.Prepares);
        Assert.Equal(writes, api.Directory.Writes);
        Assert.Single(api.Journal.Journal.List(null, 100, null).Items);
        var recovered = new SqliteOperationJournal(api.Journal.DatabasePath, api.Journal.Key, api.Journal.Cursors);
        Assert.NotEqual(fresh.SubmissionId, recovered.Get(id).SubmissionId);
    }

    [Theory]
    [MemberData(nameof(FamilyCases))]
    public async Task LostSuccessfulResponseSurvivesRestartAndExactDuplicateCannotReplay(string family)
    {
        using var fixture = new JournalFixture();
        var gateway = new FakeGateway();
        var actor = Guid.NewGuid(); var user = Guid.NewGuid();
        var request = Request(family, Guid.NewGuid(), Guid.NewGuid(), actor);
        var result = await Coordinator(gateway, fixture.Journal).Execute(actor, user, request);
        Assert.Equal(request.SubmissionId, result.SubmissionId);
        var recovered = new SqliteOperationJournal(fixture.DatabasePath, fixture.Key, fixture.Cursors);
        var noDirectory = new FakeGateway { PrepareFailure = new InvalidOperationException("Replay must not access LDAP.") };
        var read = recovered.Get(request.OperationId);
        Assert.Equal(request.SubmissionId, read.SubmissionId);
        Assert.Equal("succeeded", read.Status);
        var duplicate = await Coordinator(noDirectory, recovered).Execute(actor, user, request);
        Assert.Equal(AgentApi.ResponseJson.Serialize(read), AgentApi.ResponseJson.Serialize(duplicate));
        Assert.Equal(0, noDirectory.Prepares);
        Assert.Equal(1, gateway.Writes);
        Assert.Equal(request.SubmissionId, Assert.Single(recovered.List(null, 100, null).Items).SubmissionId);
    }

    [Theory]
    [MemberData(nameof(FamilyCases))]
    public async Task BindingAndPayloadAreImmutableAndCrossIdBindingCollisionCannotInsertOrSubmit(string family)
    {
        using var fixture = new JournalFixture();
        var gateway = new FakeGateway();
        var coordinator = Coordinator(gateway, fixture.Journal);
        var actor = Guid.NewGuid(); var user = Guid.NewGuid(); var id = Guid.NewGuid(); var binding = Guid.NewGuid();
        var request = Request(family, id, binding, actor);
        await coordinator.Execute(actor, user, request);
        foreach (var conflicting in new[]
        {
            Request(family, id, binding, actor, "changed-payload"),
            Request(family, id, Guid.NewGuid(), actor)
        })
            Assert.Equal("operation_id_conflict", (await Assert.ThrowsAsync<AgentException>(() =>
                coordinator.Execute(actor, user, conflicting))).Code);
        var anotherId = Request(family, Guid.NewGuid(), binding, actor);
        Assert.Equal("submission_id_conflict", (await Assert.ThrowsAsync<AgentException>(() =>
            coordinator.Execute(actor, user, anotherId))).Code);
        Assert.Equal(404, Assert.Throws<AgentException>(() => fixture.Journal.Get(anotherId.OperationId)).Status);
        Assert.Equal(1, gateway.Writes);
        Assert.Single(fixture.Journal.List(null, 100, null).Items);
    }

    [Theory]
    [MemberData(nameof(InvalidCases))]
    public async Task EveryMutationRouteRequiresBackendUuidV4BeforeAnyPrepareOrJournal(string family, string? value)
    {
        await using var api = await ApiFixture.Create();
        var actor = Guid.Parse(api.Client.DefaultRequestHeaders.GetValues("X-Mountain-Actor-Id").Single());
        var request = Request(family, Guid.NewGuid(), Guid.NewGuid(), actor);
        var json = JsonSerializer.SerializeToNode(request, request.GetType(), Contract.Json)!.AsObject();
        if (value == "missing") json.Remove("submission_id");
        else json["submission_id"] = value;
        using var body = new StringContent(json.ToJsonString(), Encoding.UTF8, "application/json");
        using var response = await api.Client.PostAsync(Route(family, Guid.NewGuid()), body);
        Assert.Equal(HttpStatusCode.UnprocessableEntity, response.StatusCode);
        Assert.Contains("\"invalid_request\"", await response.Content.ReadAsStringAsync());
        Assert.Equal(0, api.Directory.Prepares);
        Assert.Empty(api.Journal.Journal.List(null, 100, null).Items);
    }

    [Theory]
    [MemberData(nameof(OutcomeCases))]
    public async Task ImmediateAndGetReceiptsBindSucceededFailedUnknownAndNotSubmittedOutcomes(string family, string status)
    {
        await using var api = await ApiFixture.Create();
        var actor = Guid.Parse(api.Client.DefaultRequestHeaders.GetValues("X-Mountain-Actor-Id").Single());
        var user = Guid.NewGuid();
        var request = Request(family, Guid.NewGuid(), Guid.NewGuid(), actor);
        api.Directory.Outcome = status switch
        {
            "succeeded" => WriteOutcome.Success, "failed" => WriteOutcome.Rejected,
            "not_submitted" => WriteOutcome.NotSubmitted, _ => WriteOutcome.Unknown
        };
        using var body = Body(request);
        using var response = await api.Client.PostAsync(Route(family, user), body);
        Assert.Equal(HttpStatusCode.OK, response.StatusCode);
        var returned = JsonSerializer.Deserialize<Operation>(await response.Content.ReadAsStringAsync(), Contract.Json)!;
        Assert.Equal(api.Directory.Outcome.Status, returned.Status);
        Assert.Equal(request.SubmissionId, returned.SubmissionId);
        Assert.Equal(actor, returned.ActorId);
        Assert.Equal(user, returned.UserId);
        using var get = await api.Client.GetAsync($"/v1/operations/{request.OperationId}");
        var read = JsonSerializer.Deserialize<Operation>(await get.Content.ReadAsStringAsync(), Contract.Json)!;
        Assert.Equal(request.SubmissionId, read.SubmissionId);
        Assert.Equal(returned.Status, read.Status);
        Assert.Equal(1, api.Directory.Writes);
    }

    [Theory]
    [MemberData(nameof(FamilyCases))]
    public async Task NativeExceptionAndPostSubmitJournalFailureKeepBindingAndNeverReplay(string family)
    {
        foreach (var failJournal in new[] { false, true })
        {
            using var fixture = new JournalFixture();
            var gateway = new FakeGateway
            {
                SubmissionFailure = failJournal ? null : new TimeoutException("private-provider-text")
            };
            var journal = new FailingJournal(fixture.Journal) { FailComplete = failJournal };
            var actor = Guid.NewGuid(); var user = Guid.NewGuid();
            var request = Request(family, Guid.NewGuid(), Guid.NewGuid(), actor);
            var result = await Coordinator(gateway, journal).Execute(actor, user, request);
            Assert.Equal("unknown", result.Status);
            Assert.Equal(request.SubmissionId, result.SubmissionId);
            var recovered = new SqliteOperationJournal(fixture.DatabasePath, fixture.Key, fixture.Cursors);
            var duplicate = await Coordinator(gateway, recovered).Execute(actor, user, request);
            Assert.Equal("unknown", duplicate.Status);
            Assert.Equal(request.SubmissionId, duplicate.SubmissionId);
            Assert.DoesNotContain("private-provider-text", JsonSerializer.Serialize(duplicate, Contract.Json));
            Assert.Equal(1, gateway.Writes);
        }
    }

    [Fact]
    public async Task BindingUniqueIndexSerializesDifferentIdAndTargetRaces()
    {
        using var fixture = new JournalFixture();
        var gateway = new FakeGateway();
        var actor = Guid.NewGuid(); var binding = Guid.NewGuid();
        var errors = await Task.WhenAll(Enumerable.Range(0, 8).Select(_ => Task.Run(async () =>
        {
            try
            {
                await Coordinator(gateway, fixture.Journal).Execute(actor, Guid.NewGuid(),
                    Request("password", Guid.NewGuid(), binding, actor));
                return (string?)null;
            }
            catch (AgentException error) { return error.Code; }
        })));
        Assert.Single(errors, e => e is null);
        Assert.Equal(7, errors.Count(e => e == "submission_id_conflict"));
        Assert.Equal(1, gateway.Writes);
        Assert.Single(fixture.Journal.List(null, 100, null).Items);
    }

    [Fact]
    public void CompetingOperationAndBindingConflictsPreserveOriginalOperationIdDecision()
    {
        using var fixture = new JournalFixture();
        var actor = Guid.NewGuid(); var user = Guid.NewGuid();
        var first = JournalTests.Password(); var other = JournalTests.Password();
        fixture.Journal.Begin(actor, user, first, fixture.Journal.Digest(actor, user, first));
        fixture.Journal.Begin(actor, user, other, fixture.Journal.Digest(actor, user, other));
        var conflicting = JournalTests.Password(first.OperationId, submissionId: other.SubmissionId);
        Assert.Equal("operation_id_conflict", Assert.Throws<AgentException>(() =>
            fixture.Journal.Begin(actor, user, conflicting, fixture.Journal.Digest(actor, user, conflicting))).Code);
        Assert.Equal(first.SubmissionId, fixture.Journal.Get(first.OperationId).SubmissionId);
        Assert.Equal(other.SubmissionId, fixture.Journal.Get(other.OperationId).SubmissionId);
        Assert.Equal(2, fixture.Journal.List(null, 100, null).Items.Count);
    }

    [Fact]
    public void AdditiveMigrationPreservesAllLegacyDigestsOutcomesAndKeyWithoutInventingBindings()
    {
        using var fixture = new JournalFixture();
        var actor = Guid.NewGuid(); var user = Guid.NewGuid();
        var key = fixture.Key.ToArray();
        var requests = Families.Select(f => Request(f, Guid.NewGuid(), Guid.Empty, actor)).ToArray();
        var digests = requests.ToDictionary(r => r.OperationId, r => fixture.Journal.Digest(actor, user, r));
        foreach (var request in requests) fixture.SeedLegacy(actor, user, request, digests[request.OperationId]);
        var pending = Request("password", Guid.NewGuid(), Guid.Empty, actor);
        fixture.SeedLegacy(actor, user, pending, fixture.Journal.Digest(actor, user, pending), "pending");
        using (var connection = new SqliteConnection("Data Source=" + fixture.DatabasePath + ";Pooling=False"))
        {
            connection.Open();
            using var command = connection.CreateCommand();
            command.CommandText = "DROP INDEX operations_submission_id; ALTER TABLE operations DROP COLUMN submission_id;";
            command.ExecuteNonQuery();
        }
        var recovered = new SqliteOperationJournal(fixture.DatabasePath, fixture.Key, fixture.Cursors);
        foreach (var request in requests)
        {
            var read = recovered.FindMatching(request.OperationId, digests[request.OperationId])!;
            Assert.Equal("succeeded", read.Status);
            Assert.Null(read.SubmissionId);
            Assert.Equal(digests[request.OperationId], StoredDigest(fixture, request.OperationId));
            Assert.DoesNotContain("submission_id", JsonSerializer.Serialize(read, Contract.Json));
        }
        Assert.Equal("unknown", recovered.Get(pending.OperationId).Status);
        Assert.Null(recovered.Get(pending.OperationId).SubmissionId);
        Assert.Equal(6, recovered.List(null, 100, null).Items.Count);
        Assert.Equal(key, fixture.Key);
        Assert.Throws<AgentException>(() => recovered.Begin(actor, user, pending, recovered.Digest(actor, user, pending)));
        var bound = Request("password", Guid.NewGuid(), Guid.NewGuid(), actor);
        Assert.Equal(bound.SubmissionId, recovered.Begin(actor, user, bound, recovered.Digest(actor, user, bound)).Operation.SubmissionId);
    }

    [Fact]
    public void V3DigestIsDomainSeparatedAndReceiptDoesNotExposePasswordDerivedValues()
    {
        using var fixture = new JournalFixture();
        var actor = Guid.NewGuid(); var user = Guid.NewGuid(); var id = Guid.NewGuid();
        var legacy = JournalTests.Password(id, submissionId: Guid.Empty);
        var bound = JournalTests.Password(id);
        var another = JournalTests.Password(id);
        var legacyDigest = fixture.Journal.Digest(actor, user, legacy);
        var digest = fixture.Journal.Digest(actor, user, bound);
        Assert.NotEqual(legacyDigest, digest);
        Assert.NotEqual(digest, fixture.Journal.Digest(actor, user, another));
        Assert.NotEqual(SHA256.HashData(Encoding.UTF8.GetBytes(bound.NewPassword)), digest);
        var begun = fixture.Journal.Begin(actor, user, bound, digest).Operation;
        Assert.Throws<AgentException>(() => fixture.Journal.Complete(begun with { SubmissionId = Guid.NewGuid() }, WriteOutcome.Success));
        var result = fixture.Journal.Complete(begun with { ActorId = Guid.NewGuid(), Action = "rename" }, WriteOutcome.Success);
        Assert.Equal(actor, result.ActorId);
        Assert.Equal(bound.Action, result.Action);
        Assert.Equal(bound.SubmissionId, result.SubmissionId);
        var json = JsonSerializer.Serialize(result, Contract.Json);
        Assert.DoesNotContain(bound.NewPassword, json);
        Assert.DoesNotContain("hmac", json);
        Assert.DoesNotContain("expected_version", json);
        foreach (var file in Directory.EnumerateFiles(fixture.DirectoryPath))
            Assert.DoesNotContain(bound.NewPassword, Encoding.Latin1.GetString(File.ReadAllBytes(file)));
    }
}
