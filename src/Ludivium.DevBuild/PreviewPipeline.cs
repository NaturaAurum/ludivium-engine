using System.Diagnostics;
using System.Text.Json;
using System.Threading.Channels;

namespace Ludivium.DevBuild;

internal enum BuildStage
{
    Change, BuildStarted, BuildOutput, BuildSucceeded, BuildFailed, ArtifactsRejected,
    Activated, Unchanged, Superseded, Cancelled, WatcherError
}

internal enum PreviewRefresh { Reload, Assets }

internal sealed record BuildEvent(
    BuildStage Stage, long Generation, DateTimeOffset Time,
    string? Message = null, double? BuildMs = null, double? ArtifactMs = null,
    bool? Restore = null, bool? Rebuild = null, double? StagingMs = null,
    PreviewRefresh? Refresh = null, long? CodeRevision = null, long? AssetRevision = null);

/// <summary>
/// A single dev-host session. Consumers observe diagnostics independently of the
/// current successful snapshot and may retain that snapshot while serving it.
/// </summary>
internal sealed class PreviewPipeline : IAsyncDisposable
{
    private readonly object gate = new();
    private readonly Channel<BuildEvent> events = Channel.CreateBounded<BuildEvent>(
        new BoundedChannelOptions(512) { FullMode = BoundedChannelFullMode.DropOldest });
    private readonly SemaphoreSlim wake = new(0, 1);
    private readonly CancellationTokenSource stopping = new();
    private readonly string root;
    private readonly string webPrefix;
    private readonly TimeSpan debounce;
    private readonly Func<string, bool> isLiveAsset;
    private readonly FileSystemWatcher watcher;
    private readonly Task worker;

    private long generation;
    private long? pending;
    private long lastRequest;
    private bool closed;
    private ProjectInputs? activeInputs;
    private PreviewArtifacts? current;

    internal PreviewPipeline(string root, string projectFile, string assemblyName,
        Func<string, bool> isLiveAsset, TimeSpan? debounce = null, string dotnetPath = "dotnet")
    {
        this.root = Path.GetFullPath(root);
        string fullProjectPath = Path.GetFullPath(projectFile, this.root);
        projectFile = ProjectInputs.RelativePath(this.root, fullProjectPath);
        if (!File.Exists(fullProjectPath) || projectFile.StartsWith("../", StringComparison.Ordinal))
            throw new ArgumentException("The preview project file must be within the source root.", nameof(projectFile));

        webPrefix = ProjectInputs.RelativePath(this.root,
            Path.Combine(Path.GetDirectoryName(fullProjectPath)!, "wwwroot")) + "/";
        this.debounce = debounce ?? TimeSpan.FromMilliseconds(60);
        ArgumentOutOfRangeException.ThrowIfLessThan(this.debounce, TimeSpan.Zero);
        this.isLiveAsset = isLiveAsset;
        watcher = new FileSystemWatcher(this.root)
        {
            IncludeSubdirectories = true,
            NotifyFilter = NotifyFilters.LastWrite | NotifyFilters.Size |
                NotifyFilters.FileName | NotifyFilters.DirectoryName
        };
        watcher.Changed += OnFileChanged;
        watcher.Created += OnFileChanged;
        watcher.Deleted += OnFileChanged;
        watcher.Renamed += (_, e) =>
        {
            if (!Ignored(e.FullPath) || !Ignored(e.OldFullPath))
                Retry();
        };
        watcher.Error += (_, e) =>
        {
            Report(BuildStage.WatcherError, 0, e.GetException().Message);
            Retry();
        };
        watcher.EnableRaisingEvents = true;
        Retry();
        worker = Task.Run(() => RunAsync(projectFile, assemblyName, dotnetPath, stopping.Token));
    }

    internal PreviewArtifacts? Current => Volatile.Read(ref current);
    internal ChannelReader<BuildEvent> Events => events.Reader;

    internal void Retry()
    {
        lock (gate)
        {
            if (closed)
                return;

            pending = ++generation;
            lastRequest = Stopwatch.GetTimestamp();
            if (wake.CurrentCount == 0)
                wake.Release();
        }
    }

    // Invalidate both the pending request and any result still being produced.
    // Let the SDK drain so its incremental outputs and shared compiler can be reused.
    internal void Cancel()
    {
        lock (gate)
        {
            if (closed)
                return;

            pending = null;
            Report(BuildStage.Cancelled, generation++);
        }
    }

    private bool Ignored(string path) => ProjectInputs.IsIgnored(ProjectInputs.RelativePath(root, path));

    private void OnFileChanged(object sender, FileSystemEventArgs e)
    {
        if (!Ignored(e.FullPath))
            Retry();
    }

    private async Task<long> NextRequestAsync(CancellationToken token)
    {
        while (true)
        {
            await wake.WaitAsync(token);
            while (true)
            {
                TimeSpan quietTime;
                lock (gate)
                {
                    if (pending is not long next)
                        break;

                    quietTime = debounce - Stopwatch.GetElapsedTime(lastRequest);
                    if (quietTime <= TimeSpan.Zero)
                    {
                        pending = null;
                        return next;
                    }
                }

                await Task.Delay(quietTime, token);
            }
        }
    }

