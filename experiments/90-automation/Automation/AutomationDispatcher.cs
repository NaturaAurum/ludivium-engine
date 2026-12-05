using System;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.Diagnostics;
using System.Text.Json;
using System.Threading.Tasks;
using Ludivium.Baseline;

namespace Ludivium.Automation;

public sealed record AutomationHostInfo(
    string Transport,
    string Host,
    string BuildKind,
    string StepMode,
    bool CaptureAvailable,
    bool DomMirrorAvailable);

/// <summary>
/// Thread-safe command queue and tick-boundary dispatcher (ADR-009 compliant).
/// Transport threads only enqueue raw JSON requests; DrainAtTickBoundary runs
/// exclusively on the game loop thread between completed ticks.
/// </summary>
public sealed class AutomationDispatcher
{
    public const int ProtocolVersion = 1;

    private static readonly string[] SupportedCommands =
    [
        "session.hello",
        "scene.tree",
        "scene.snapshot",
        "scene.find",
        "state.snapshot",
        "input.enqueue",
        "sim.step",
        "sim.wait",
        "sim.reset",
        "screen.capture",
        "dom.mirror",
    ];

    private sealed class QueuedCommand(string rawJson, TaskCompletionSource<string> completion, long enqueuedTimestamp)
    {
        public string RawJson { get; } = rawJson;
        public TaskCompletionSource<string> Completion { get; } = completion;
        public long EnqueuedTimestamp { get; } = enqueuedTimestamp;
    }

    private sealed class PendingWait(
        string requestId,
        int? targetTick,
        string? targetNodeId,
        int? targetX,
        int? targetY,
        long deadlineTimestamp,
        long startedTimestamp,
        TaskCompletionSource<string> completion)
    {
        public string RequestId { get; } = requestId;
        public int? TargetTick { get; } = targetTick;
        public string? TargetNodeId { get; } = targetNodeId;
        public int? TargetX { get; } = targetX;
        public int? TargetY { get; } = targetY;
        public long DeadlineTimestamp { get; } = deadlineTimestamp;
        public long StartedTimestamp { get; } = startedTimestamp;
        public TaskCompletionSource<string> Completion { get; } = completion;
    }

    private readonly IGameInspectionHost _session;
    private readonly AutomationHostInfo _hostInfo;
    private readonly ConcurrentQueue<QueuedCommand> _queue = new();
    private readonly List<PendingWait> _pendingWaits = new();
    private readonly List<string> _completedDeferred = new();
    private readonly int _loopThreadId;
    private readonly Action? _onEnqueued;

    public AutomationDispatcher(
        IGameInspectionHost session,
        AutomationHostInfo hostInfo,
        Action? onEnqueued = null)
    {
        _session = session;
        _hostInfo = hostInfo;
        _loopThreadId = Environment.CurrentManagedThreadId;
        _onEnqueued = onEnqueued;
    }

    public bool HasPendingWork => !_queue.IsEmpty || _pendingWaits.Count > 0;

    /// <summary>
    /// Called by any transport thread (socket reader or browser callback).
    /// Never accesses game state directly.
    /// </summary>
    public Task<string> EnqueueCommandAsync(string rawJson)
    {
        var tcs = new TaskCompletionSource<string>(TaskCreationOptions.RunContinuationsAsynchronously);
        _queue.Enqueue(new QueuedCommand(rawJson, tcs, Stopwatch.GetTimestamp()));
        _onEnqueued?.Invoke();
        return tcs.Task;
    }

    /// <summary>
    /// Synchronous tick-boundary execution for single-threaded hosts (e.g. Browser WASM)
    /// when invoked directly on the game loop thread at a tick boundary.
    /// Returns the JSON response immediately, or empty string if a sim.wait is deferred.
    /// </summary>
    public string ExecuteDirectAtTickBoundary(string rawJson)
    {
        EnsureLoopThread();
        var tcs = new TaskCompletionSource<string>();
        ProcessSingleCommand(rawJson, Stopwatch.GetTimestamp(), tcs);
        EvaluatePendingWaits();
        if (tcs.Task.IsCompleted)
            return tcs.Task.Result;
        tcs.Task.ContinueWith(
            static (t, state) => ((List<string>)state!).Add(t.Result),
            _completedDeferred,
            TaskContinuationOptions.ExecuteSynchronously);
        return string.Empty;
    }

