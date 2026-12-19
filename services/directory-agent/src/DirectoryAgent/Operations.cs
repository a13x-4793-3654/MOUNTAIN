using Microsoft.Data.Sqlite;

namespace Mountain.DirectoryAgent;

public interface IPreparedWrite : IDisposable
{
    string? DomainController { get; }
    WriteOutcome Submit();
}
public interface IDirectoryGateway
{
    DirectoryStatus CheckAvailable();
    UserPage Search(string query, int limit, string? cursor);
    UserDetail Get(Guid user);
    UserDetail GetBySid(string sid);
    AttributePreview Preview(Guid user, PreviewAttributes request);
    IPreparedWrite Prepare(Guid user, Mutation request);
}

public sealed class OperationCoordinator(IDirectoryGateway directory, IOperationJournal journal,
    ILogger<OperationCoordinator> logger)
{
    private readonly SemaphoreSlim[] locks = Enumerable.Range(0, 256).Select(_ => new SemaphoreSlim(1)).ToArray();
    public async Task<Operation> Execute(Guid actor, Guid user, Mutation request)
    {
        if (actor == Guid.Empty || user == Guid.Empty) throw AgentException.Validation();
        Contract.Validate(request);
        if (request is UpdateAttributes { ApprovalContext: { } approval } && approval.ApproverId != actor)
            throw AgentException.Forbidden("approval_context_invalid");
        var gate = locks[(uint)user.GetHashCode() % (uint)locks.Length];
        await gate.WaitAsync();
        try
        {
            var digest = journal.Digest(actor, user, request);
            var previous = journal.FindMatching(request.OperationId, digest);
            if (previous is not null) return previous;
            var prepared = directory.Prepare(user, request);
            try
            {
                var (operation, created) = journal.Begin(actor, user, request, digest, prepared.DomainController);
                if (!created) return operation;
                WriteOutcome outcome;
                try
                {
                    // After Begin commits, never honor HTTP cancellation by replaying this request.
                    outcome = prepared.Submit();
                }
                catch (Exception)
                {
                    logger.LogError("Directory submission outcome is indeterminate. Operation {OperationId}.", operation.OperationId);
                    outcome = WriteOutcome.Unknown;
                }
                try { return journal.Complete(operation, outcome); }
                catch (Exception)
                {
                    logger.LogError("Directory outcome could not be durably recorded. Operation {OperationId}.", operation.OperationId);
                    return SqliteOperationJournal.Indeterminate(operation);
                }
            }
            finally
            {
                try { prepared.Dispose(); }
                catch (Exception)
                {
                    logger.LogError("Directory connection cleanup failed; provider diagnostics suppressed.");
                }
            }
        }
        finally { gate.Release(); }
    }
}
