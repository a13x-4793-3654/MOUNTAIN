using System.Net.Security;
using System.Security.Cryptography;
using System.Security.Cryptography.X509Certificates;

namespace Mountain.DirectoryAgent;

public enum ClientCertificateRejectionReason
{
    MissingCertificate,
    MissingChain,
    TlsPolicyError,
    MissingClientAuthEku,
    OutsideValidityPeriod,
    CertificateNotAllowlisted,
    ChainBuildFailed,
    CryptographicFailure,
    InvalidValidationState
}

public sealed record ClientCertificateRejection(
    ClientCertificateRejectionReason Reason,
    SslPolicyErrors PolicyErrors,
    X509ChainStatusFlags? ChainStatus,
    int? HResult = null);

public static class ClientCertificateDiagnostics
{
    public const string LoggerCategory = "Mountain.DirectoryAgent.TlsClientAuthentication";
    public static readonly EventId RejectedEvent = new(7401, "ClientCertificateRejected");

    public static Func<X509Certificate2, X509Chain?, SslPolicyErrors, bool> CreateValidator(
        ILoggerFactory loggerFactory, IEnumerable<string> allowlist)
    {
        var logger = loggerFactory.CreateLogger(LoggerCategory);
        return (certificate, chain, errors) => Validate(certificate, chain, errors, allowlist, logger);
    }

    internal static bool Validate(X509Certificate2? certificate, X509Chain? chain,
        SslPolicyErrors errors, IEnumerable<string> allowlist, ILogger logger)
    {
        ClientCertificateRejection? rejection = null;
        bool accepted;
        try
        {
            accepted = CertificateTrust.ValidateClient(certificate, chain, errors, allowlist,
                result => rejection = result);
        }
        catch (CryptographicException error)
        {
            WriteRejection(logger, new(ClientCertificateRejectionReason.CryptographicFailure,
                errors, null, error.HResult));
            throw;
        }
        catch (Exception error) when (error is ArgumentException or InvalidOperationException)
        {
            WriteRejection(logger, new(ClientCertificateRejectionReason.InvalidValidationState,
                errors, null, error.HResult));
            throw;
        }
        if (!accepted)
            WriteRejection(logger, rejection
                ?? throw new InvalidOperationException("A rejected client certificate requires a diagnostic code."));
        return accepted;
    }

    private static void WriteRejection(ILogger logger, ClientCertificateRejection rejection) =>
        logger.LogWarning(RejectedEvent,
            "TLS client certificate rejected. Reason={Reason}; PolicyErrors={PolicyErrors}; ChainStatus={ChainStatus}; HResult={HResult}.",
            rejection.Reason, rejection.PolicyErrors, rejection.ChainStatus, rejection.HResult);
}