    /// <summary>
    /// Evaluates pending waits at a tick boundary and returns completed JSON responses (one per line).
    /// </summary>
    public string DrainDeferredResponses()
    {
        EnsureLoopThread();
        EvaluatePendingWaits();
        if (_completedDeferred.Count == 0)
            return string.Empty;
        string joined = string.Join('\n', _completedDeferred);
        _completedDeferred.Clear();
        return joined;
    }

    /// <summary>
    /// Must be called ONLY on the game loop thread at a tick boundary (after tick N finishes, before tick N+1).
    /// Fast path allocates zero bytes when idle.
    /// </summary>
    public void DrainAtTickBoundary()
    {
        if (_queue.IsEmpty && _pendingWaits.Count == 0)
            return;

        EnsureLoopThread();

        while (_queue.TryDequeue(out var item))
        {
            ProcessSingleCommand(item.RawJson, item.EnqueuedTimestamp, item.Completion);
            EvaluatePendingWaits();
        }

        EvaluatePendingWaits();
    }

    public void EvaluatePendingWaits()
    {
        if (_pendingWaits.Count == 0)
            return;

        EnsureLoopThread();
        long now = Stopwatch.GetTimestamp();
        for (int i = _pendingWaits.Count - 1; i >= 0; i--)
        {
            var wait = _pendingWaits[i];
            if (IsWaitSatisfied(wait))
            {
                _pendingWaits.RemoveAt(i);
                var elapsedMs = Stopwatch.GetElapsedTime(wait.StartedTimestamp).TotalMilliseconds;
                var result = SerializeElement(new SimWaitResult(_session.CurrentTick, true), AutomationJsonContext.Default.SimWaitResult);
                wait.Completion.TrySetResult(BuildOkResponse(wait.RequestId, _session.CurrentTick, result, elapsedMs));
            }
            else if (now >= wait.DeadlineTimestamp)
            {
                _pendingWaits.RemoveAt(i);
                var elapsedMs = Stopwatch.GetElapsedTime(wait.StartedTimestamp).TotalMilliseconds;
                wait.Completion.TrySetResult(BuildErrorResponse(
                    wait.RequestId,
                    _session.CurrentTick,
                    "TIMEOUT",
                    "wait",
                    _session.CurrentTick,
                    "wait condition not satisfied before timeout",
                    elapsedMs));
            }
        }
    }

    private bool IsWaitSatisfied(PendingWait wait)
    {
        if (wait.TargetTick.HasValue && _session.CurrentTick < wait.TargetTick.Value)
            return false;

        if (wait.TargetNodeId is not null)
        {
            var node = FindNode(_session.GetSceneTree().Root, wait.TargetNodeId, wait.TargetNodeId);
            if (node is null)
                return false;
            if (wait.TargetX.HasValue && node.X != wait.TargetX.Value)
                return false;
            if (wait.TargetY.HasValue && node.Y != wait.TargetY.Value)
                return false;
        }

        return true;
    }

