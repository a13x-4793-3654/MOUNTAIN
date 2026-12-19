using System.Net;
using System.Net.Security;
using System.Security.AccessControl;
using System.Security.Cryptography;
using System.Security.Cryptography.X509Certificates;
using System.Security.Principal;

namespace Mountain.DirectoryAgent;

public sealed class AgentOptions
{
    public string DomainControllerFqdn { get; init; } = "";
    public string[]? DomainControllerFqdns { get; init; }
    public Guid? ExpectedDomainGuid { get; init; }
    public string[] ManagedUserBaseDns { get; init; } = [];
    public string ListenAddress { get; init; } = "";
    public int Port { get; init; } = 7443;
    public string ServerDnsName { get; init; } = "";
    public string ServerCertificateSha256 { get; init; } = "";
    public string[] ClientCertificateSha256Allowlist { get; init; } = [];
    public string JournalDirectory { get; init; } = "";
    public int LdapTimeoutSeconds { get; init; } = 5;
    public int ConnectTimeoutSeconds { get; init; } = 3;
    public int ReadBudgetSeconds { get; init; } = 25;
    public int CandidateBudgetSeconds { get; init; } = 10;
    public int CandidateCooldownSeconds { get; init; } = 30;
    public int SnapshotLifetimeSeconds { get; init; } = 300;
    public IReadOnlyList<string> Controllers => DomainControllerFqdns ?? [DomainControllerFqdn];
    public string ScopeBinding => CursorProtector.Context(
        [.. Controllers.Select(s => s.ToLowerInvariant()), ExpectedDomainGuid?.ToString("D") ?? "",
            .. ManagedUserBaseDns.Select(s => s.ToUpperInvariant())]);

    public void Validate()
    {
        ValidateDirectory();
        if (!IsFqdn(ServerDnsName) ||
            ManagedUserBaseDns.Length is < 1 or > 32 ||
            ClientCertificateSha256Allowlist.Length is < 1 or > 32 ||
            ClientCertificateSha256Allowlist.Any(x => !IsFingerprint(x)) ||
            !IsFingerprint(ServerCertificateSha256) ||
            !IPAddress.TryParse(ListenAddress, out var address) || !IsPrivateAddress(address) ||
            Port is < 1024 or > 65535 ||
            !Path.IsPathFullyQualified(JournalDirectory) ||
            JournalDirectory.StartsWith(@"\\", StringComparison.Ordinal) ||
            Path.GetPathRoot(JournalDirectory) == Path.GetFullPath(JournalDirectory) ||
            new DriveInfo(Path.GetPathRoot(JournalDirectory)!).DriveType != DriveType.Fixed)
            throw new InvalidOperationException("Invalid directory-agent configuration.");
    }
    public void ValidateDirectory()
    {
        if (DomainControllerFqdns is not null && !string.IsNullOrEmpty(DomainControllerFqdn) ||
            Controllers.Count is < 1 or > 8 || Controllers.Any(s => !IsFqdn(s)) ||
            Controllers.Distinct(StringComparer.OrdinalIgnoreCase).Count() != Controllers.Count ||
            ExpectedDomainGuid == Guid.Empty || Controllers.Count > 1 && ExpectedDomainGuid is null ||
            ManagedUserBaseDns.Length is < 1 or > 32 ||
            LdapTimeoutSeconds is < 1 or > 120 || ConnectTimeoutSeconds is < 1 or > 5 ||
            ReadBudgetSeconds is < 10 or > 45 || CandidateBudgetSeconds is < 5 or > 20 ||
            CandidateBudgetSeconds > ReadBudgetSeconds || ConnectTimeoutSeconds >= CandidateBudgetSeconds ||
            CandidateCooldownSeconds is < 5 or > 300 || SnapshotLifetimeSeconds is < 30 or > 900)
            throw new InvalidOperationException("Invalid directory selection configuration.");
        var roots = ManagedUserBaseDns.Select(DistinguishedName.Parse).ToArray();
        for (var i = 0; i < roots.Length; i++)
        for (var j = i + 1; j < roots.Length; j++)
            if (roots[i].IsWithin(roots[j]) || roots[j].IsWithin(roots[i]))
                throw new InvalidOperationException("Managed user bases must not overlap.");
    }
    private static bool IsFqdn(string value) => !string.IsNullOrWhiteSpace(value) &&
        value.Length <= 253 && value.Contains('.') && !value.EndsWith('.') &&
        Uri.CheckHostName(value) == UriHostNameType.Dns &&
        !value.Split('.').Any(s => s.Length == 0 || s.StartsWith('-') || s.EndsWith('-') ||
            s.Any(c => !char.IsAsciiLetterOrDigit(c) && c != '-'));
    public static bool IsFingerprint(string value) => value is not null && value.Length == 64 &&
        value.All(Uri.IsHexDigit) && value.Any(c => c != '0');
    public static bool IsPrivateAddress(IPAddress address)
    {
        var b = address.GetAddressBytes();
        return b.Length == 4 && (b[0] == 10 || b[0] == 172 && b[1] is >= 16 and <= 31 ||
            b[0] == 192 && b[1] == 168);
    }
}

