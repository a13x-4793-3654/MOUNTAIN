using System.Net;
using System.Net.Security;
using System.Security.Cryptography;
using System.Security.Cryptography.X509Certificates;
using System.Text;
using System.Text.Json;
using Microsoft.AspNetCore.Builder;
using Microsoft.AspNetCore.Hosting;
using Microsoft.AspNetCore.TestHost;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Logging;
using Mountain.DirectoryAgent;
using Xunit;

namespace DirectoryAgent.Tests;

public sealed class AuthAndApiTests
{
    internal static X509Certificate2 Certificate(string? eku = "1.3.6.1.5.5.7.3.2", bool expired = false)
    {
        using var key = RSA.Create(2048);
        var request = new CertificateRequest("CN=isolated-directory-agent-test", key, HashAlgorithmName.SHA256,
            RSASignaturePadding.Pkcs1);
        request.CertificateExtensions.Add(new X509BasicConstraintsExtension(false, false, 0, true));
        request.CertificateExtensions.Add(new X509KeyUsageExtension(X509KeyUsageFlags.DigitalSignature, true));
        if (eku is not null)
            request.CertificateExtensions.Add(new X509EnhancedKeyUsageExtension(new OidCollection { new Oid(eku) }, true));
        return request.CreateSelfSigned(DateTimeOffset.UtcNow.AddDays(-3),
            DateTimeOffset.UtcNow.AddDays(expired ? -1 : 1));
    }
    private static X509Chain IsolatedTrustedChain(X509Certificate2 certificate)
    {
        var chain = new X509Chain();
        chain.ChainPolicy.TrustMode = X509ChainTrustMode.CustomRootTrust;
        chain.ChainPolicy.CustomTrustStore.Add(certificate);
        chain.ChainPolicy.DisableCertificateDownloads = true;
        return chain;
    }
    [Fact]
    public void MtlsRequiresChainTrustAllowlistedSha256AndClientAuthEku()
    {
        using var certificate = Certificate();
        using var chain = IsolatedTrustedChain(certificate);
        string[] allowed = [CertificateTrust.Fingerprint(certificate)];
        Assert.True(CertificateTrust.ValidateClient(certificate, chain, SslPolicyErrors.None, allowed));
        Assert.False(CertificateTrust.ValidateClient(certificate, chain, SslPolicyErrors.RemoteCertificateChainErrors, allowed));
        Assert.False(CertificateTrust.ValidateClient(certificate, chain, SslPolicyErrors.RemoteCertificateNameMismatch, allowed));
        Assert.False(CertificateTrust.ValidateClient(certificate, chain, SslPolicyErrors.None, [new string('A', 64)]));
        Assert.False(CertificateTrust.ValidateClient(null, chain, SslPolicyErrors.None, allowed));
        Assert.False(CertificateTrust.ValidateClient(certificate, null, SslPolicyErrors.None, allowed));
        using var untrusted = new X509Chain();
        untrusted.ChainPolicy.DisableCertificateDownloads = true;
        Assert.False(CertificateTrust.ValidateClient(certificate, untrusted, SslPolicyErrors.None, allowed));
    }
    [Theory]
    [InlineData(null)]
    [InlineData("1.3.6.1.5.5.7.3.1")]
    public void MissingOrWrongExplicitEkuIsRejected(string? eku)
    {
        using var certificate = Certificate(eku);
        using var chain = IsolatedTrustedChain(certificate);
        Assert.False(CertificateTrust.ValidateClient(certificate, chain, SslPolicyErrors.None, [CertificateTrust.Fingerprint(certificate)]));
    }
    [Fact]
    public void ExpiredCertificateAndUnboundActorsAreRejected()
    {
        using var certificate = Certificate();
        using var expired = Certificate(expired: true);
        using var chain = IsolatedTrustedChain(expired);
        Assert.False(CertificateTrust.ValidateClient(expired, chain, SslPolicyErrors.None, [CertificateTrust.Fingerprint(expired)]));
        string[] allowed = [CertificateTrust.Fingerprint(certificate)];
        var actor = Guid.NewGuid();
        Assert.Equal(actor, ActorAuthorization.RequireActor(true, certificate, allowed, [actor.ToString("D")]));
        Assert.Equal(401, Assert.Throws<AgentException>(() => ActorAuthorization.RequireActor(false, certificate, allowed, [actor.ToString()])).Status);
        Assert.Equal(401, Assert.Throws<AgentException>(() => ActorAuthorization.RequireActor(true, null, allowed, [actor.ToString()])).Status);
        Assert.Throws<AgentException>(() => ActorAuthorization.RequireActor(true, certificate, allowed, []));
        Assert.Throws<AgentException>(() => ActorAuthorization.RequireActor(true, certificate, allowed, ["not-a-uuid"]));
        Assert.Throws<AgentException>(() => ActorAuthorization.RequireActor(true, certificate, allowed, [actor.ToString(), actor.ToString()]));
    }
    [Fact]
    public void ConfigurationFailsClosedWithoutRequiredSafeSettings()
    {
        using var fixture = new JournalFixture();
        AgentOptions Options(string dc = "dc.example.invalid", string listen = "10.0.0.20",
            string[]? roots = null, string[]? clients = null, string? journal = null) => new()
        {
            DomainControllerFqdn = dc, ServerDnsName = "directory-agent.example.invalid",
            ListenAddress = listen, ServerCertificateSha256 = new string('A', 64),
            ClientCertificateSha256Allowlist = clients ?? [new string('B', 64)],
            ManagedUserBaseDns = roots ?? ["OU=People,DC=example,DC=invalid"],
            JournalDirectory = journal ?? fixture.DirectoryPath
        };
        Options().Validate();
        Assert.Throws<InvalidOperationException>(() => Options(dc: "").Validate());
        Assert.Throws<InvalidOperationException>(() => Options(dc: "127.0.0.1").Validate());
        Assert.Throws<InvalidOperationException>(() => Options(dc: "ldap://dc.example.invalid").Validate());
        Assert.Throws<InvalidOperationException>(() => Options(listen: "0.0.0.0").Validate());
        Assert.Throws<InvalidOperationException>(() => Options(listen: "203.0.113.5").Validate());
        Assert.Throws<InvalidOperationException>(() => Options(roots: []).Validate());
        Assert.Throws<InvalidOperationException>(() => Options(clients: []).Validate());
        Assert.Throws<InvalidOperationException>(() => Options(clients: ["sha1-not-sha256"]).Validate());
        Assert.Throws<InvalidOperationException>(() => Options(journal: @"\\server\share\journal").Validate());
        Assert.Throws<InvalidOperationException>(() => Options(roots:
            ["OU=People,DC=example,DC=invalid", "OU=Child,OU=People,DC=example,DC=invalid"]).Validate());
    }
    [Fact]
    public async Task EveryEndpointRequiresActorAndMutualTlsBoundaryAndNoStore()
    {
        await using var fixture = await ApiFixture.Create();
        fixture.Client.DefaultRequestHeaders.Remove("X-Mountain-Actor-Id");
        using var missing = await fixture.Client.GetAsync("/v1/status");
        Assert.Equal(HttpStatusCode.BadRequest, missing.StatusCode);
        Assert.True(missing.Headers.CacheControl!.NoStore);
        fixture.Client.DefaultRequestHeaders.Add("X-Mountain-Actor-Id", Guid.NewGuid().ToString());
        fixture.AttachCertificate = false;
        using var anonymous = await fixture.Client.GetAsync("/v1/users");
        Assert.Equal(HttpStatusCode.Unauthorized, anonymous.StatusCode);
        Assert.True(anonymous.Headers.CacheControl!.NoStore);
    }
    [Fact]
    public async Task ApiReturnsExactSnakeCaseEnvelopesAndSuccessfulOperationShapes()
    {
        await using var fixture = await ApiFixture.Create();
        using var status = await fixture.Client.GetAsync("/v1/status");
        using var statusJson = JsonDocument.Parse(await status.Content.ReadAsStringAsync());
        Assert.Equal(HttpStatusCode.OK, status.StatusCode);
        Assert.Equal(["enabled", "available", "message", "failover_enabled", "degraded", "protocol_version"], statusJson.RootElement.EnumerateObject().Select(p => p.Name));
        Assert.Equal(3, statusJson.RootElement.GetProperty("protocol_version").GetInt32());
        var id = Guid.NewGuid();
        using var detail = await fixture.Client.GetAsync($"/v1/users/{id}");
        using var detailJson = JsonDocument.Parse(await detail.Content.ReadAsStringAsync());
        Assert.Equal(["account_name", "attributes", "display_name", "dn", "id", "version"],
            detailJson.RootElement.EnumerateObject().Select(p => p.Name).Order());
        var request = JournalTests.Password();
        using var body = new StringContent(JsonSerializer.Serialize(request, Contract.Json), Encoding.UTF8, "application/json");
        using var result = await fixture.Client.PostAsync($"/v1/users/{id}/password", body);
        Assert.Equal(HttpStatusCode.OK, result.StatusCode);
        Assert.True(result.Headers.CacheControl!.NoStore);
        var json = await result.Content.ReadAsStringAsync();
        Assert.DoesNotContain(request.NewPassword, json);
        var operation = JsonSerializer.Deserialize<Operation>(json, Contract.Json)!;
        Assert.Equal("succeeded", operation.Status);
        Assert.Equal(request.OperationId, operation.OperationId);
        using var get = await fixture.Client.GetAsync($"/v1/operations/{operation.OperationId}");
        Assert.Equal(HttpStatusCode.OK, get.StatusCode);
        using var list = await fixture.Client.GetAsync($"/v1/operations?user_id={id}&limit=1");
        Assert.Equal(HttpStatusCode.OK, list.StatusCode);
    }
    [Theory]
    [InlineData("/v1/users?q=hello&endpoint=other", 422)]
    [InlineData("/v1/users?limit=0", 422)]
    [InlineData("/v1/users?limit=101", 422)]
    [InlineData("/v1/users?limit=1&limit=2", 422)]
    [InlineData("/v1/users/not-a-guid", 422)]
    [InlineData("/v1/status?ignored=true", 422)]
    [InlineData("/not-an-endpoint", 404)]
    public async Task InvalidQueriesUseSafeErrorEnvelope(string url, int code)
    {
        await using var fixture = await ApiFixture.Create();
        using var response = await fixture.Client.GetAsync(url);
        Assert.Equal(code, (int)response.StatusCode);
        using var json = JsonDocument.Parse(await response.Content.ReadAsStringAsync());
        Assert.Single(json.RootElement.EnumerateObject());
        Assert.Equal(["code", "message"], json.RootElement.GetProperty("error").EnumerateObject().Select(p => p.Name));
    }
    [Fact]
    public async Task OversizedBodyMalformedJsonAndUnknownPropertiesFailBeforeJournalOrLdap()
    {
        await using var fixture = await ApiFixture.Create();
        var user = Guid.NewGuid();
        using var oversized = new StringContent(new string('x', (int)Contract.MaxBodyBytes + 1), Encoding.UTF8, "application/json");
        using var response = await fixture.Client.PostAsync($"/v1/users/{user}/attributes", oversized);
        Assert.Equal(HttpStatusCode.RequestEntityTooLarge, response.StatusCode);
        using var invalid = new StringContent("{broken", Encoding.UTF8, "application/json");
        using var malformed = await fixture.Client.PostAsync($"/v1/users/{user}/attributes", invalid);
        Assert.Equal((HttpStatusCode)422, malformed.StatusCode);
        var payload = JsonSerializer.Serialize(JournalTests.Password(), Contract.Json);
        using var extra = new StringContent(payload[..^1] + ",\"raw_ldap\":\"not allowed\"}", Encoding.UTF8, "application/json");
        using var unknown = await fixture.Client.PostAsync($"/v1/users/{user}/password", extra);
        Assert.Equal((HttpStatusCode)422, unknown.StatusCode);
        Assert.Equal(0, fixture.Directory.Writes);
        Assert.Empty(fixture.Journal.Journal.List(null, 50, null).Items);
    }
    [Fact]
    public async Task DirectoryRejectionsAndUnknownOutcomesAreHttp200NotSuccessClaims()
    {
        await using var fixture = await ApiFixture.Create();
        foreach (var outcome in new[] { WriteOutcome.Rejected, WriteOutcome.Unknown })
        {
            fixture.Directory.Outcome = outcome;
            using var body = new StringContent(JsonSerializer.Serialize(JournalTests.Password(), Contract.Json), Encoding.UTF8, "application/json");
            using var response = await fixture.Client.PostAsync($"/v1/users/{Guid.NewGuid()}/password", body);
            Assert.Equal(HttpStatusCode.OK, response.StatusCode);
            var operation = JsonSerializer.Deserialize<Operation>(await response.Content.ReadAsStringAsync(), Contract.Json)!;
            Assert.Equal(outcome.Status, operation.Status);
        }
    }
    [Fact]
    public async Task ErrorsAndLogsNeverIncludeProviderExceptionBodies()
    {
        await using var fixture = await ApiFixture.Create();
        const string sensitive = "fake-secret-provider-body-never-display";
        fixture.Directory.ReadFailure = new InvalidOperationException(sensitive);
        using var response = await fixture.Client.GetAsync("/v1/status");
        Assert.Equal(HttpStatusCode.ServiceUnavailable, response.StatusCode);
        Assert.DoesNotContain(sensitive, await response.Content.ReadAsStringAsync());
        Assert.DoesNotContain(fixture.Logs.Messages, m => m.Contains(sensitive));
        Assert.Contains(fixture.Logs.Messages, m => m.Contains("provider diagnostics suppressed"));
    }

