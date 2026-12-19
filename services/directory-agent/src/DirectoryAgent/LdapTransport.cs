using System.DirectoryServices.Protocols;
using System.Globalization;
using System.Text;

namespace Mountain.DirectoryAgent;

public sealed record LdapRow(string Dn, IReadOnlyDictionary<string, IReadOnlyList<byte[]>> Attributes)
{
    public IReadOnlyList<byte[]> Bytes(string name) => Attributes.TryGetValue(name, out var values) ? values : [];
    public string? Text(string name) => Bytes(name).FirstOrDefault() is { } value ? Encoding.UTF8.GetString(value) : null;
    public string[] Strings(string name) => Bytes(name).Select(Encoding.UTF8.GetString).ToArray();
}
public sealed record LdapSearch(string BaseDn, string Filter, SearchScope Scope, IReadOnlyList<string> Attributes,
    int? PageSize = null, byte[]? Cookie = null, int? SdFlags = null);
public sealed record LdapPage(IReadOnlyList<LdapRow> Rows, byte[]? Cookie = null);
public interface ILdapSession : IDisposable
{
    void SetReadBudget(ReadBudget budget) { }
    LdapPage Search(LdapSearch search);
    WriteOutcome Write(DirectoryRequest request);
}
public interface ILdapSessionFactory
{
    ILdapSession Open(string domainController, ReadBudget budget);
}
public sealed class NativeLdapSessionFactory(AgentOptions options, ILogger<NativeLdapSessionFactory> logger) : ILdapSessionFactory
{
    public ILdapSession Open(string domainController, ReadBudget budget) =>
        NativeLdapSession.Open(options, domainController, budget, logger);
}
internal interface INativeLdapConnection : IDisposable
{
    void Bind();
    LdapPage Search(LdapSearch search, TimeSpan timeout);
    WriteOutcome Write(DirectoryRequest request, TimeSpan timeout);
}

public sealed class NativeLdapSession : ILdapSession
{
    private static readonly SemaphoreSlim NativeCalls = new(16);
    private static readonly SemaphoreSlim NativeHandles = new(64);
    private readonly object gate = new();
    private readonly INativeLdapConnection connection;
    private readonly AgentOptions options;
    private readonly ILogger log;
    private readonly string endpoint;
    private ReadBudget budget;
    private Task? pending;
    private bool writing;
    private bool retired;
    private bool closeScheduled;
    private NativeLdapSession(AgentOptions options, string endpoint, ReadBudget budget, ILogger logger,
        INativeLdapConnection connection)
    {
        this.options = options;
        this.endpoint = endpoint;
        this.budget = budget;
        log = logger;
        this.connection = connection;
    }
    public static NativeLdapSession Open(AgentOptions options, string endpoint, ReadBudget budget, ILogger logger) =>
        Open(options, endpoint, budget, logger, () => new WindowsLdapConnection(options, endpoint, budget));

