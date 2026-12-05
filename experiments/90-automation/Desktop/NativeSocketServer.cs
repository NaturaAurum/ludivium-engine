#if LUDIVIUM_AUTOMATION
using System;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Net;
using System.Net.Sockets;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using Ludivium.Automation;
using Ludivium.Baseline;

namespace Ludivium.Baseline.Desktop;

/// <summary>
/// Loopback-only (127.0.0.1) JSONL socket server for the Debug automation host.
/// Transport threads only enqueue commands; game state mutations happen strictly
/// on the single main game-loop thread at tick boundaries (ADR-009).
/// </summary>
internal static class NativeSocketServer
{
    public static int Run(string[] args)
    {
        string? sessionFile = null;
        string stepMode = "manual";
        bool requireAuth = true;
        string? faultDropCmd = Environment.GetEnvironmentVariable("LUDIVIUM_FAULT_DROP_BEFORE_REPLY");

        for (int i = 0; i < args.Length; i++)
        {
            switch (args[i])
            {
                case "--session-file" when i + 1 < args.Length:
                    sessionFile = args[++i];
                    break;
                case "--mode" when i + 1 < args.Length:
                    stepMode = args[++i];
                    break;
                case "--no-auth":
                    requireAuth = false;
                    break;
            }
        }

        if (stepMode is not ("manual" or "realtime"))
        {
            Console.Error.WriteLine($"Invalid --mode '{stepMode}'. Expected 'manual' or 'realtime'.");
            return 2;
        }
        if (requireAuth && string.IsNullOrEmpty(sessionFile))
        {
            Console.Error.WriteLine("--session-file is required when auth is enabled (tokens are never printed to stdout).");
            return 2;
        }

        var session = new BaselineGameSession(0);
        using var wakeSignal = new ManualResetEventSlim(false);
        var hostInfo = new AutomationHostInfo(
            Transport: "native-socket",
            Host: "desktop-coreclr",
            BuildKind: "debug",
            StepMode: stepMode,
            CaptureAvailable: false,
            DomMirrorAvailable: false);

        var dispatcher = new AutomationDispatcher(session, hostInfo, () => wakeSignal.Set());
        var token = requireAuth ? Convert.ToHexStringLower(RandomNumberGenerator.GetBytes(32)) : "";
        byte[] expectedTokenBytes = Encoding.UTF8.GetBytes(token);

        using var cts = new CancellationTokenSource();
        Console.CancelKeyPress += (_, e) =>
        {
            e.Cancel = true;
            cts.Cancel();
            wakeSignal.Set();
        };
        AppDomain.CurrentDomain.ProcessExit += (_, _) =>
        {
            cts.Cancel();
            wakeSignal.Set();
        };

        var listener = new TcpListener(IPAddress.Loopback, 0);
        listener.Start();
        int port = ((IPEndPoint)listener.LocalEndpoint).Port;

        string sessionJson = string.Format(
            CultureInfo.InvariantCulture,
            "{{\"host\":\"127.0.0.1\",\"port\":{0},\"token\":\"{1}\",\"auth\":{2},\"stepMode\":\"{3}\",\"pid\":{4}}}",
            port,
            token,
            requireAuth ? "true" : "false",
            stepMode,
            Environment.ProcessId);

        if (!string.IsNullOrEmpty(sessionFile))
        {
            WriteOwnerOnlyFile(sessionFile, sessionJson + "\n");
        }

        // Stdout reports only non-secret endpoint metadata (never the token).
        string publicJson = string.Format(
            CultureInfo.InvariantCulture,
            "{{\"host\":\"127.0.0.1\",\"port\":{0},\"auth\":{1},\"stepMode\":\"{2}\",\"pid\":{3}}}",
            port,
            requireAuth ? "true" : "false",
            stepMode,
            Environment.ProcessId);

        Console.WriteLine(publicJson);
        Console.Out.Flush();

        // Background accept/transport task: never touches BaselineGameSession directly.
        var acceptTask = Task.Run(async () =>
        {
            try
            {
                while (!cts.IsCancellationRequested)
                {
                    TcpClient client;
                    try
                    {
                        client = await listener.AcceptTcpClientAsync(cts.Token);
                    }
                    catch (OperationCanceledException)
                    {
                        break;
                    }
                    catch (ObjectDisposedException)
                    {
                        break;
                    }

                    _ = HandleClientAsync(client, dispatcher, requireAuth, expectedTokenBytes, faultDropCmd, cts.Token);
                }
            }
            catch (Exception ex) when (!cts.IsCancellationRequested)
            {
                Console.Error.WriteLine($"Accept loop error: {ex.Message}");
            }
        }, cts.Token);

        // Single-threaded game loop on the main thread (ADR-009).
        var clock = new ExactRationalClock();
        long prevTs = Stopwatch.GetTimestamp();
        try
        {
            while (!cts.IsCancellationRequested)
            {
                if (stepMode == "realtime")
                {
                    long nowTs = Stopwatch.GetTimestamp();
                    long deltaNs = (long)Stopwatch.GetElapsedTime(prevTs, nowTs).TotalNanoseconds;
                    prevTs = nowTs;
                    int ticks = clock.ConsumeDeltaNs(deltaNs);
                    for (int i = 0; i < ticks; i++)
                    {
                        session.StepTicks(1, out _);
                        dispatcher.DrainAtTickBoundary();
                    }
                    dispatcher.DrainAtTickBoundary();
                    wakeSignal.Wait(2, cts.Token);
                    wakeSignal.Reset();
                }
                else
                {
                    dispatcher.DrainAtTickBoundary();
                    int waitMs = dispatcher.HasPendingWork ? 2 : 25;
                    wakeSignal.Wait(waitMs, cts.Token);
                    wakeSignal.Reset();
                }
            }
        }
        catch (OperationCanceledException)
        {
            // Normal shutdown
        }
        finally
        {
            listener.Stop();
            try { acceptTask.Wait(500); } catch { /* ignore */ }
        }

        return 0;
    }