    [Fact]
    public void SerializedResponseLimitMatchesProxyAtExactEightMibBoundary()
    {
        var accepted = AgentApi.ResponseJson.Serialize(new string('x', Contract.MaxResponseBytes - 2));
        Assert.Equal(Contract.MaxResponseBytes, accepted.Length);
        var error = Assert.Throws<AgentException>(() =>
            AgentApi.ResponseJson.Serialize(new string('x', Contract.MaxResponseBytes - 1)));
        Assert.Equal(413, error.Status);
        Assert.Equal("directory_result_too_large", error.Code);
    }

    [Fact]
    public void ResponseBudgetCountsActualEscapedJsonBytesNotCharacterCount()
    {
        var value = new string('\u0001', Contract.MaxResponseBytes / 6 + 1);
        Assert.True(value.Length < Contract.MaxResponseBytes);
        Assert.Equal("directory_result_too_large",
            Assert.Throws<AgentException>(() => AgentApi.ResponseJson.Serialize(value)).Code);
    }

    [Fact]
    public async Task OversizedDetailReturnsOnlySafeErrorWithoutPartialJson()
    {
        await using var fixture = await ApiFixture.Create();
        var user = Guid.NewGuid();
        fixture.Directory.Detail = new(user, "CN=Example,OU=People,DC=example,DC=invalid",
            "example", "Example", null, TestProofs.For(user),
            [new("customAttribute", "text", true, true, false, null, null,
                [new string('x', Contract.MaxResponseBytes)], "present")]);
        using var response = await fixture.Client.GetAsync($"/v1/users/{user}");
        Assert.Equal(HttpStatusCode.RequestEntityTooLarge, response.StatusCode);
        Assert.True(response.Headers.CacheControl!.NoStore);
        using var json = JsonDocument.Parse(await response.Content.ReadAsStringAsync());
        Assert.Single(json.RootElement.EnumerateObject());
        Assert.Equal("directory_result_too_large", json.RootElement.GetProperty("error").GetProperty("code").GetString());
    }
}