public static class CertificateTrust
{
    public static string Fingerprint(X509Certificate2 certificate) =>
        certificate.GetCertHashString(HashAlgorithmName.SHA256);
    public static bool HasEku(X509Certificate2 certificate, string oid) =>
        certificate.Extensions.OfType<X509EnhancedKeyUsageExtension>()
            .Any(extension => extension.EnhancedKeyUsages.Cast<Oid>().Any(eku => eku.Value == oid));

    public static bool ValidateClient(X509Certificate2? certificate, X509Chain? chain,
        SslPolicyErrors errors, IEnumerable<string> allowlist) =>
        ValidateClient(certificate, chain, errors, allowlist, null);

    internal static bool ValidateClient(X509Certificate2? certificate, X509Chain? chain,
        SslPolicyErrors errors, IEnumerable<string> allowlist,
        Action<ClientCertificateRejection>? onRejected)
    {
        bool Reject(ClientCertificateRejectionReason reason)
        {
            if (onRejected is not null)
            {
                X509ChainStatusFlags? status = null;
                if (chain is not null && reason is
                    (ClientCertificateRejectionReason.TlsPolicyError or ClientCertificateRejectionReason.ChainBuildFailed))
                    status = chain.ChainStatus.Aggregate(X509ChainStatusFlags.NoError,
                        (flags, entry) => flags | entry.Status);
                onRejected(new(reason, errors, status));
            }
            return false;
        }

        if (certificate is null) return Reject(ClientCertificateRejectionReason.MissingCertificate);
        if (chain is null) return Reject(ClientCertificateRejectionReason.MissingChain);
        if (errors != SslPolicyErrors.None) return Reject(ClientCertificateRejectionReason.TlsPolicyError);
        if (!HasEku(certificate, "1.3.6.1.5.5.7.3.2"))
            return Reject(ClientCertificateRejectionReason.MissingClientAuthEku);
        if (DateTime.UtcNow < certificate.NotBefore.ToUniversalTime() ||
            DateTime.UtcNow >= certificate.NotAfter.ToUniversalTime())
            return Reject(ClientCertificateRejectionReason.OutsideValidityPeriod);
        if (!allowlist.Contains(Fingerprint(certificate), StringComparer.OrdinalIgnoreCase))
            return Reject(ClientCertificateRejectionReason.CertificateNotAllowlisted);
        // Use the TLS chain (including peer intermediates), with native trust and online revocation.
        chain.ChainPolicy.RevocationMode = X509RevocationMode.Online;
        chain.ChainPolicy.RevocationFlag = X509RevocationFlag.ExcludeRoot;
        chain.ChainPolicy.VerificationFlags = X509VerificationFlags.NoFlag;
        // SslStream already requests clientAuth; Windows reports NotValidForUsage when the OID is duplicated.
        if (!chain.ChainPolicy.ApplicationPolicy.Cast<Oid>().Any(oid => oid.Value == "1.3.6.1.5.5.7.3.2"))
            chain.ChainPolicy.ApplicationPolicy.Add(new Oid("1.3.6.1.5.5.7.3.2"));
        chain.ChainPolicy.UrlRetrievalTimeout = TimeSpan.FromSeconds(10);
        return chain.Build(certificate) || Reject(ClientCertificateRejectionReason.ChainBuildFailed);
    }

