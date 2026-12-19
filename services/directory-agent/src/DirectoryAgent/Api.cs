using System.Buffers;
using System.Globalization;
using System.Security.Cryptography;
using System.Security.Cryptography.X509Certificates;
using System.Text.Json;
using Microsoft.Data.Sqlite;

namespace Mountain.DirectoryAgent;

public static class ActorAuthorization
{
    public static Guid RequireActor(bool https, X509Certificate2? certificate, IEnumerable<string> allowlist,
        IReadOnlyList<string> actorHeaders)
    {
        // This is defense in depth AFTER Kestrel's required, chain-validated mutual TLS handshake.
        if (!https || certificate is null)
            throw new AgentException(401, "client_certificate_required", "A trusted client certificate is required.");
        if (!CertificateTrust.HasEku(certificate, "1.3.6.1.5.5.7.3.2") ||
            !allowlist.Contains(CertificateTrust.Fingerprint(certificate), StringComparer.OrdinalIgnoreCase) ||
            DateTime.UtcNow < certificate.NotBefore.ToUniversalTime() || DateTime.UtcNow >= certificate.NotAfter.ToUniversalTime())
            throw AgentException.Forbidden("client_certificate_denied");
        if (actorHeaders.Count != 1 || !Guid.TryParseExact(actorHeaders[0], "D", out var actor) || actor == Guid.Empty)
            throw new AgentException(400, "actor_id_required", "A valid MOUNTAIN actor identity is required.");
        return actor;
    }
}

public static class AgentApi
{
    public static void Map(WebApplication app, AgentOptions options)
    {
        app.Use(async (context, next) =>
        {
            context.Response.Headers.CacheControl = "no-store";
            context.Response.Headers.Pragma = "no-cache";
            try
            {
                context.Items["actor_id"] = ActorAuthorization.RequireActor(context.Request.IsHttps,
                    await context.Connection.GetClientCertificateAsync(),
                    options.ClientCertificateSha256Allowlist,
                    context.Request.Headers["X-Mountain-Actor-Id"].Select(v => v ?? "").ToArray());
                if (context.Request.ContentLength > Contract.MaxBodyBytes)
                    throw new AgentException(413, "request_too_large", "The request body is too large.");
                await next(context);
                if (context.Response.StatusCode == 404 && !context.Response.HasStarted)
                    await Error(context, AgentException.NotFound());
                else if (context.Response.StatusCode == 405 && !context.Response.HasStarted)
                    await Error(context, new AgentException(400, "invalid_method", "The HTTP method is not supported."));
            }
            catch (AgentException error) { await Error(context, error); }
            catch (BadHttpRequestException error)
            {
                await Error(context, new(error.StatusCode == 413 ? 413 : 400,
                    error.StatusCode == 413 ? "request_too_large" : "invalid_request", "The request could not be read."));
            }
            catch (JsonException) { await Error(context, AgentException.Validation()); }
            catch (OperationCanceledException) when (context.RequestAborted.IsCancellationRequested)
            {
                // Only body reads use request cancellation. Durably journaled writes finish independently.
                app.Logger.LogWarning("Directory request disconnected.");
            }
            catch (Exception error) when (error is SqliteException or IOException or UnauthorizedAccessException)
            {
                app.Logger.LogError("Directory persistence or transport is unavailable.");
                await Error(context, AgentException.Unavailable("service_unavailable"));
            }
            catch (Exception)
            {
                // Provider diagnostics can contain passwords, DNs, values, or server messages.
                app.Logger.LogError("Directory request failed; provider diagnostics suppressed.");
                await Error(context, AgentException.Unavailable());
            }
        });
        app.MapGet("/v1/status", (HttpContext context, IDirectoryGateway directory) =>
        {
            Query(context, []);
            return Json(directory.CheckAvailable());
        });
        app.MapGet("/v1/users", (HttpContext context, IDirectoryGateway directory) =>
        {
            Query(context, ["q", "limit", "cursor"]);
            var query = SingleQuery(context, "q") ?? "";
            var limit = Limit(context);
            var cursor = SingleQuery(context, "cursor");
            Contract.ValidatePage(query, limit, cursor);
            return Json(directory.Search(query, limit, cursor));
        });
        app.MapGet("/v1/users/{userId}", (string userId, HttpContext context, IDirectoryGateway directory) =>
        {
            Query(context, []);
            return Json(directory.Get(Id(userId)));
        });
        app.MapGet("/v1/users/by-sid/{sid}", (string sid, HttpContext context, IDirectoryGateway directory) =>
        {
            Query(context, []);
            return Json(directory.GetBySid(sid));
        });
        app.MapPost("/v1/users/{userId}/preview-attributes", async (string userId, HttpContext context, IDirectoryGateway directory) =>
        {
            Query(context, []);
            return Json(directory.Preview(Id(userId), await Body<PreviewAttributes>(context.Request)));
        });
        app.MapPost("/v1/users/{userId}/attributes", async (string userId, HttpContext context, OperationCoordinator coordinator) =>
        {
            Query(context, []);
            var request = await Body<UpdateAttributes>(context.Request);
            return Json(await coordinator.Execute(Actor(context), Id(userId), request));
        });
        app.MapPost("/v1/users/{userId}/password", async (string userId, HttpContext context, OperationCoordinator coordinator) =>
        {
            Query(context, []);
            var request = await Body<ResetPassword>(context.Request);
            return Json(await coordinator.Execute(Actor(context), Id(userId), request));
        });
        app.MapPost("/v1/users/{userId}/password/change", async (string userId, HttpContext context, OperationCoordinator coordinator) =>
        {
            Query(context, []);
            return Json(await coordinator.Execute(Actor(context), Id(userId), await Body<ChangePassword>(context.Request)));
        });
        app.MapPost("/v1/users/{userId}/rename", async (string userId, HttpContext context, OperationCoordinator coordinator) =>
        {
            Query(context, []);
            var request = await Body<RenameUser>(context.Request);
            return Json(await coordinator.Execute(Actor(context), Id(userId), request));
        });
        app.MapGet("/v1/operations", (HttpContext context, IOperationJournal journal) =>
        {
            Query(context, ["user_id", "limit", "cursor"]);
            var user = SingleQuery(context, "user_id");
            return Json(journal.List(user is null ? null : Id(user), Limit(context), SingleQuery(context, "cursor")));
        });
        app.MapGet("/v1/operations/{operationId}", (string operationId, HttpContext context, IOperationJournal journal) =>
        {
            Query(context, []);
            return Json(journal.Get(Id(operationId)));
        });
    }
    private static Guid Actor(HttpContext context) => (Guid)context.Items["actor_id"]!;
    private static Guid Id(string text) => Guid.TryParseExact(text, "D", out var guid) && guid != Guid.Empty
        ? guid : throw AgentException.Validation();
    private static int Limit(HttpContext context)
    {
        var value = SingleQuery(context, "limit");
        if (value is null) return 50;
        if (!int.TryParse(value, NumberStyles.None, CultureInfo.InvariantCulture, out var limit) || limit is < 1 or > 100)
            throw AgentException.Validation();
        return limit;
    }
    private static void Query(HttpContext context, string[] allowed)
    {
        if (context.Request.Query.Keys.Any(k => !allowed.Contains(k, StringComparer.Ordinal)) ||
            context.Request.Query.Any(k => k.Value.Count != 1))
            throw AgentException.Validation();
    }
    private static string? SingleQuery(HttpContext context, string name)
    {
        if (!context.Request.Query.TryGetValue(name, out var values)) return null;
        if (values.Count != 1) throw AgentException.Validation();
        return values[0];
    }
    private static IResult Json<T>(T value) =>
        Results.Bytes(ResponseJson.Serialize(value), "application/json; charset=utf-8");
    private static Task Error(HttpContext context, AgentException error)
    {
        if (context.Response.HasStarted) { context.Abort(); return Task.CompletedTask; }
        context.Response.StatusCode = error.Status;
        return context.Response.WriteAsJsonAsync(new ErrorEnvelope(new(error.Code, error.Message)), Contract.Json);
    }