    private void ProcessSingleCommand(string rawJson, long startedTimestamp, TaskCompletionSource<string> completion)
    {
        CommandRequest? req;
        try
        {
            req = JsonSerializer.Deserialize(rawJson, AutomationJsonContext.Default.CommandRequest);
        }
        catch (JsonException ex)
        {
            var elapsed = Stopwatch.GetElapsedTime(startedTimestamp).TotalMilliseconds;
            completion.TrySetResult(BuildErrorResponse("", _session.CurrentTick, "INVALID_ARGS", "protocol", _session.CurrentTick, $"invalid json: {ex.Message}", elapsed));
            return;
        }

        if (req is null)
        {
            var elapsed = Stopwatch.GetElapsedTime(startedTimestamp).TotalMilliseconds;
            completion.TrySetResult(BuildErrorResponse("", _session.CurrentTick, "INVALID_ARGS", "protocol", _session.CurrentTick, "empty request", elapsed));
            return;
        }

        string reqId = req.Id ?? "";
        if (req.V != ProtocolVersion)
        {
            var elapsed = Stopwatch.GetElapsedTime(startedTimestamp).TotalMilliseconds;
            completion.TrySetResult(BuildErrorResponse(reqId, _session.CurrentTick, "UNSUPPORTED_VERSION", "protocol", _session.CurrentTick, $"unsupported protocol version {req.V}", elapsed));
            return;
        }

        if (string.IsNullOrWhiteSpace(req.Cmd))
        {
            var elapsed = Stopwatch.GetElapsedTime(startedTimestamp).TotalMilliseconds;
            completion.TrySetResult(BuildErrorResponse(reqId, _session.CurrentTick, "INVALID_ARGS", "protocol", _session.CurrentTick, "missing cmd", elapsed));
            return;
        }

        switch (req.Cmd)
        {
            case "session.hello":
            {
                var hello = new HelloResult(ProtocolVersion, _hostInfo.BuildKind, _hostInfo.StepMode, _session.CurrentTick, SupportedCommands);
                var result = SerializeElement(hello, AutomationJsonContext.Default.HelloResult);
                CompleteOk(completion, reqId, result, startedTimestamp);
                break;
            }
            case "state.snapshot":
            {
                var snap = _session.GetStateSnapshot();
                var dto = new StateSnapshotResult(snap.Version, snap.Tick, snap.Seed, snap.X, snap.Y);
                var result = SerializeElement(dto, AutomationJsonContext.Default.StateSnapshotResult);
                CompleteOk(completion, reqId, result, startedTimestamp);
                break;
            }
            case "scene.tree":
            {
                if (TryGetOptionalString(req.Args, "format", out var fmt) && fmt != "json")
                {
                    CompleteError(completion, reqId, "INVALID_ARGS", "scene", _session.CurrentTick, $"scene.tree only supports format=json, got '{fmt}'", startedTimestamp);
                    break;
                }
                var tree = _session.GetSceneTree();
                var dto = new SceneTreeResult(ToDto(tree.Root));
                var result = SerializeElement(dto, AutomationJsonContext.Default.SceneTreeResult);
                CompleteOk(completion, reqId, result, startedTimestamp);
                break;
            }
            case "scene.snapshot":
            {
                if (!TryGetOptionalString(req.Args, "format", out var fmt) || fmt is not ("html" or "xml"))
                {
                    CompleteError(completion, reqId, "INVALID_ARGS", "scene", _session.CurrentTick, "scene.snapshot requires format 'html' or 'xml'", startedTimestamp);
                    break;
                }
                var tree = _session.GetSceneTree();
                string content = fmt == "html" ? SnapshotSerializer.ToHtml(tree) : SnapshotSerializer.ToXml(tree);
                var result = SerializeElement(new SceneSnapshotResult(fmt, content), AutomationJsonContext.Default.SceneSnapshotResult);
                CompleteOk(completion, reqId, result, startedTimestamp);
                break;
            }
            case "scene.find":
            {
                TryGetOptionalString(req.Args, "id", out var id);
                TryGetOptionalString(req.Args, "testId", out var testId);
                if (string.IsNullOrEmpty(id) && string.IsNullOrEmpty(testId))
                {
                    CompleteError(completion, reqId, "INVALID_ARGS", "scene", _session.CurrentTick, "scene.find requires 'id' or 'testId'", startedTimestamp);
                    break;
                }
                var found = FindNode(_session.GetSceneTree().Root, id, testId);
                if (found is null)
                {
                    CompleteError(completion, reqId, "NOT_FOUND", "scene", _session.CurrentTick, $"node not found (id={id ?? ""}, testId={testId ?? ""})", startedTimestamp);
                    break;
                }
                var result = SerializeElement(new SceneFindResult(ToDto(found)), AutomationJsonContext.Default.SceneFindResult);
                CompleteOk(completion, reqId, result, startedTimestamp);
                break;
            }
            case "input.enqueue":
            {
                if (req.Args is null || req.Args.Value.ValueKind != JsonValueKind.Object ||
                    !req.Args.Value.TryGetProperty("events", out var eventsEl) ||
                    eventsEl.ValueKind != JsonValueKind.Array)
                {
                    CompleteError(completion, reqId, "INVALID_ARGS", "input", _session.CurrentTick, "input.enqueue requires args.events array", startedTimestamp);
                    break;
                }

                InputEventArg[]? parsed;
                try
                {
                    parsed = JsonSerializer.Deserialize(eventsEl.GetRawText(), AutomationJsonContext.Default.InputEventArgArray);
                }
                catch (JsonException ex)
                {
                    CompleteError(completion, reqId, "INVALID_ARGS", "input", _session.CurrentTick, $"invalid events array: {ex.Message}", startedTimestamp);
                    break;
                }

                if (parsed is null || parsed.Length == 0)
                {
                    CompleteError(completion, reqId, "INVALID_ARGS", "input", _session.CurrentTick, "events array must be non-empty", startedTimestamp);
                    break;
                }

                var engineEvents = new EngineInputEvent[parsed.Length];
                for (int i = 0; i < parsed.Length; i++)
                {
                    if (parsed[i].Action is null)
                    {
                        CompleteError(completion, reqId, "INVALID_INPUT", "input", parsed[i].Tick, "action must be non-null", startedTimestamp);
                        return;
                    }
                    engineEvents[i] = new EngineInputEvent(parsed[i].Tick, parsed[i].Sequence, parsed[i].Action);
                }

                var err = _session.TryEnqueueInputs(engineEvents, out int accepted);
                if (err is not null)
                {
                    CompleteError(completion, reqId, err.Code, err.Stage, err.Tick, err.Message, startedTimestamp);
                    break;
                }

                var result = SerializeElement(new InputEnqueueResult(accepted), AutomationJsonContext.Default.InputEnqueueResult);
                CompleteOk(completion, reqId, result, startedTimestamp);
                break;
            }
            case "sim.step":
            {
                if (req.Args is null || req.Args.Value.ValueKind != JsonValueKind.Object ||
                    !req.Args.Value.TryGetProperty("ticks", out var ticksEl) ||
                    ticksEl.ValueKind != JsonValueKind.Number ||
                    !ticksEl.TryGetInt32(out int ticks) ||
                    ticks <= 0)
                {
                    CompleteError(completion, reqId, "INVALID_ARGS", "sim", _session.CurrentTick, "sim.step requires positive integer 'ticks'", startedTimestamp);
                    break;
                }

                var err = _session.StepTicks(ticks, out int newTick);
                if (err is not null)
                {
                    CompleteError(completion, reqId, err.Code, err.Stage, err.Tick, err.Message, startedTimestamp);
                    break;
                }

                var result = SerializeElement(new SimStepResult(newTick), AutomationJsonContext.Default.SimStepResult);
                CompleteOk(completion, reqId, result, startedTimestamp);
                break;
            }
            case "sim.wait":
            {
                if (req.Args is null || req.Args.Value.ValueKind != JsonValueKind.Object ||
                    !req.Args.Value.TryGetProperty("until", out var untilEl) ||
                    untilEl.ValueKind != JsonValueKind.Object)
                {
                    CompleteError(completion, reqId, "INVALID_ARGS", "wait", _session.CurrentTick, "sim.wait requires args.until object", startedTimestamp);
                    break;
                }

                int? targetTick = null;
                string? targetNodeId = null;
                int? targetX = null;
                int? targetY = null;

                if (untilEl.TryGetProperty("tick", out var tickEl))
                {
                    if (tickEl.ValueKind != JsonValueKind.Number || !tickEl.TryGetInt32(out int t) || t < 0)
                    {
                        CompleteError(completion, reqId, "INVALID_ARGS", "wait", _session.CurrentTick, "until.tick must be a non-negative integer", startedTimestamp);
                        break;
                    }
                    targetTick = t;
                }
                if (untilEl.TryGetProperty("id", out var idEl) && idEl.ValueKind == JsonValueKind.String)
                    targetNodeId = idEl.GetString();
                if (untilEl.TryGetProperty("x", out var xEl) && xEl.ValueKind == JsonValueKind.Number && xEl.TryGetInt32(out int tx))
                    targetX = tx;
                if (untilEl.TryGetProperty("y", out var yEl) && yEl.ValueKind == JsonValueKind.Number && yEl.TryGetInt32(out int ty))
                    targetY = ty;

                if (!targetTick.HasValue && targetNodeId is null)
                {
                    CompleteError(completion, reqId, "INVALID_ARGS", "wait", _session.CurrentTick, "until must specify tick or id", startedTimestamp);
                    break;
                }

                int timeoutMs = req.TimeoutMs is > 0 ? req.TimeoutMs.Value : 2000;
                if (req.Args.Value.TryGetProperty("timeoutMs", out var argTimeout) && argTimeout.ValueKind == JsonValueKind.Number && argTimeout.TryGetInt32(out int at) && at > 0)
                    timeoutMs = at;

                long deadline = startedTimestamp + (long)(timeoutMs * (Stopwatch.Frequency / 1000.0));
                var wait = new PendingWait(reqId, targetTick, targetNodeId, targetX, targetY, deadline, startedTimestamp, completion);
                if (IsWaitSatisfied(wait))
                {
                    var result = SerializeElement(new SimWaitResult(_session.CurrentTick, true), AutomationJsonContext.Default.SimWaitResult);
                    CompleteOk(completion, reqId, result, startedTimestamp);
                }
                else
                {
                    _pendingWaits.Add(wait);
                }
                break;
            }
            case "sim.reset":
            {
                uint seed = 0;
                if (req.Args is { ValueKind: JsonValueKind.Object } argsObj &&
                    argsObj.TryGetProperty("seed", out var seedEl) &&
                    seedEl.ValueKind == JsonValueKind.Number &&
                    seedEl.TryGetUInt32(out uint s))
                {
                    seed = s;
                }
                _session.Reset(seed);
                var result = SerializeElement(new SimResetResult(_session.CurrentTick), AutomationJsonContext.Default.SimResetResult);
                CompleteOk(completion, reqId, result, startedTimestamp);
                break;
            }
            case "screen.capture":
            {
                CompleteError(
                    completion,
                    reqId,
                    "NOT_AVAILABLE",
                    "capture",
                    _session.CurrentTick,
                    "native GPU capture is not available on this host (native renderer pending)",
                    startedTimestamp);
                break;
            }
            case "dom.mirror":
            {
                CompleteError(
                    completion,
                    reqId,
                    "NOT_AVAILABLE",
                    "dom",
                    _session.CurrentTick,
                    "dom.mirror is only available on browser hosts",
                    startedTimestamp);
                break;
            }
            default:
            {
                CompleteError(completion, reqId, "UNKNOWN_COMMAND", "protocol", _session.CurrentTick, $"unknown command '{req.Cmd}'", startedTimestamp);
                break;
            }
        }
    }