    public static X509Certificate2 LoadServer(AgentOptions options)
    {
        using var store = new X509Store(StoreName.My, StoreLocation.LocalMachine);
        store.Open(OpenFlags.ReadOnly);
        var matches = store.Certificates.Where(cert =>
            Fingerprint(cert).Equals(options.ServerCertificateSha256, StringComparison.OrdinalIgnoreCase)).ToArray();
        if (matches.Length != 1 || !matches[0].HasPrivateKey ||
            !HasEku(matches[0], "1.3.6.1.5.5.7.3.1") ||
            !matches[0].MatchesHostname(options.ServerDnsName, allowWildcards: false, allowCommonName: false))
            throw new InvalidOperationException("Server certificate is unavailable or invalid.");
        using var chain = new X509Chain();
        chain.ChainPolicy.RevocationMode = X509RevocationMode.Online;
        chain.ChainPolicy.RevocationFlag = X509RevocationFlag.ExcludeRoot;
        chain.ChainPolicy.VerificationFlags = X509VerificationFlags.NoFlag;
        chain.ChainPolicy.ApplicationPolicy.Add(new Oid("1.3.6.1.5.5.7.3.1"));
        chain.ChainPolicy.UrlRetrievalTimeout = TimeSpan.FromSeconds(10);
        if (!chain.Build(matches[0]))
            throw new InvalidOperationException("Server certificate trust validation failed.");
        return matches[0];
    }
}

public static class ProtectedJournalDirectory
{
    public static byte[] OpenKey(string directory)
    {
        ValidateAcl(directory, true);
        var path = Path.Combine(directory, "request-hmac.key");
        if (!File.Exists(path))
        {
            // Never mint a different digest key for an existing journal.
            if (File.Exists(Path.Combine(directory, "operations.db")))
                throw new InvalidOperationException("The journal key is missing.");
            var created = RandomNumberGenerator.GetBytes(32);
            using var stream = new FileStream(path, FileMode.CreateNew, FileAccess.Write, FileShare.None,
                4096, FileOptions.WriteThrough);
            stream.Write(created);
            stream.Flush(true);
            CryptographicOperations.ZeroMemory(created);
        }
        ValidateAcl(path, false);
        var key = File.ReadAllBytes(path);
        if (key.Length != 32) throw new InvalidOperationException("The journal key is invalid.");
        var probe = Path.Combine(directory, ".access-" + Guid.NewGuid().ToString("N"));
        using (var stream = new FileStream(probe, FileMode.CreateNew, FileAccess.ReadWrite, FileShare.None,
                   4096, FileOptions.DeleteOnClose | FileOptions.WriteThrough))
        {
            stream.WriteByte(0);
            stream.Flush(true);
        }
        foreach (var file in new[] { "operations.db", "operations.db-wal", "operations.db-shm", "agent.lock" })
        {
            var full = Path.Combine(directory, file);
            if (File.Exists(full)) ValidateAcl(full, false);
        }
        return key;
    }
    private static void ValidateAcl(string path, bool directory)
    {
        FileSystemInfo info = directory ? new DirectoryInfo(path) : new FileInfo(path);
        if (!info.Exists || (info.Attributes & FileAttributes.ReparsePoint) != 0)
            throw new InvalidOperationException("The protected journal path is unavailable.");
        for (var parent = directory ? new DirectoryInfo(path).Parent : new FileInfo(path).Directory;
             parent is not null; parent = parent.Parent)
            if ((parent.Attributes & FileAttributes.ReparsePoint) != 0)
                throw new InvalidOperationException("The journal path contains a reparse point.");
        FileSystemSecurity acl = directory
            ? new DirectoryInfo(path).GetAccessControl()
            : new FileInfo(path).GetAccessControl();
        using var identity = WindowsIdentity.GetCurrent();
        var allowed = new HashSet<string>(StringComparer.Ordinal)
        {
            "S-1-5-18", "S-1-5-32-544", identity.User!.Value
        };
        if (acl.GetOwner(typeof(SecurityIdentifier)) is not SecurityIdentifier owner || !allowed.Contains(owner.Value))
            throw new InvalidOperationException("The journal owner is not trusted.");
        foreach (FileSystemAccessRule rule in acl.GetAccessRules(true, true, typeof(SecurityIdentifier)))
            if (rule.AccessControlType == AccessControlType.Allow &&
                !allowed.Contains(((SecurityIdentifier)rule.IdentityReference).Value))
                throw new InvalidOperationException("The journal ACL grants access outside the trusted identities.");
    }
}