    public static class ResponseJson
    {
        public static byte[] Serialize<T>(T value)
        {
            using var buffer = new BoundedBuffer();
            JsonSerializer.Serialize(buffer, value, Contract.Json);
            return buffer.ToArray();
        }

        private sealed class BoundedBuffer : MemoryStream
        {
            public override void Write(byte[] buffer, int offset, int count)
            {
                CheckSize(count);
                base.Write(buffer, offset, count);
            }
            public override void Write(ReadOnlySpan<byte> buffer)
            {
                CheckSize(buffer.Length);
                base.Write(buffer);
            }
            private void CheckSize(int count)
            {
                if (Length + count > Contract.MaxResponseBytes)
                    throw new AgentException(413, "directory_result_too_large",
                        "The full directory result exceeds the supported size.");
            }
        }
    }
    public static async Task<T> Body<T>(HttpRequest request) where T : class
    {
        if (request.ContentType?.Split(';', 2)[0].Trim().Equals("application/json", StringComparison.OrdinalIgnoreCase) != true ||
            request.Headers.ContainsKey("Content-Encoding"))
            throw new AgentException(400, "json_required", "An uncompressed JSON request is required.");
        var buffer = ArrayPool<byte>.Shared.Rent(16 * 1024);
        using var memory = new MemoryStream();
        try
        {
            while (true)
            {
                var read = await request.Body.ReadAsync(buffer.AsMemory(), request.HttpContext.RequestAborted);
                if (read == 0) break;
                if (memory.Length + read > Contract.MaxBodyBytes)
                    throw new AgentException(413, "request_too_large", "The request body is too large.");
                memory.Write(buffer, 0, read);
            }
            Contract.RejectComputedInputs(memory.GetBuffer().AsSpan(0, checked((int)memory.Length)));
            var parsed = JsonSerializer.Deserialize<T>(memory.GetBuffer().AsSpan(0, checked((int)memory.Length)), Contract.Json)
                ?? throw AgentException.Validation();
            if (parsed is Mutation mutation) Contract.Validate(mutation);
            else if (parsed is PreviewAttributes preview) Contract.Validate(preview);
            else throw AgentException.Validation();
            return parsed;
        }
        finally
        {
            CryptographicOperations.ZeroMemory(buffer);
            ArrayPool<byte>.Shared.Return(buffer);
            CryptographicOperations.ZeroMemory(memory.GetBuffer());
        }
    }
}
