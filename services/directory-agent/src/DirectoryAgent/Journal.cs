using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using Microsoft.Data.Sqlite;

namespace Mountain.DirectoryAgent;

public sealed record CursorState(string Kind, string Context, long Expires, int BaseIndex = 0,
    string? Cookie = null, long After = 0, Guid? SessionId = null);

public sealed class CursorProtector(byte[] key, TimeProvider? time = null)
{
    private readonly TimeProvider clock = time ?? TimeProvider.System;
    public string Protect(CursorState state)
    {
        var payload = JsonSerializer.SerializeToUtf8Bytes(state, Contract.Json);
        var signature = HMACSHA256.HashData(key, Prefix(payload));
        var result = Convert.ToBase64String(payload) + "." + Convert.ToBase64String(signature);
        if (result.Length > 4096) throw AgentException.Unavailable("cursor_too_large");
        return result;
    }
    public CursorState Unprotect(string cursor, string kind, string context)
    {
        if (cursor.Length > 4096) throw AgentException.Validation();
        try
        {
            var parts = cursor.Split('.');
            if (parts.Length != 2) throw AgentException.Validation();
            var payload = Convert.FromBase64String(parts[0]);
            var signature = Convert.FromBase64String(parts[1]);
            if (!CryptographicOperations.FixedTimeEquals(signature, HMACSHA256.HashData(key, Prefix(payload))))
                throw AgentException.Validation();
            var state = JsonSerializer.Deserialize<CursorState>(payload, Contract.Json);
            if (state is null || state.Kind != kind || state.Context != context ||
                state.Expires < clock.GetUtcNow().ToUnixTimeSeconds() || state.BaseIndex < 0 || state.After < 0)
                throw AgentException.Validation();
            return state;
        }
        catch (Exception e) when (e is JsonException or FormatException)
        {
            throw AgentException.Validation();
        }
    }
    public long Expiry => clock.GetUtcNow().AddMinutes(15).ToUnixTimeSeconds();
    public static string Context(params string[] parts) =>
        Convert.ToHexString(SHA256.HashData(JsonSerializer.SerializeToUtf8Bytes(parts)));
    private static byte[] Prefix(byte[] payload) => [.. "mountain-directory-cursor-v1:"u8, .. payload];
}

public interface IOperationJournal
{
    byte[] Digest(Guid actor, Guid target, Mutation request);
    Operation? FindMatching(Guid id, byte[] digest);
    (Operation Operation, bool Created) Begin(Guid actor, Guid target, Mutation request, byte[] digest, string? domainController = null);
    Operation Complete(Operation operation, WriteOutcome outcome);
    Operation Get(Guid id);
    OperationPage List(Guid? user, int limit, string? cursor);
}