    private static async Task HandleClientAsync(
        TcpClient client,
        AutomationDispatcher dispatcher,
        bool requireAuth,
        byte[] expectedTokenBytes,
        string? faultDropCmd,
        CancellationToken ct)
    {
        using (client)
        {
            client.NoDelay = true;
            await using var stream = client.GetStream();
            using var reader = new StreamReader(stream, Encoding.UTF8, detectEncodingFromByteOrderMarks: false, bufferSize: 8192, leaveOpen: true);
            await using var writer = new StreamWriter(stream, new UTF8Encoding(encoderShouldEmitUTF8Identifier: false), bufferSize: 8192, leaveOpen: true)
            {
                AutoFlush = true,
                NewLine = "\n",
            };

            while (!ct.IsCancellationRequested)
            {
                string? line;
                try
                {
                    line = await reader.ReadLineAsync(ct);
                }
                catch
                {
                    break;
                }

                if (line is null)
                    break;
                if (string.IsNullOrWhiteSpace(line))
                    continue;

                if (requireAuth && !IsAuthorized(line, expectedTokenBytes, out string reqId))
                {
                    string unauth = $"{{\"v\":1,\"id\":{JsonSerializer.Serialize(reqId)},\"ok\":false,\"tick\":null,\"error\":{{\"code\":\"UNAUTHORIZED\",\"stage\":\"auth\",\"tick\":null,\"message\":\"missing or invalid session token\"}},\"meta\":{{\"transport\":\"native-socket\",\"host\":\"desktop-coreclr\",\"elapsedMs\":0,\"captureAvailable\":false,\"domMirrorAvailable\":false}}}}";
                    await writer.WriteLineAsync(unauth);
                    continue;
                }

                string? cmdName = TryPeekCmd(line);
                string reply = await dispatcher.EnqueueCommandAsync(line);

                // Experiment-only fault injection for S10 OUTCOME_UNKNOWN verification:
                // execute the command, then close the TCP connection before returning the reply.
                if (!string.IsNullOrEmpty(faultDropCmd) && string.Equals(cmdName, faultDropCmd, StringComparison.Ordinal))
                {
                    client.Close();
                    return;
                }

                try
                {
                    await writer.WriteLineAsync(reply);
                }
                catch
                {
                    break;
                }
            }
        }
    }

    private static bool IsAuthorized(string rawJson, byte[] expectedTokenBytes, out string reqId)
    {
        reqId = "";
        try
        {
            using var doc = JsonDocument.Parse(rawJson);
            var root = doc.RootElement;
            if (root.ValueKind != JsonValueKind.Object)
                return false;
            if (root.TryGetProperty("id", out var idEl) && idEl.ValueKind == JsonValueKind.String)
                reqId = idEl.GetString() ?? "";
            if (!root.TryGetProperty("token", out var tokEl) || tokEl.ValueKind != JsonValueKind.String)
                return false;
            byte[] provided = Encoding.UTF8.GetBytes(tokEl.GetString() ?? "");
            return provided.Length == expectedTokenBytes.Length &&
                   CryptographicOperations.FixedTimeEquals(provided, expectedTokenBytes);
        }
        catch
        {
            return false;
        }
    }

    private static void WriteOwnerOnlyFile(string targetPath, string content)
    {
        string fullPath = Path.GetFullPath(targetPath);
        string? dir = Path.GetDirectoryName(fullPath);
        if (!string.IsNullOrEmpty(dir))
            Directory.CreateDirectory(dir);
        if (new FileInfo(fullPath).LinkTarget is not null)
            throw new IOException($"Refusing to write session file through symlink: {fullPath}");

        string tmpPath = $"{fullPath}.tmp.{Guid.NewGuid():N}";
        var options = new FileStreamOptions
        {
            Mode = FileMode.CreateNew,
            Access = FileAccess.Write,
            Share = FileShare.None,
        };
        if (!OperatingSystem.IsWindows())
        {
            options.UnixCreateMode = UnixFileMode.UserRead | UnixFileMode.UserWrite;
        }

        try
        {
            using (var fs = new FileStream(tmpPath, options))
            using (var writer = new StreamWriter(fs, new UTF8Encoding(encoderShouldEmitUTF8Identifier: false)))
            {
                writer.Write(content);
                writer.Flush();
            }
            File.Move(tmpPath, fullPath, overwrite: true);
        }
        catch
        {
            try { File.Delete(tmpPath); } catch { /* ignore */ }
            throw;
        }
    }

    private static string? TryPeekCmd(string rawJson)
    {
        try
        {
            using var doc = JsonDocument.Parse(rawJson);
            if (doc.RootElement.ValueKind == JsonValueKind.Object &&
                doc.RootElement.TryGetProperty("cmd", out var cmdEl) &&
                cmdEl.ValueKind == JsonValueKind.String)
            {
                return cmdEl.GetString();
            }
        }
        catch
        {
            // Let dispatcher report INVALID_ARGS
        }
        return null;
    }
}
#endif