    internal static NativeLdapSession Open(AgentOptions options, string endpoint, ReadBudget budget, ILogger logger,
        Func<INativeLdapConnection> createConnection)
    {
        if (!NativeHandles.Wait(0)) throw AgentException.Unavailable("service_capacity_exceeded");
        NativeLdapSession session;
        try { session = new(options, endpoint, budget, logger, createConnection()); }
        catch { NativeHandles.Release(); throw; }
        try
        {
            session.Call(() => { session.connection.Bind(); return true; }, budget.Timeout(options.ConnectTimeoutSeconds));
            budget.Check();
            return session;
        }
        catch { session.Dispose(); throw; }
    }
    public void SetReadBudget(ReadBudget value) => budget = value;
    public LdapPage Search(LdapSearch search)
    {
        var timeout = budget.Timeout(options.LdapTimeoutSeconds);
        return Call(() => connection.Search(search, timeout), timeout);
    }
    public WriteOutcome Write(DirectoryRequest request)
    {
        lock (gate)
        {
            if (retired || pending is not null || writing) throw new DcUnavailableException("dc_session_lost");
            writing = true;
        }
        try
        {
            // Never run writes through the abandonable bind/read deadline worker.
            return connection.Write(request, TimeSpan.FromSeconds(options.LdapTimeoutSeconds));
        }
        catch (DirectoryOperationException error) when (error.Response is not null)
        {
            return WriteOutcome.Rejected;
        }
        catch (Exception error) when (error is LdapException or DirectoryOperationException or IOException or TimeoutException)
        {
            return WriteOutcome.Unknown;
        }
        finally
        {
            lock (gate)
            {
                writing = false;
                if (retired) ScheduleClose();
            }
        }
    }
    private T Call<T>(Func<T> action, TimeSpan timeout)
    {
        if (!NativeCalls.Wait(0)) throw AgentException.Unavailable("service_capacity_exceeded");
        Task<T> task;
        lock (gate)
        {
            if (retired || pending is not null || writing)
            {
                NativeCalls.Release();
                throw new DcUnavailableException("dc_session_lost");
            }
            task = Task.Run(action);
            pending = task;
        }
        try { return NativeCallDeadline.Wait(task, timeout); }
        catch (TimeoutException)
        {
            lock (gate) retired = true;
            throw new DcUnavailableException("dc_operation_timeout");
        }
        finally
        {
            if (task.IsCompleted) Finish(task);
            else _ = task.ContinueWith(Finish, CancellationToken.None,
                TaskContinuationOptions.ExecuteSynchronously, TaskScheduler.Default);
        }
    }
    private void Finish(Task task)
    {
        _ = task.Exception;
        lock (gate)
        {
            pending = null;
            NativeCalls.Release();
            if (retired) ScheduleClose();
        }
    }
    private void ScheduleClose()
    {
        if (closeScheduled) return;
        closeScheduled = true;
        _ = Task.Run(() =>
        {
            try { connection.Dispose(); }
            catch (Exception) { log.LogError("Native directory cleanup failed. Endpoint {Endpoint}.", endpoint); }
            finally { NativeHandles.Release(); }
        });
    }
    public void Dispose()
    {
        lock (gate)
        {
            retired = true;
            if (pending is null && !writing) ScheduleClose();
        }
    }
}

internal sealed class WindowsLdapConnection : INativeLdapConnection
{
    private readonly LdapConnection connection;
    public WindowsLdapConnection(AgentOptions options, string endpoint, ReadBudget budget)
    {
        connection = new(new LdapDirectoryIdentifier(endpoint, 636, true, false));
        try
        {
            connection.AuthType = AuthType.Negotiate;
            connection.Timeout = budget.Timeout(options.ConnectTimeoutSeconds);
            connection.AutoBind = false;
            connection.SessionOptions.ProtocolVersion = 3;
            connection.SessionOptions.SecureSocketLayer = true;
            connection.SessionOptions.ReferralChasing = ReferralChasingOptions.None;
            connection.SessionOptions.AutoReconnect = false;
            // No credentials or validation callback: Windows validates LDAPS and uses the gMSA token.
        }
        catch { connection.Dispose(); throw; }
    }
    public void Bind() => connection.Bind();
    public LdapPage Search(LdapSearch search, TimeSpan timeout)
    {
        var request = new SearchRequest(search.BaseDn, search.Filter, search.Scope, search.Attributes.ToArray());
        if (search.PageSize is not null)
            request.Controls.Add(new PageResultRequestControl(search.PageSize.Value)
            {
                Cookie = search.Cookie ?? [], IsCritical = true
            });
        if (search.SdFlags is not null)
            request.Controls.Add(new SecurityDescriptorFlagControl((SecurityMasks)search.SdFlags.Value) { IsCritical = true });
        var response = (SearchResponse)connection.SendRequest(request, timeout);
        if (response.ResultCode != ResultCode.Success || response.References.Count != 0)
            throw AgentException.Unavailable("incomplete_directory_result");
        var pageControl = response.Controls.OfType<PageResultResponseControl>().SingleOrDefault();
        if (search.PageSize is not null && pageControl is null)
            throw AgentException.Unavailable("missing_paging_control");
        var rows = new List<LdapRow>();
        foreach (SearchResultEntry entry in response.Entries)
        {
            var attributes = new Dictionary<string, IReadOnlyList<byte[]>>(StringComparer.OrdinalIgnoreCase);
            foreach (string name in entry.Attributes.AttributeNames)
                attributes.Add(name, entry.Attributes[name].GetValues(typeof(byte[])).Cast<byte[]>().ToArray());
            rows.Add(new(entry.DistinguishedName, attributes));
        }
        return new(rows, pageControl?.Cookie);
    }
    public WriteOutcome Write(DirectoryRequest request, TimeSpan timeout)
    {
        var response = connection.SendRequest(request, timeout);
        return response.ResultCode == ResultCode.Success ? WriteOutcome.Success : WriteOutcome.Rejected;
    }
    public void Dispose() => connection.Dispose();
}

