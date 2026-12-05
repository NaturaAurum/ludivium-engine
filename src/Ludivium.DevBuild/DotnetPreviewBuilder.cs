using System.Collections.Immutable;
using System.Diagnostics;

namespace Ludivium.DevBuild;

internal sealed class DotnetPreviewBuilder : IDisposable
{
    private readonly List<string> retiredWorkspaces = [];
    private string workspace = CreateWorkspace();
    private readonly string projectFile;
    private readonly string dotnetPath;
    private readonly string relativeManifest;
    private readonly string assemblyName;
    private readonly string webPrefix;
    private ImmutableDictionary<string, FileContents> staged = ImmutableDictionary<string, FileContents>.Empty;
    private ImmutableDictionary<string, FileContents> restored = ImmutableDictionary<string, FileContents>.Empty;
    private DateTime lastBuildFinished;
    private bool previousFailed;

    internal DotnetPreviewBuilder(string projectFile, string assemblyName, string webPrefix, string dotnetPath)
    {
        this.projectFile = projectFile;
        this.dotnetPath = dotnetPath;
        this.assemblyName = assemblyName;
        this.webPrefix = webPrefix;
        string projectDirectory = Path.GetDirectoryName(projectFile)!;
        relativeManifest = Path.Combine(projectDirectory, "bin", "Debug", "net11.0",
            assemblyName + ".staticwebassets.runtime.json");
    }

    internal async Task BuildAsync(
        ProjectInputs inputs, Action<string> report, Action<bool, bool, double> started,
        CancellationToken stopping)
    {
        stopping.ThrowIfCancellationRequested();
        long stageStart = Stopwatch.GetTimestamp();
        bool rebuild;
        try
        {
            rebuild = Stage(inputs);
        }
        catch (Exception stagingError) when (stagingError is IOException or UnauthorizedAccessException)
        {
            ResetWorkspace();
            throw;
        }

        // Stage before MSBuild runs and never write into this tree until it exits. A
        // late editor save cannot become older than intermediate output from this build.
        var restoreInputs = inputs.Code.Where(pair => NeedsRestore(pair.Key)).ToImmutableDictionary();
        bool restore = lastBuildFinished == default ||
            ProjectInputs.Differences(restored, restoreInputs).Any();
        var startInfo = new ProcessStartInfo(dotnetPath)
        {
            WorkingDirectory = workspace,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
            UseShellExecute = false
        };
        // SDK 11 treats even an explicit RunAOTCompilation=false as a change
        // from the runtime pack default (empty) and relinks the native WASM.
        foreach (string arg in (string[])["build", "./" + projectFile, "-c", "Debug", "-nologo", "-v:minimal",
                    "-p:UseMonoRuntime=true", "-p:WasmEnableThreads=false", "-p:RunAOTCompilation=", "-p:PublishTrimmed=false"])
            startInfo.ArgumentList.Add(arg);
        if (!restore)
            startInfo.ArgumentList.Add("--no-restore");
        if (rebuild)
            startInfo.ArgumentList.Add("--no-incremental");

        string? error = null;
        void ReportLine(object sender, DataReceivedEventArgs e)
        {
            if (string.IsNullOrWhiteSpace(e.Data))
                return;

            string line = e.Data.Replace(workspace + Path.DirectorySeparatorChar, "", StringComparison.Ordinal);
            if (line.Contains("error ", StringComparison.OrdinalIgnoreCase))
                Interlocked.CompareExchange(ref error, line.Trim(), null);
            report(line);
        }

        using var process = new Process { StartInfo = startInfo };
        process.OutputDataReceived += ReportLine;
        process.ErrorDataReceived += ReportLine;
        previousFailed = true;
        started(restore, rebuild, Stopwatch.GetElapsedTime(stageStart).TotalMilliseconds);
        if (!process.Start())
            throw new IOException("Could not start dotnet build.");

        process.BeginOutputReadLine();
        process.BeginErrorReadLine();
        try
        {
            await process.WaitForExitAsync(stopping);
        }
        catch (OperationCanceledException)
        {
            try
            {
                if (!process.HasExited)
                    process.Kill(entireProcessTree: true);
            }
            catch (InvalidOperationException) when (process.HasExited) { }

            await process.WaitForExitAsync();
            throw;
        }
        finally
        {
            lastBuildFinished = DateTime.UtcNow;
        }

        if (process.ExitCode != 0)
        {
            // A signal can leave a child finishing against this tree. A subsequent
            // build must never reuse that child's working directory or outputs.
            if (process.ExitCode >= 128)
                ResetWorkspace();
            throw new IOException(error ?? $"dotnet build exited with code {process.ExitCode}.");
        }

        restored = restoreInputs;
        previousFailed = false;
    }

    internal ImmutableDictionary<string, FileContents> CaptureArtifacts(ProjectInputs inputs) =>
        WasmArtifacts.Capture(Path.Combine(workspace, relativeManifest), assemblyName, webPrefix, inputs);

    private bool Stage(ProjectInputs inputs)
    {
        var files = inputs.Code.AddRange(inputs.Assets);
        string[] changed = ProjectInputs.Differences(staged, files).ToArray();
        bool rebuild = previousFailed;
        foreach (string path in changed.Where(path => !files.ContainsKey(path)))
        {
            string destination = Path.Combine(workspace, path);
            File.Delete(destination);
            RemoveEmptyParents(Path.GetDirectoryName(destination)!);
            rebuild |= staged.ContainsKey(path) && !IsWebFile(path);
        }

        foreach (string path in changed.Where(files.ContainsKey))
        {
            string destination = Path.Combine(workspace, path);
            Directory.CreateDirectory(Path.GetDirectoryName(destination)!);
            File.WriteAllBytes(destination, files[path].Bytes.AsSpan());
            if (!IsWebFile(path) && File.GetLastWriteTimeUtc(destination) <= lastBuildFinished)
                rebuild = true;
        }

        staged = files;
        return rebuild;
    }

    private void ResetWorkspace()
    {
        string next = CreateWorkspace();
        retiredWorkspaces.Add(workspace);
        workspace = next;
        staged = ImmutableDictionary<string, FileContents>.Empty;
        restored = ImmutableDictionary<string, FileContents>.Empty;
        lastBuildFinished = default;
        previousFailed = false;
    }

    private bool IsWebFile(string path) => path.StartsWith(webPrefix, StringComparison.Ordinal);

    private bool NeedsRestore(string path) =>
        !IsWebFile(path) && !path.EndsWith(".cs", StringComparison.OrdinalIgnoreCase);

    private void RemoveEmptyParents(string path)
    {
        while (path != workspace && !Directory.EnumerateFileSystemEntries(path).Any())
        {
            Directory.Delete(path);
            path = Path.GetDirectoryName(path)!;
        }
    }

    private static string CreateWorkspace() => Directory.CreateTempSubdirectory("ludivium-59-build-").FullName;

    public void Dispose()
    {
        foreach (string path in retiredWorkspaces.Append(workspace))
            Directory.Delete(path, recursive: true);
    }
}