    public string GetRenderFrameJson()
    {
        EnsureLoopThread();
        var frame = _session.GetRenderFrame();
        var dto = new RenderFrameDto(frame.Version, frame.Tick, frame.Width, frame.Height, frame.SpriteX, frame.SpriteY);
        return JsonSerializer.Serialize(dto, AutomationJsonContext.Default.RenderFrameDto);
    }

    private void EnsureLoopThread()
    {
        if (Environment.CurrentManagedThreadId != _loopThreadId)
            throw new InvalidOperationException("AutomationDispatcher must only drain on the game loop thread.");
    }

    private void CompleteOk(TaskCompletionSource<string> completion, string reqId, JsonElement result, long startedTimestamp)
    {
        var elapsedMs = Stopwatch.GetElapsedTime(startedTimestamp).TotalMilliseconds;
        completion.TrySetResult(BuildOkResponse(reqId, _session.CurrentTick, result, elapsedMs));
    }

    private void CompleteError(TaskCompletionSource<string> completion, string reqId, string code, string stage, int? errorTick, string message, long startedTimestamp)
    {
        var elapsedMs = Stopwatch.GetElapsedTime(startedTimestamp).TotalMilliseconds;
        completion.TrySetResult(BuildErrorResponse(reqId, _session.CurrentTick, code, stage, errorTick, message, elapsedMs));
    }

