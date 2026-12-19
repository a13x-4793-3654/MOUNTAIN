using System.Security.Cryptography;
using System.Text.Json;

namespace Mountain.DirectoryAgent;

public sealed record DcIdentity(string Fqdn, Guid DomainGuid, Guid InvocationId, string DomainDn, string SchemaDn);
public sealed record DcSelection(DcIdentity Identity, Guid ProcessEpoch, Guid SelectionEpoch);
public sealed record SnapshotProvenance(Guid UserId, string Fqdn, Guid DomainGuid, Guid InvocationId,
    string Usn, string Scope, Guid ProcessEpoch, Guid SelectionEpoch, long Expires);

public sealed class SnapshotProtector(byte[] key, AgentOptions options, TimeProvider? time = null)
{
    private readonly TimeProvider clock = time ?? TimeProvider.System;
    public string Sign(Guid user, DcSelection selected, string usn)
    {
        if (user == Guid.Empty || string.IsNullOrEmpty(usn) || usn.Length > 128 || !usn.All(char.IsAsciiDigit))
            throw AgentException.Unavailable("invalid_directory_version");
        var payload = JsonSerializer.SerializeToUtf8Bytes(new SnapshotProvenance(user, selected.Identity.Fqdn,
            selected.Identity.DomainGuid, selected.Identity.InvocationId, usn, options.ScopeBinding,
            selected.ProcessEpoch, selected.SelectionEpoch,
            clock.GetUtcNow().AddSeconds(options.SnapshotLifetimeSeconds).ToUnixTimeSeconds()), Contract.Json);
        var proof = "dv1." + Encode(payload) + "." + Encode(HMACSHA256.HashData(key, Domain(payload)));
        if (proof.Length > 4096) throw AgentException.Unavailable("snapshot_too_large");
        return proof;
    }
    public SnapshotProvenance Verify(string proof, Guid user)
    {
        if (proof.Length > 4096 || !Contract.Version().IsMatch(proof)) throw AgentException.Conflict("snapshot_invalid");
        try
        {
            var pieces = proof.Split('.');
            var payload = Decode(pieces[1]);
            var signature = Decode(pieces[2]);
            if (!CryptographicOperations.FixedTimeEquals(signature, HMACSHA256.HashData(key, Domain(payload))))
                throw AgentException.Conflict("snapshot_invalid");
            var snapshot = JsonSerializer.Deserialize<SnapshotProvenance>(payload, Contract.Json);
            if (snapshot is null || snapshot.UserId != user || snapshot.Scope != options.ScopeBinding ||
                snapshot.DomainGuid == Guid.Empty || snapshot.InvocationId == Guid.Empty ||
                snapshot.ProcessEpoch == Guid.Empty || snapshot.SelectionEpoch == Guid.Empty ||
                string.IsNullOrEmpty(snapshot.Usn) || snapshot.Usn.Length > 128 || !snapshot.Usn.All(char.IsAsciiDigit) ||
                !options.Controllers.Contains(snapshot.Fqdn, StringComparer.OrdinalIgnoreCase))
                throw AgentException.Conflict("snapshot_invalid");
            AssertFresh(snapshot);
            return snapshot;
        }
        catch (Exception error) when (error is JsonException or FormatException)
        {
            throw AgentException.Conflict("snapshot_invalid");
        }
    }
    public void AssertFresh(SnapshotProvenance snapshot)
    {
        if (snapshot.Expires <= clock.GetUtcNow().ToUnixTimeSeconds())
            throw AgentException.Conflict("snapshot_expired");
    }
    private static string Encode(byte[] value) => Convert.ToBase64String(value).TrimEnd('=').Replace('+', '-').Replace('/', '_');
    private static byte[] Decode(string value)
    {
        var decoded = Convert.FromBase64String(value.Replace('-', '+').Replace('_', '/') + new string('=', (4 - value.Length % 4) % 4));
        if (Encode(decoded) != value) throw AgentException.Conflict("snapshot_invalid");
        return decoded;
    }
    private static byte[] Domain(byte[] payload) => [.. "mountain-directory-snapshot-v1:"u8, .. payload];
}
