using System.DirectoryServices.Protocols;
using System.Net.Sockets;
using System.Security.Authentication;

namespace Mountain.DirectoryAgent;

public static class NativeCallDeadline
{
    public static T Wait<T>(Task<T> pending, TimeSpan timeout) =>
        pending.WaitAsync(timeout).GetAwaiter().GetResult();
}

public sealed class ReadBudget
{
    private readonly TimeProvider clock;
    private readonly long started;
    private readonly TimeSpan duration;
    public ReadBudget(TimeSpan duration, TimeProvider? time = null)
    {
        this.duration = duration;
        clock = time ?? TimeProvider.System;
        started = clock.GetTimestamp();
    }
    public TimeSpan Remaining
    {
        get
        {
            var remaining = duration - clock.GetElapsedTime(started);
            if (remaining <= TimeSpan.Zero) throw AgentException.Unavailable("failover_budget_exceeded");
            return remaining;
        }
    }
    public ReadBudget Slice(TimeSpan maximum) => new(Min(Remaining, maximum), clock);
    public TimeSpan Timeout(int seconds) => Min(Remaining, TimeSpan.FromSeconds(seconds));
    public void Check() => _ = Remaining;
    private static TimeSpan Min(TimeSpan left, TimeSpan right) => left < right ? left : right;
}

public sealed class DcUnavailableException(string code) : Exception("A configured directory endpoint is unavailable.")
{
    public string Code { get; } = code;
}
public sealed class DcRejectedException(string code) : Exception("A configured directory endpoint failed validation.")
{
    public string Code { get; } = code;
}
public static class LdapFailures
{
    public static Exception ReadFailure(Exception error) => error switch
    {
        LdapException { ErrorCode: 49 or 48 or 7 or 8 } =>
            AgentException.Unavailable("directory_authentication_failed"),
        LdapException { ErrorCode: 81 or 85 or 91 or 51 or 52 } =>
            new DcUnavailableException("dc_transport_unavailable"),
        DirectoryOperationException { Response.ResultCode: ResultCode.Busy or ResultCode.Unavailable } =>
            new DcUnavailableException("dc_read_unavailable"),
        DirectoryOperationException { Response.ResultCode: ResultCode.InappropriateAuthentication } =>
            AgentException.Unavailable("directory_authentication_failed"),
        DirectoryOperationException { Response.ResultCode: ResultCode.InsufficientAccessRights } =>
            AgentException.Forbidden("directory_access_denied"),
        AuthenticationException => new DcRejectedException("dc_certificate_rejected"),
        TimeoutException or IOException or SocketException => new DcUnavailableException("dc_transport_unavailable"),
        _ => error
    };
    public static bool Retryable(Exception error) => error is DcUnavailableException or DcRejectedException;
    public static string Code(Exception error) => error switch
    {
        DcUnavailableException unavailable => unavailable.Code,
        DcRejectedException rejected => rejected.Code,
        _ => "dc_unavailable"
    };
}

public sealed class BudgetedLdapSession(ILdapSession inner, ReadBudget initialBudget) : ILdapSession
{
    private ReadBudget budget = initialBudget;
    public void SetReadBudget(ReadBudget value) { budget = value; inner.SetReadBudget(value); }
    public LdapPage Search(LdapSearch request)
    {
        budget.Check();
        inner.SetReadBudget(budget);
        LdapPage result;
        try { result = inner.Search(request); }
        catch (Exception error) when (!ReferenceEquals(error, LdapFailures.ReadFailure(error)))
        {
            throw LdapFailures.ReadFailure(error);
        }
        budget.Check();
        return result;
    }
    public WriteOutcome Write(DirectoryRequest request) => inner.Write(request);
    public void Dispose() => inner.Dispose();
}