public sealed class SqliteOperationJournal : IOperationJournal
{
    private readonly string connectionString;
    private readonly byte[] key;
    private readonly CursorProtector cursors;
    public SqliteOperationJournal(string path, byte[] key, CursorProtector cursors)
    {
        this.key = key;
        this.cursors = cursors;
        connectionString = new SqliteConnectionStringBuilder
        {
            DataSource = path, Mode = SqliteOpenMode.ReadWriteCreate,
            Cache = SqliteCacheMode.Private, Pooling = false
        }.ToString();
        using var connection = Open();
        using var command = connection.CreateCommand();
        command.CommandText = """
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS operations (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                operation_id TEXT NOT NULL UNIQUE,
                user_id TEXT NOT NULL,
                actor_id TEXT NOT NULL,
                action TEXT NOT NULL,
                attribute_names TEXT NOT NULL,
                request_hmac BLOB NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('pending','succeeded','failed','unknown')),
                started_at TEXT NOT NULL,
                completed_at TEXT,
                code TEXT,
                message TEXT NOT NULL,
                domain_controller TEXT
            );
            CREATE INDEX IF NOT EXISTS operations_user_sequence ON operations(user_id, sequence);
            """;
        command.ExecuteNonQuery();
        using var transaction = connection.BeginTransaction();
        command.Transaction = transaction;
        command.CommandText = "PRAGMA table_info(operations);";
        var columns = new HashSet<string>(StringComparer.Ordinal);
        using (var reader = command.ExecuteReader())
            while (reader.Read())
                columns.Add(reader.GetString(1));
        foreach (var column in new[] { "domain_controller", "approval_request_id", "requester_id", "approver_id", "submission_id" })
        {
            if (columns.Contains(column)) continue;
            command.CommandText = $"ALTER TABLE operations ADD COLUMN {column} TEXT;";
            command.ExecuteNonQuery();
        }
        command.CommandText = """
            CREATE UNIQUE INDEX IF NOT EXISTS operations_submission_id ON operations(submission_id)
                WHERE submission_id IS NOT NULL;
            UPDATE operations SET status='unknown', completed_at=$now, code='outcome_unknown',
                message='The outcome is unknown. Inspect the directory before another operation.'
                WHERE status='pending';
            """;
        command.Parameters.AddWithValue("$now", DateTimeOffset.UtcNow.ToString("O"));
        command.ExecuteNonQuery();
        transaction.Commit();
    }
    private SqliteConnection Open()
    {
        var connection = new SqliteConnection(connectionString);
        try
        {
            connection.Open();
            using var command = connection.CreateCommand();
            command.CommandText = "PRAGMA synchronous=FULL; PRAGMA secure_delete=ON; PRAGMA temp_store=MEMORY; PRAGMA busy_timeout=5000;";
            command.ExecuteNonQuery();
            return connection;
        }
        catch { connection.Dispose(); throw; }
    }
    public byte[] Digest(Guid actor, Guid target, Mutation request)
    {
        using var hmac = IncrementalHash.CreateHMAC(HashAlgorithmName.SHA256, key);
        // Empty is retained only for offline validation of historical digests; new mutations reject it.
        var prefix = request.SubmissionId == Guid.Empty
            ? $"mountain-directory-request-v1:{actor:D}:{target:D}:{request.Action}:"
            : $"mountain-directory-request-v3:{actor:D}:{target:D}:{request.Action}:{request.SubmissionId:D}:";
        hmac.AppendData(Encoding.UTF8.GetBytes(prefix));
        var bytes = RequestDigestBytes(request);
        try { hmac.AppendData(bytes); return hmac.GetHashAndReset(); }
        finally { CryptographicOperations.ZeroMemory(bytes); }
    }
    private static byte[] RequestDigestBytes(Mutation request)
    {
        // v1 serialized derived read-only metadata. Keep its exact digest layout for existing IDs,
        // independently of v2's stricter request DTOs and reset's new pwdLastSet audit metadata.
        object document = request switch
        {
            UpdateAttributes update => new
            {
                update.Changes, update.ApprovalContext, update.Action, update.AttributeNames,
                update.OperationId, update.ExpectedVersion, update.Confirmed
            },
            ResetPassword reset => new
            {
                reset.NewPassword, reset.Action, AttributeNames = new[] { "unicodePwd" },
                reset.OperationId, reset.ExpectedVersion, reset.Confirmed
            },
            RenameUser rename => new
            {
                rename.NewName, rename.NewParentDn, rename.Action, rename.AttributeNames,
                rename.OperationId, rename.ExpectedVersion, rename.Confirmed
            },
            ChangePassword change => new
            {
                change.SubjectSid, change.CurrentPassword, change.NewPassword, change.Action, change.AttributeNames,
                change.OperationId, change.ExpectedVersion, change.Confirmed
            },
            _ => throw AgentException.Validation()
        };
        return JsonSerializer.SerializeToUtf8Bytes(document, document.GetType(), Contract.Json);
    }
    public Operation? FindMatching(Guid id, byte[] digest)
    {
        using var connection = Open();
        return FindMatching(connection, id, digest);
    }
    private static Operation? FindMatching(SqliteConnection connection, Guid id, byte[] digest)
    {
        using var command = connection.CreateCommand();
        command.CommandText = "SELECT * FROM operations WHERE operation_id=$id;";
        command.Parameters.AddWithValue("$id", id.ToString("D"));
        using var reader = command.ExecuteReader();
        if (!reader.Read()) return null;
        if (!CryptographicOperations.FixedTimeEquals(reader.GetFieldValue<byte[]>(reader.GetOrdinal("request_hmac")), digest))
            throw AgentException.Conflict("operation_id_conflict");
        return Read(reader);
    }
    public (Operation Operation, bool Created) Begin(Guid actor, Guid target, Mutation request, byte[] digest, string? domainController = null)
    {
        Contract.ValidateSubmissionId(request.SubmissionId);
        using var connection = Open();
        var approval = (request as UpdateAttributes)?.ApprovalContext;
        var operation = new Operation(request.OperationId, target, actor, request.Action, "pending",
            request.AttributeNames, DateTimeOffset.UtcNow.ToString("O"), null, null, "The operation has started.", domainController,
            approval?.RequestId, approval?.RequesterId, approval?.ApproverId, request.SubmissionId);
        using var command = connection.CreateCommand();
        command.CommandText = """
            INSERT INTO operations(operation_id,user_id,actor_id,action,attribute_names,request_hmac,status,started_at,message,domain_controller,
                approval_request_id,requester_id,approver_id,submission_id)
            VALUES($id,$user,$actor,$action,$names,$digest,'pending',$started,$message,$dc,$approval,$requester,$approver,$submission)
            ON CONFLICT(operation_id) DO NOTHING;
            """;
        command.Parameters.AddWithValue("$id", operation.OperationId.ToString("D"));
        command.Parameters.AddWithValue("$user", target.ToString("D"));
        command.Parameters.AddWithValue("$actor", actor.ToString("D"));
        command.Parameters.AddWithValue("$action", request.Action);
        command.Parameters.AddWithValue("$names", JsonSerializer.Serialize(request.AttributeNames, Contract.Json));
        command.Parameters.AddWithValue("$digest", digest);
        command.Parameters.AddWithValue("$started", operation.StartedAt);
        command.Parameters.AddWithValue("$message", operation.Message);
        command.Parameters.AddWithValue("$dc", (object?)domainController ?? DBNull.Value);
        command.Parameters.AddWithValue("$approval", (object?)approval?.RequestId.ToString("D") ?? DBNull.Value);
        command.Parameters.AddWithValue("$requester", (object?)approval?.RequesterId.ToString("D") ?? DBNull.Value);
        command.Parameters.AddWithValue("$approver", (object?)approval?.ApproverId.ToString("D") ?? DBNull.Value);
        command.Parameters.AddWithValue("$submission", request.SubmissionId.ToString("D"));
        try
        {
            if (command.ExecuteNonQuery() == 1) return (operation, true);
        }
        catch (SqliteException error) when (error.SqliteExtendedErrorCode == 2067)
        {
            var existingOperation = FindMatching(connection, request.OperationId, digest);
            if (existingOperation is not null) return (existingOperation, false);
            // Only a persisted binding collision is a definite pre-submission conflict.
            using var collision = connection.CreateCommand();
            collision.CommandText = "SELECT operation_id FROM operations WHERE submission_id=$submission;";
            collision.Parameters.AddWithValue("$submission", request.SubmissionId.ToString("D"));
            if (collision.ExecuteScalar() is string existing && existing != request.OperationId.ToString("D"))
                throw AgentException.Conflict("submission_id_conflict");
            throw;
        }
        return (FindMatching(connection, request.OperationId, digest) ?? throw AgentException.Unavailable("journal_unavailable"), false);
    }
    public Operation Complete(Operation operation, WriteOutcome outcome)
    {
        var completed = operation with
        {
            Status = outcome.Status, Code = outcome.Code, Message = outcome.Message,
            CompletedAt = DateTimeOffset.UtcNow.ToString("O")
        };
        using var connection = Open();
        using var command = connection.CreateCommand();
        command.CommandText = """
            UPDATE operations SET status=$status,completed_at=$completed,code=$code,message=$message
            WHERE operation_id=$id AND status='pending' AND submission_id IS $submission;
            """;
        command.Parameters.AddWithValue("$status", completed.Status);
        command.Parameters.AddWithValue("$completed", completed.CompletedAt);
        command.Parameters.AddWithValue("$code", (object?)completed.Code ?? DBNull.Value);
        command.Parameters.AddWithValue("$message", completed.Message);
        command.Parameters.AddWithValue("$id", completed.OperationId.ToString("D"));
        command.Parameters.AddWithValue("$submission", (object?)operation.SubmissionId?.ToString("D") ?? DBNull.Value);
        if (command.ExecuteNonQuery() != 1) throw AgentException.Unavailable("journal_unavailable");
        return Get(operation.OperationId);
    }
    public Operation Get(Guid id)
    {
        using var connection = Open();
        using var command = connection.CreateCommand();
        command.CommandText = "SELECT * FROM operations WHERE operation_id=$id;";
        command.Parameters.AddWithValue("$id", id.ToString("D"));
        using var reader = command.ExecuteReader();
        if (!reader.Read()) throw AgentException.NotFound();
        return Read(reader);
    }
    public OperationPage List(Guid? user, int limit, string? cursor)
    {
        Contract.ValidatePage("", limit, cursor);
        var context = CursorProtector.Context(user?.ToString("D") ?? "", limit.ToString());
        var after = cursor is null ? 0 : cursors.Unprotect(cursor, "operations", context).After;
        using var connection = Open();
        using var command = connection.CreateCommand();
        command.CommandText = """
            SELECT * FROM operations WHERE ($user IS NULL OR user_id=$user) AND sequence>$after
            ORDER BY sequence LIMIT $limit;
            """;
        command.Parameters.AddWithValue("$user", (object?)user?.ToString("D") ?? DBNull.Value);
        command.Parameters.AddWithValue("$after", after);
        command.Parameters.AddWithValue("$limit", limit + 1);
        using var reader = command.ExecuteReader();
        var items = new List<Operation>();
        string? next = null;
        long last = 0;
        while (reader.Read())
        {
            if (items.Count == limit)
            {
                next = cursors.Protect(new("operations", context, cursors.Expiry, After: last));
                break;
            }
            items.Add(Read(reader));
            last = reader.GetInt64(reader.GetOrdinal("sequence"));
        }
        return new(items, next);
    }
    private static Operation Read(SqliteDataReader reader)
    {
        string Value(string name) => reader.GetString(reader.GetOrdinal(name));
        string? Optional(string name) => reader.IsDBNull(reader.GetOrdinal(name)) ? null : Value(name);
        Guid? OptionalId(string name) => Optional(name) is { } value ? Guid.Parse(value) : null;
        var result = new Operation(Guid.Parse(Value("operation_id")), Guid.Parse(Value("user_id")),
            Guid.Parse(Value("actor_id")), Value("action"), Value("status"),
            JsonSerializer.Deserialize<string[]>(Value("attribute_names"), Contract.Json)!,
            Value("started_at"), Optional("completed_at"), Optional("code"), Value("message"), Optional("domain_controller"),
            OptionalId("approval_request_id"), OptionalId("requester_id"), OptionalId("approver_id"), OptionalId("submission_id"));
        // A pending durable record is not evidence of a failed write, even before recovery.
        return result.Status == "pending" ? Indeterminate(result) : result;
    }
    public static Operation Indeterminate(Operation operation) => operation with
    {
        Status = "unknown", Code = WriteOutcome.Unknown.Code, Message = WriteOutcome.Unknown.Message
    };
}

public sealed record WriteOutcome(string Status, string? Code, string Message)
{
    public static readonly WriteOutcome Success = new("succeeded", null, "The operation succeeded.");
    public static readonly WriteOutcome Rejected = new("failed", "directory_rejected", "The directory rejected the operation.");
    public static readonly WriteOutcome NotSubmitted = new("failed", "write_not_submitted",
        "The write was not submitted. Reload and review the user before another operation.");
    public static readonly WriteOutcome Unknown = new("unknown", "outcome_unknown",
        "The outcome is unknown. Inspect the directory before another operation.");
}