    private string BuildOkResponse(string reqId, int tick, JsonElement result, double elapsedMs)
    {
        var resp = new CommandResponse(
            V: ProtocolVersion,
            Id: reqId,
            Ok: true,
            Tick: tick,
            Result: result,
            Error: null,
            Meta: new ResponseMeta(
                _hostInfo.Transport,
                _hostInfo.Host,
                Math.Round(elapsedMs, 4),
                _hostInfo.CaptureAvailable,
                _hostInfo.DomMirrorAvailable));
        return JsonSerializer.Serialize(resp, AutomationJsonContext.Default.CommandResponse);
    }

    private string BuildErrorResponse(string reqId, int tick, string code, string stage, int? errorTick, string message, double elapsedMs)
    {
        var resp = new CommandResponse(
            V: ProtocolVersion,
            Id: reqId,
            Ok: false,
            Tick: tick,
            Result: null,
            Error: new ErrorPayload(code, stage, errorTick, message),
            Meta: new ResponseMeta(
                _hostInfo.Transport,
                _hostInfo.Host,
                Math.Round(elapsedMs, 4),
                _hostInfo.CaptureAvailable,
                _hostInfo.DomMirrorAvailable));
        return JsonSerializer.Serialize(resp, AutomationJsonContext.Default.CommandResponse);
    }

