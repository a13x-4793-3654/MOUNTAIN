using System.Net;
using System.Security.Authentication;
using System.Security.Cryptography;
using Microsoft.AspNetCore.Server.Kestrel.Core;
using Microsoft.AspNetCore.Server.Kestrel.Https;
using Mountain.DirectoryAgent;

try
{
    var builder = WebApplication.CreateBuilder(new WebApplicationOptions
    {
        Args = args,
        ContentRootPath = AppContext.BaseDirectory
    });
    builder.Configuration.AddJsonFile("appsettings.Local.json", optional: false, reloadOnChange: false);
    var options = builder.Configuration.GetRequiredSection("DirectoryAgent").Get<AgentOptions>()
        ?? throw new InvalidOperationException("Directory-agent configuration is required.");
    options.Validate();
    if (builder.Configuration.GetSection("Kestrel:Endpoints").GetChildren().Any())
        throw new InvalidOperationException("Additional Kestrel endpoints are not permitted.");
    using var serverCertificate = CertificateTrust.LoadServer(options);
    var key = ProtectedJournalDirectory.OpenKey(options.JournalDirectory);
    using var instanceLock = new FileStream(Path.Combine(options.JournalDirectory, "agent.lock"),
        FileMode.OpenOrCreate, FileAccess.ReadWrite, FileShare.None);
    var cursors = new CursorProtector(key);
    var journal = new SqliteOperationJournal(Path.Combine(options.JournalDirectory, "operations.db"), key, cursors);
    builder.Host.UseWindowsService(config => config.ServiceName = "MountainDirectoryAgent");
    builder.Logging.ClearProviders();
    builder.Logging.AddEventLog(config => config.SourceName = "MountainDirectoryAgent");
    builder.Logging.AddFilter("Microsoft.AspNetCore", LogLevel.None);
    builder.Logging.AddFilter("Microsoft.Hosting", LogLevel.None);
    builder.Logging.SetMinimumLevel(LogLevel.Warning);
    builder.WebHost.ConfigureKestrel(server =>
    {
        var validateClient = ClientCertificateDiagnostics.CreateValidator(
            server.ApplicationServices.GetRequiredService<ILoggerFactory>(), options.ClientCertificateSha256Allowlist);
        server.AddServerHeader = false;
        server.Limits.MaxRequestBodySize = Contract.MaxBodyBytes;
        server.Limits.MaxRequestLineSize = 32 * 1024;
        server.Limits.MaxConcurrentConnections = 100;
        server.Limits.RequestHeadersTimeout = TimeSpan.FromSeconds(15);
        server.Listen(IPAddress.Parse(options.ListenAddress), options.Port, endpoint =>
        {
            endpoint.Protocols = HttpProtocols.Http1AndHttp2;
            endpoint.UseHttps(https =>
            {
                https.ServerCertificate = serverCertificate;
                https.SslProtocols = SslProtocols.Tls12 | SslProtocols.Tls13;
                https.ClientCertificateMode = ClientCertificateMode.RequireCertificate;
                https.CheckCertificateRevocation = true;
                https.ClientCertificateValidation = validateClient;
            });
        });
    });
    builder.Services.AddSingleton(options);
    builder.Services.AddSingleton(cursors);
    builder.Services.AddSingleton(new SnapshotProtector(key, options));
    builder.Services.AddSingleton<IOperationJournal>(journal);
    builder.Services.AddSingleton<ILdapSessionFactory, NativeLdapSessionFactory>();
    builder.Services.AddSingleton<DcSelector>();
    builder.Services.AddSingleton<UserSearchStore>();
    builder.Services.AddSingleton<IDirectoryGateway, DirectoryGateway>();
    builder.Services.AddSingleton<OperationCoordinator>();
    var app = builder.Build();
    AgentApi.Map(app, options);
    try { await app.RunAsync(); }
    finally { CryptographicOperations.ZeroMemory(key); }
}
catch (Exception)
{
    Console.Error.WriteLine("Directory-agent startup or host failed. Verify protected configuration, certificates, journal access, and service prerequisites.");
    Environment.ExitCode = 1;
}
