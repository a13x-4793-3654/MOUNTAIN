using System.Collections;
using System.Net.Security;
using System.Security.Cryptography;
using System.Security.Cryptography.X509Certificates;
using Microsoft.AspNetCore.Builder;
using Microsoft.AspNetCore.Hosting;
using Microsoft.AspNetCore.Server.Kestrel.Core;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Logging;
using Microsoft.Extensions.Options;
using Mountain.DirectoryAgent;
using Xunit;

namespace DirectoryAgent.Tests;

public sealed class ClientCertificateDiagnosticsTests
{
    [Fact]
    public void OriginalManagedValidatorSignatureIsPreserved() =>
        Assert.NotNull(typeof(CertificateTrust).GetMethod(nameof(CertificateTrust.ValidateClient),
            [typeof(X509Certificate2), typeof(X509Chain), typeof(SslPolicyErrors), typeof(IEnumerable<string>)]));

    private static X509Chain TrustedChain(X509Certificate2 certificate)
    {
        var chain = new X509Chain();
        chain.ChainPolicy.TrustMode = X509ChainTrustMode.CustomRootTrust;
        chain.ChainPolicy.CustomTrustStore.Add(certificate);
        chain.ChainPolicy.DisableCertificateDownloads = true;
        return chain;
    }

    [Fact]
    public void AcceptedCertificateIsSilentAndKeepsStrictChainPolicy()
    {
        using var certificate = AuthAndApiTests.Certificate();
        using var chain = TrustedChain(certificate);
        using var logs = new CaptureLogger();
        Assert.True(ClientCertificateDiagnostics.Validate(certificate, chain, SslPolicyErrors.None,
            [CertificateTrust.Fingerprint(certificate).ToLowerInvariant()], logs));
        Assert.Empty(logs.Entries);
        Assert.Equal(X509RevocationMode.Online, chain.ChainPolicy.RevocationMode);
        Assert.Equal(X509RevocationFlag.ExcludeRoot, chain.ChainPolicy.RevocationFlag);
        Assert.Equal(X509VerificationFlags.NoFlag, chain.ChainPolicy.VerificationFlags);
        Assert.Equal(TimeSpan.FromSeconds(10), chain.ChainPolicy.UrlRetrievalTimeout);
        Assert.Single(chain.ChainPolicy.ApplicationPolicy.Cast<Oid>(), oid => oid.Value == "1.3.6.1.5.5.7.3.2");
    }

    [Fact]
    public void ChainAlreadyBuiltBySslStreamForClientAuthIsAccepted()
    {
        // SslStream requests clientAuth and builds the chain before the Kestrel callback runs.
        using var certificate = AuthAndApiTests.Certificate();
        using var chain = TrustedChain(certificate);
        chain.ChainPolicy.RevocationMode = X509RevocationMode.Online;
        chain.ChainPolicy.RevocationFlag = X509RevocationFlag.ExcludeRoot;
        chain.ChainPolicy.ApplicationPolicy.Add(new Oid("1.3.6.1.5.5.7.3.2"));
        Assert.True(chain.Build(certificate));
        using var logs = new CaptureLogger();
        Assert.True(ClientCertificateDiagnostics.Validate(certificate, chain, SslPolicyErrors.None,
            [CertificateTrust.Fingerprint(certificate)], logs));
        Assert.Empty(logs.Entries);
        Assert.Single(chain.ChainPolicy.ApplicationPolicy.Cast<Oid>(), oid => oid.Value == "1.3.6.1.5.5.7.3.2");
    }