public sealed class ApiFixture : IAsyncDisposable
{
    public JournalFixture Journal { get; } = new();
    public FakeGateway Directory { get; } = new();
    public X509Certificate2 Certificate { get; } = AuthAndApiTests.Certificate();
    public SafeTestLogger Logs { get; } = new();
    public bool AttachCertificate { get; set; } = true;
    public WebApplication App { get; private set; } = null!;
    public HttpClient Client { get; private set; } = null!;
    public static async Task<ApiFixture> Create(IDirectoryGateway? gateway = null)
    {
        var fixture = new ApiFixture();
        var builder = WebApplication.CreateBuilder(new WebApplicationOptions { EnvironmentName = "Testing", ContentRootPath = fixture.Journal.DirectoryPath });
        builder.WebHost.UseTestServer();
        builder.Logging.ClearProviders();
        builder.Logging.AddProvider(fixture.Logs);
        builder.Services.AddSingleton<IDirectoryGateway>(gateway ?? fixture.Directory);
        builder.Services.AddSingleton<IOperationJournal>(fixture.Journal.Journal);
        builder.Services.AddSingleton<OperationCoordinator>();
        var app = builder.Build();
        // In-memory test-only replacement for an already authenticated TLS connection.
        app.Use((context, next) =>
        {
            context.Request.Scheme = "https";
            context.Connection.ClientCertificate = fixture.AttachCertificate ? fixture.Certificate : null;
            return next(context);
        });
        AgentApi.Map(app, new AgentOptions { ClientCertificateSha256Allowlist = [CertificateTrust.Fingerprint(fixture.Certificate)] });
        await app.StartAsync();
        fixture.App = app;
        fixture.Client = app.GetTestClient();
        fixture.Client.DefaultRequestHeaders.Add("X-Mountain-Actor-Id", Guid.NewGuid().ToString("D"));
        return fixture;
    }
    public async ValueTask DisposeAsync()
    {
        Client.Dispose();
        await App.DisposeAsync();
        Certificate.Dispose();
        Journal.Dispose();
    }
}
public sealed class SafeTestLogger : ILoggerProvider, ILogger
{
    public List<string> Messages { get; } = [];
    public ILogger CreateLogger(string categoryName) => this;
    public IDisposable? BeginScope<TState>(TState state) where TState : notnull => null;
    public bool IsEnabled(LogLevel logLevel) => true;
    public void Log<TState>(LogLevel logLevel, EventId eventId, TState state, Exception? exception, Func<TState, Exception?, string> formatter)
    {
        lock (Messages) Messages.Add(formatter(state, exception));
    }
    public void Dispose() { }
}