    private static JsonElement SerializeElement<T>(T value, System.Text.Json.Serialization.Metadata.JsonTypeInfo<T> typeInfo) =>
        JsonSerializer.SerializeToElement(value, typeInfo);

    private static bool TryGetOptionalString(JsonElement? args, string propertyName, out string? value)
    {
        value = null;
        if (args is null || args.Value.ValueKind != JsonValueKind.Object)
            return false;
        if (!args.Value.TryGetProperty(propertyName, out var prop) || prop.ValueKind != JsonValueKind.String)
            return false;
        value = prop.GetString();
        return true;
    }

    private static SceneNodeDto ToDto(SceneNode node)
    {
        var children = node.Children.Length == 0 ? Array.Empty<SceneNodeDto>() : new SceneNodeDto[node.Children.Length];
        for (int i = 0; i < node.Children.Length; i++)
            children[i] = ToDto(node.Children[i]);
        return new SceneNodeDto(node.Id, node.TestId, node.Type, node.X, node.Y, node.Width, node.Height, node.Visible, children);
    }

    private static SceneNode? FindNode(SceneNode current, string? id, string? testId)
    {
        bool idMatch = id is null || string.Equals(current.Id, id, StringComparison.Ordinal);
        bool testIdMatch = testId is null || string.Equals(current.TestId, testId, StringComparison.Ordinal);
        if (idMatch && testIdMatch)
            return current;

        for (int i = 0; i < current.Children.Length; i++)
        {
            var found = FindNode(current.Children[i], id, testId);
            if (found is not null)
                return found;
        }
        return null;
    }
}
