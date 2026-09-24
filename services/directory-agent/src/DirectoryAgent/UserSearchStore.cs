using Microsoft.Extensions.Logging.Abstractions;

namespace Mountain.DirectoryAgent;

public sealed class UserSearchStore(ILogger<UserSearchStore>? logger = null, TimeProvider? time = null) : IDisposable
{
    public const int MaximumSearches = 32;
    private readonly ILogger<UserSearchStore> log = logger ?? NullLogger<UserSearchStore>.Instance;
    private readonly TimeProvider clock = time ?? TimeProvider.System;
    private readonly object gate = new();
    private readonly Dictionary<Guid, SearchState> searches = [];
    private ITimer? expirationTimer;
    private bool disposed;

    internal UserPage Execute(string context, long expires, Guid? sessionId, long pageNumber,
        Func<SearchState, UserPage> fetch, Action<SearchState>? validate = null)
    {
        SearchState state;
        lock (gate)
        {
            ObjectDisposedException.ThrowIf(disposed, this);
            PruneLocked();
            if (sessionId is null)
            {
                if (pageNumber != 0) throw AgentException.Validation();
                if (searches.Count >= MaximumSearches)
                {
                    var completed = searches.Values.FirstOrDefault(s => !s.Busy && s.Connection is null);
                    if (completed is not null) searches.Remove(completed.Id);
                }
                if (searches.Count >= MaximumSearches)
                    throw AgentException.Unavailable("search_capacity_exceeded");
                state = new(Guid.NewGuid(), context, expires);
                searches.Add(state.Id, state);
                expirationTimer ??= clock.CreateTimer(_ => Prune(), null, TimeSpan.FromSeconds(30), TimeSpan.FromSeconds(30));
            }
            else
            {
                if (!searches.TryGetValue(sessionId.Value, out state!) ||
                    state.Expires <= clock.GetUtcNow().ToUnixTimeSeconds())
                    throw AgentException.Conflict("cursor_expired");
                if (state.Context != context || state.Expires != expires) throw AgentException.Validation();
                if (state.Busy) throw AgentException.Conflict("cursor_in_use");
                if (pageNumber != state.NextPage && pageNumber != state.LastPageNumber)
                    throw AgentException.Conflict("cursor_consumed");
            }
            state.Busy = true;
        }

        var completedSuccessfully = false;
        try
        {
            validate?.Invoke(state);
            if (pageNumber == state.LastPageNumber && state.LastPage is { } cached)
            {
                completedSuccessfully = true;
                return cached;
            }
            var result = fetch(state);
            // Bound the retained replay page by the same wire budget as the API.
            _ = AgentApi.ResponseJson.Serialize(result);
            state.LastPage = result;
            state.LastPageNumber = pageNumber;
            state.NextPage = checked(pageNumber + 1);
            completedSuccessfully = true;
            return result;
        }
        finally
        {
            lock (gate)
            {
                state.Busy = false;
                if (!completedSuccessfully || disposed || state.Invalidated || state.Expires <= clock.GetUtcNow().ToUnixTimeSeconds() ||
                    state.LastPage?.NextCursor is null && pageNumber == 0)
                {
                    searches.Remove(state.Id);
                    Close(state);
                }
                else if (state.LastPage?.NextCursor is null)
                {
                    Close(state);
                }
                StopTimerIfEmpty();
            }
        }
    }

    public void InvalidateSelection(DcSelection? selected)
    {
        lock (gate)
        {
            foreach (var state in searches.Values.Where(s => s.Selection is not null &&
                         !ReferenceEquals(s.Selection, selected)).ToArray())
            {
                state.Invalidated = true;
                if (state.Busy) continue;
                searches.Remove(state.Id);
                Close(state);
            }
            StopTimerIfEmpty();
        }
    }

    private void Prune()
    {
        lock (gate)
        {
            if (!disposed) PruneLocked();
        }
    }
    private void PruneLocked()
    {
        var now = clock.GetUtcNow().ToUnixTimeSeconds();
        foreach (var state in searches.Values.Where(s => !s.Busy && s.Expires <= now).ToArray())
        {
            searches.Remove(state.Id);
            Close(state);
        }
        StopTimerIfEmpty();
    }
    private void StopTimerIfEmpty()
    {
        if (searches.Count != 0) return;
        expirationTimer?.Dispose();
        expirationTimer = null;
    }
    private void Close(SearchState state)
    {
        var connection = state.Connection;
        state.Connection = null;
        try { connection?.Dispose(); }
        catch (Exception)
        {
            log.LogError("Directory search connection cleanup failed; provider diagnostics suppressed.");
        }
    }
    public void Dispose()
    {
        lock (gate)
        {
            if (disposed) return;
            disposed = true;
            expirationTimer?.Dispose();
            expirationTimer = null;
            foreach (var state in searches.Values.Where(s => !s.Busy).ToArray())
            {
                searches.Remove(state.Id);
                Close(state);
            }
        }
    }

    internal sealed class SearchState(Guid id, string context, long expires)
    {
        public Guid Id { get; } = id;
        public string Context { get; } = context;
        public long Expires { get; } = expires;
        public bool Busy { get; set; }
        public bool Invalidated { get; set; }
        public ILdapSession? Connection { get; set; }
        public DcSelection? Selection { get; set; }
        public string[]? SummaryAttributes { get; set; }
        public int BaseIndex { get; set; }
        public byte[] Cookie { get; set; } = [];
        public long NextPage { get; set; }
        public long LastPageNumber { get; set; } = -1;
        public UserPage? LastPage { get; set; }
    }
}