    [Theory]
    [InlineData("certificate", ClientCertificateRejectionReason.MissingCertificate)]
    [InlineData("chain", ClientCertificateRejectionReason.MissingChain)]
    [InlineData("eku", ClientCertificateRejectionReason.MissingClientAuthEku)]
    [InlineData("expired", ClientCertificateRejectionReason.OutsideValidityPeriod)]
    [InlineData("allowlist", ClientCertificateRejectionReason.CertificateNotAllowlisted)]
    [InlineData("trust", ClientCertificateRejectionReason.ChainBuildFailed)]
    public void RejectionsKeepTheirDecisionAndEmitOnlyBoundedCodes(string scenario, ClientCertificateRejectionReason reason)
    {
        using var certificate = AuthAndApiTests.Certificate(
            eku: scenario == "eku" ? "1.3.6.1.5.5.7.3.1" : "1.3.6.1.5.5.7.3.2",
            expired: scenario == "expired");
        using var chain = scenario == "trust" ? new X509Chain() : TrustedChain(certificate);
        chain.ChainPolicy.DisableCertificateDownloads = true;
        using var logs = new CaptureLogger();
        var fingerprint = CertificateTrust.Fingerprint(certificate);
        Assert.False(ClientCertificateDiagnostics.Validate(
            scenario == "certificate" ? null : certificate,
            scenario == "chain" ? null : chain,
            SslPolicyErrors.None, scenario == "allowlist" ? [new string('A', 64)] : [fingerprint], logs));
        var entry = Assert.Single(logs.Entries);
        Assert.Equal(reason, entry.Fields["Reason"]);
        Assert.Equal(LogLevel.Warning, entry.Level);
        Assert.Equal(ClientCertificateDiagnostics.RejectedEvent, entry.Event);
        Assert.Null(entry.Exception);
        Assert.Equal(["ChainStatus", "HResult", "PolicyErrors", "Reason", "{OriginalFormat}"],
            entry.Fields.Keys.Order(StringComparer.Ordinal));
        Assert.DoesNotContain(certificate.Subject, entry.Message);
        Assert.DoesNotContain(fingerprint, entry.Message);
        Assert.DoesNotContain(certificate.Thumbprint, entry.Message);
        Assert.DoesNotContain(Convert.ToBase64String(certificate.RawData), entry.Message);
        if (scenario == "trust")
            Assert.NotEqual(X509ChainStatusFlags.NoError, Assert.IsType<X509ChainStatusFlags>(entry.Fields["ChainStatus"]));
        else
            Assert.Null(entry.Fields["ChainStatus"]);
    }

    [Theory]
    [InlineData(SslPolicyErrors.RemoteCertificateNotAvailable)]
    [InlineData(SslPolicyErrors.RemoteCertificateNameMismatch)]
    [InlineData(SslPolicyErrors.RemoteCertificateChainErrors)]
    [InlineData(SslPolicyErrors.RemoteCertificateNameMismatch | SslPolicyErrors.RemoteCertificateChainErrors)]
    public void NativeTlsPolicyErrorsAreNotOverriddenOrRebuilt(SslPolicyErrors errors)
    {
        using var certificate = AuthAndApiTests.Certificate();
        using var chain = new X509Chain();
        chain.ChainPolicy.DisableCertificateDownloads = true;
        chain.ChainPolicy.RevocationMode = X509RevocationMode.NoCheck;
        Assert.False(chain.Build(certificate));
        var originalFlags = chain.ChainStatus.Aggregate(X509ChainStatusFlags.NoError, (value, entry) => value | entry.Status);
        using var logs = new CaptureLogger();
        Assert.False(ClientCertificateDiagnostics.Validate(certificate, chain, errors,
            [CertificateTrust.Fingerprint(certificate)], logs));
        var entry = Assert.Single(logs.Entries);
        Assert.Equal(ClientCertificateRejectionReason.TlsPolicyError, entry.Fields["Reason"]);
        Assert.Equal(errors, entry.Fields["PolicyErrors"]);
        Assert.Equal(originalFlags, entry.Fields["ChainStatus"]);
        Assert.Equal(X509RevocationMode.NoCheck, chain.ChainPolicy.RevocationMode);
        Assert.Empty(chain.ChainPolicy.ApplicationPolicy.Cast<Oid>());
    }