    private async Task RunAsync(string projectFile, string assemblyName, string dotnetPath, CancellationToken token)
    {
        try
        {
            using var builder = new DotnetPreviewBuilder(projectFile, assemblyName, webPrefix, dotnetPath);
            while (true)
            {
                long request = await NextRequestAsync(token);
                await ProcessAsync(request, builder, token);
            }
        }
        catch (OperationCanceledException) when (token.IsCancellationRequested) { }
        finally
        {
            events.Writer.TryComplete();
        }
    }

    private async Task ProcessAsync(long request, DotnetPreviewBuilder builder, CancellationToken token)
    {
        bool artifactsStarted = false;
        double buildMs = 0;
        try
        {
            ProjectInputs inputs = ProjectInputs.Capture(root, webPrefix, isLiveAsset);
            bool codeChanged = activeInputs is null || ProjectInputs.Differences(activeInputs.Code, inputs.Code).Any();
            bool assetsChanged = activeInputs is null || ProjectInputs.Differences(activeInputs.Assets, inputs.Assets).Any();
            if (DiscardIfSuperseded(request))
                return;
            if (!codeChanged && !assetsChanged)
            {
                Report(BuildStage.Unchanged, request);
                return;
            }

            Report(BuildStage.Change, request);
            if (codeChanged)
            {
                long buildStart = 0;
                await builder.BuildAsync(inputs, line => Report(BuildStage.BuildOutput, request, line),
                    (restore, rebuild, stagingMs) =>
                    {
                        buildStart = Stopwatch.GetTimestamp();
                        events.Writer.TryWrite(new(BuildStage.BuildStarted, request, DateTimeOffset.UtcNow,
                            Restore: restore, Rebuild: rebuild, StagingMs: stagingMs));
                    }, token);
                buildMs = Stopwatch.GetElapsedTime(buildStart).TotalMilliseconds;
                if (DiscardIfSuperseded(request))
                    return;
                events.Writer.TryWrite(new(BuildStage.BuildSucceeded, request, DateTimeOffset.UtcNow, BuildMs: buildMs));
            }

            artifactsStarted = true;
            long artifactStart = Stopwatch.GetTimestamp();
            var files = codeChanged
                ? builder.CaptureArtifacts(inputs)
                : WasmArtifacts.WithAssets(current!.Files, activeInputs!.Assets.Keys, inputs.Assets, webPrefix);
            var candidate = new PreviewArtifacts(codeChanged ? request : current!.CodeRevision,
                assetsChanged ? request : current!.AssetRevision, files);

            // Native notifications can be late. Recheck content before activation,
            // then commit under the same gate used for watch and cancel requests.
            ProjectInputs latest = ProjectInputs.Capture(root, webPrefix, isLiveAsset);
            lock (gate)
            {
                if (ProjectInputs.Differences(inputs.Code, latest.Code).Any() ||
                    ProjectInputs.Differences(inputs.Assets, latest.Assets).Any())
                {
                    if (request == generation)
                        Retry();
                }
                if (DiscardIfSuperseded(request))
                    return;

                activeInputs = inputs;
                Volatile.Write(ref current, candidate);
                events.Writer.TryWrite(new(BuildStage.Activated, request, DateTimeOffset.UtcNow,
                    BuildMs: buildMs, ArtifactMs: Stopwatch.GetElapsedTime(artifactStart).TotalMilliseconds,
                    Refresh: codeChanged ? PreviewRefresh.Reload : PreviewRefresh.Assets,
                    CodeRevision: candidate.CodeRevision, AssetRevision: candidate.AssetRevision));
            }
        }
        catch (Exception error) when (error is IOException or InvalidDataException or UnauthorizedAccessException or
            System.ComponentModel.Win32Exception or JsonException or KeyNotFoundException or
            InvalidOperationException or ArgumentOutOfRangeException or FormatException)
        {
            lock (gate)
            {
                if (!DiscardIfSuperseded(request))
                    Report(artifactsStarted ? BuildStage.ArtifactsRejected : BuildStage.BuildFailed,
                        request, error.Message);
            }
        }
    }

    private bool DiscardIfSuperseded(long request)
    {
        lock (gate)
        {
            if (request == generation && !closed)
                return false;

            Report(BuildStage.Superseded, request);
            return true;
        }
    }

    private void Report(BuildStage stage, long request, string? message = null) =>
        events.Writer.TryWrite(new(stage, request, DateTimeOffset.UtcNow, message));

    public async ValueTask DisposeAsync()
    {
        bool dispose;
        lock (gate)
        {
            dispose = !closed;
            closed = true;
        }

        if (dispose)
        {
            watcher.Dispose();
            stopping.Cancel();
        }

        try
        {
            await worker;
        }
        finally
        {
            if (dispose)
            {
                stopping.Dispose();
                wake.Dispose();
            }
        }
    }
}