public static class LdapRead
{
    public const int MaximumValues = 100_000;
    public const int MaximumBytes = 16 * 1024 * 1024;
    public static Dictionary<string, IReadOnlyList<byte[]>> Complete(ILdapSession session, string dn,
        IReadOnlyList<string> names, string filter = "(objectClass=*)", int? sdFlags = null)
    {
        var output = new Dictionary<string, IReadOnlyList<byte[]>>(StringComparer.OrdinalIgnoreCase);
        long bytes = 0;
        foreach (var batch in names.Chunk(64))
        {
            var response = session.Search(new(dn, filter, SearchScope.Base, batch, SdFlags: sdFlags));
            if (response.Rows.Count != 1) throw AgentException.NotFound();
            foreach (var name in batch)
            {
                var row = response.Rows[0];
                var values = new List<byte[]>();
                var start = 0;
                while (true)
                {
                    var matching = row.Attributes.Keys.Where(key => key.Equals(name, StringComparison.OrdinalIgnoreCase) ||
                        key.StartsWith(name + ";range=", StringComparison.OrdinalIgnoreCase)).ToArray();
                    if (matching.Length == 0)
                    {
                        if (start != 0) throw AgentException.Unavailable("incomplete_attribute_range");
                        break;
                    }
                    if (matching.Length != 1) throw AgentException.Unavailable("invalid_attribute_range");
                    var key = matching[0];
                    var fragment = row.Attributes[key];
                    values.AddRange(fragment);
                    bytes += fragment.Sum(v => (long)v.Length);
                    if (values.Count > MaximumValues || bytes > MaximumBytes)
                        throw new AgentException(413, "directory_result_too_large", "The full directory result exceeds the supported size.");
                    if (key.Equals(name, StringComparison.OrdinalIgnoreCase))
                    {
                        if (start != 0) throw AgentException.Unavailable("invalid_attribute_range");
                        break;
                    }
                    var range = key[(name.Length + ";range=".Length)..].Split('-');
                    if (range.Length != 2 ||
                        !int.TryParse(range[0], NumberStyles.None, CultureInfo.InvariantCulture, out var from) || from != start)
                        throw AgentException.Unavailable("invalid_attribute_range");
                    if (range[1] == "*") break;
                    if (!int.TryParse(range[1], NumberStyles.None, CultureInfo.InvariantCulture, out var end) ||
                        end < start || end >= MaximumValues || end - start + 1 != fragment.Count)
                        throw AgentException.Unavailable("invalid_attribute_range");
                    start = end + 1;
                    row = session.Search(new(dn, filter, SearchScope.Base, [$"{name};range={start}-*"], SdFlags: sdFlags))
                        .Rows.SingleOrDefault() ?? throw AgentException.Unavailable("incomplete_attribute_range");
                }
                output.Add(name, values);
            }
        }
        return output;
    }
}