    [Fact]
    public void NotYetValidCertificateIsStillRejected()
    {
        using var key = RSA.Create(2048);
        var request = new CertificateRequest("CN=never-log-future-client", key, HashAlgorithmName.SHA256, RSASignaturePadding.Pkcs1);
        request.CertificateExtensions.Add(new X509EnhancedKeyUsageExtension(new OidCollection { new("1.3.6.1.5.5.7.3.2") }, true));
        using var certificate = request.CreateSelfSigned(DateTimeOffset.UtcNow.AddDays(1), DateTimeOffset.UtcNow.AddDays(2));
        using var chain = TrustedChain(certificate);
        using var logs = new CaptureLogger();
        Assert.False(ClientCertificateDiagnostics.Validate(certificate, chain, SslPolicyErrors.None,
            [CertificateTrust.Fingerprint(certificate)], logs));
        Assert.Equal(ClientCertificateRejectionReason.OutsideValidityPeriod, Assert.Single(logs.Entries).Fields["Reason"]);
    }

    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public void ProviderExceptionsAreLoggedWithoutBodiesAndRethrown(bool cryptographic)
    {
        const string sensitive = "SECRET_PROVIDER_BODY_CN_AND_KEY_PATH";
        Exception failure = cryptographic ? new CryptographicException(sensitive) : new InvalidOperationException(sensitive);
        using var certificate = AuthAndApiTests.Certificate();
        using var chain = TrustedChain(certificate);
        using var logs = new CaptureLogger();
        var actual = Assert.ThrowsAny<Exception>(() => ClientCertificateDiagnostics.Validate(certificate, chain,
            SslPolicyErrors.None, new ThrowingAllowlist(failure), logs));
        Assert.Same(failure, actual);
        var entry = Assert.Single(logs.Entries);
        Assert.Null(entry.Exception);
        Assert.DoesNotContain(sensitive, entry.Message);
        Assert.Equal(failure.HResult, entry.Fields["HResult"]);
        Assert.Equal(cryptographic ? ClientCertificateRejectionReason.CryptographicFailure
            : ClientCertificateRejectionReason.InvalidValidationState, entry.Fields["Reason"]);
    }

    [Fact]
    public void LoggingFailureCannotTurnRejectionIntoAcceptance()
    {
        using var certificate = AuthAndApiTests.Certificate();
        using var chain = TrustedChain(certificate);
        using var logger = new CaptureLogger { Failure = new InvalidOperationException("sink unavailable") };
        Assert.Throws<InvalidOperationException>(() => ClientCertificateDiagnostics.Validate(certificate, chain,
            SslPolicyErrors.None, [], logger));
    }

    [Fact]
    public async Task KestrelOptionsResolveDiagnosticLoggerDespiteAspNetFilter()
    {
        using var certificate = AuthAndApiTests.Certificate();
        using var chain = TrustedChain(certificate);
        using var logs = new CaptureLogger();
        var builder = WebApplication.CreateBuilder();
        builder.Logging.ClearProviders();
        builder.Logging.AddProvider(logs);
        builder.Logging.AddFilter("Microsoft.AspNetCore", LogLevel.None);
        builder.Logging.SetMinimumLevel(LogLevel.Warning);
        Func<X509Certificate2, X509Chain?, SslPolicyErrors, bool>? callback = null;
        builder.WebHost.ConfigureKestrel(server => callback = ClientCertificateDiagnostics.CreateValidator(
            server.ApplicationServices.GetRequiredService<ILoggerFactory>(), [CertificateTrust.Fingerprint(certificate)]));
        await using var app = builder.Build();
        _ = app.Services.GetRequiredService<IOptions<KestrelServerOptions>>().Value;
        Assert.NotNull(callback);
        Assert.False(callback(certificate, chain, SslPolicyErrors.RemoteCertificateChainErrors));
        var entry = Assert.Single(logs.Entries);
        Assert.Contains(ClientCertificateDiagnostics.LoggerCategory, logs.Categories);
        Assert.Equal(ClientCertificateDiagnostics.RejectedEvent, entry.Event);
    }

    private sealed class ThrowingAllowlist(Exception error) : IEnumerable<string>
    {
        public IEnumerator<string> GetEnumerator() => throw error;
        IEnumerator IEnumerable.GetEnumerator() => GetEnumerator();
    }

    private sealed record Entry(LogLevel Level, EventId Event, string Message,
        Dictionary<string, object?> Fields, Exception? Exception);

    private sealed class CaptureLogger : ILoggerProvider, ILogger
    {
        public List<Entry> Entries { get; } = [];
        public List<string> Categories { get; } = [];
        public Exception? Failure { get; init; }
        public ILogger CreateLogger(string categoryName)
        {
            Categories.Add(categoryName);
            return this;
        }
        public IDisposable? BeginScope<TState>(TState state) where TState : notnull => null;
        public bool IsEnabled(LogLevel logLevel) => true;
        public void Log<TState>(LogLevel logLevel, EventId eventId, TState state, Exception? exception,
            Func<TState, Exception?, string> formatter)
        {
            if (Failure is not null) throw Failure;
            var values = Assert.IsAssignableFrom<IEnumerable<KeyValuePair<string, object?>>>(state);
            Entries.Add(new(logLevel, eventId, formatter(state, exception), values.ToDictionary(), exception));
        }
        public void Dispose() { }
    }
}
