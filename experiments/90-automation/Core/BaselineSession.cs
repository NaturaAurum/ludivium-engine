using System;
using System.Collections.Generic;
using Ludivium.Conformance;

namespace Ludivium.Baseline;

public sealed record EngineInputEvent(int Tick, int Sequence, string Action);
public sealed record EngineStateSnapshot(int Version, int Tick, uint Seed, int X, int Y);
public sealed record EngineFrame(int Version, int Tick, int Width, int Height, int SpriteX, int SpriteY);
public sealed record EngineError(string Code, string Stage, int? Tick, string Message);

public sealed record SceneNode(
    string Id,
    string? TestId,
    string Type,
    int? X,
    int? Y,
    int Width,
    int Height,
    bool Visible,
    SceneNode[] Children);

public sealed record SceneTreeSnapshot(int Tick, SceneNode Root);

/// <summary>
/// Read-only inspection and tick-bounded input interface owned by the game core.
/// Unidirectional boundary: Core has zero dependency on any external inspection runtime.
/// </summary>
public interface IGameInspectionHost
{
    int CurrentTick { get; }
    EngineStateSnapshot GetStateSnapshot();
    EngineFrame GetRenderFrame();
    SceneTreeSnapshot GetSceneTree();
    EngineError? TryEnqueueInputs(ReadOnlySpan<EngineInputEvent> events, out int accepted);
    EngineError? StepTicks(int ticks, out int newTick);
    void Reset(uint seed = 0);
}

/// <summary>
/// Single-threaded baseline simulation session wrapping the conformance Core.
/// All mutations occur only on the owning game loop thread at tick boundaries.
/// </summary>
public sealed class BaselineGameSession : IGameInspectionHost
{
    public const int SceneWidth = 64;
    public const int SceneHeight = 32;
    public const int SpriteWidth = 4;
    public const int SpriteHeight = 4;

    private readonly Dictionary<int, List<InputEvent>> _scheduledInputs = new();
    private Snapshot _state;
    private readonly int _ownerThreadId;

    public BaselineGameSession(uint seed = 0)
    {
        _ownerThreadId = Environment.CurrentManagedThreadId;
        _state = Ludivium.Conformance.Core.Start(seed);
    }

    public int CurrentTick => _state.Tick;

    public void EnsureLoopThread()
    {
        if (Environment.CurrentManagedThreadId != _ownerThreadId)
            throw new InvalidOperationException("Game state accessed off the single-threaded game loop.");
    }

    public EngineStateSnapshot GetStateSnapshot()
    {
        EnsureLoopThread();
        return new EngineStateSnapshot(_state.Version, _state.Tick, _state.Seed, _state.X, _state.Y);
    }

    public EngineFrame GetRenderFrame()
    {
        EnsureLoopThread();
        var frame = Ludivium.Conformance.Core.Render(_state);
        return new EngineFrame(frame.Version, frame.Tick, frame.Width, frame.Height, frame.SpriteX, frame.SpriteY);
    }

    public SceneTreeSnapshot GetSceneTree()
    {
        EnsureLoopThread();
        var player = new SceneNode(
            Id: "player",
            TestId: "player",
            Type: "Sprite",
            X: _state.X,
            Y: _state.Y,
            Width: SpriteWidth,
            Height: SpriteHeight,
            Visible: true,
            Children: []);

        var scene = new SceneNode(
            Id: "baseline",
            TestId: null,
            Type: "Scene",
            X: null,
            Y: null,
            Width: SceneWidth,
            Height: SceneHeight,
            Visible: true,
            Children: [player]);

        return new SceneTreeSnapshot(_state.Tick, scene);
    }

    public EngineError? TryEnqueueInputs(ReadOnlySpan<EngineInputEvent> events, out int accepted)
    {
        EnsureLoopThread();
        accepted = 0;

        // Validate atomically before modifying the pending queue.
        var perTickCount = new Dictionary<int, int>();
        for (int i = 0; i < events.Length; i++)
        {
            var ev = events[i];
            if (ev.Tick <= _state.Tick)
                return new EngineError("TICK_IN_PAST", "input", ev.Tick, $"tick {ev.Tick} <= current {_state.Tick}");

            if (ev.Action is not ("R" or "L" or "D" or "U"))
                return new EngineError("INVALID_INPUT", "input", ev.Tick, $"invalid action '{ev.Action}'");

            int existing = _scheduledInputs.TryGetValue(ev.Tick, out var list) ? list.Count : 0;
            int added = perTickCount.TryGetValue(ev.Tick, out int c) ? c : 0;
            int expectedSequence = existing + added;
            if (ev.Sequence != expectedSequence)
                return new EngineError("INVALID_INPUT_ORDER", "input", ev.Tick, $"expected sequence {expectedSequence}, got {ev.Sequence}");

            perTickCount[ev.Tick] = added + 1;
        }

        for (int i = 0; i < events.Length; i++)
        {
            var ev = events[i];
            if (!_scheduledInputs.TryGetValue(ev.Tick, out var list))
            {
                list = new List<InputEvent>(4);
                _scheduledInputs[ev.Tick] = list;
            }
            list.Add(new InputEvent(ev.Tick, ev.Sequence, ev.Action));
        }

        accepted = events.Length;
        return null;
    }

    public EngineError? StepTicks(int ticks, out int newTick)
    {
        EnsureLoopThread();
        newTick = _state.Tick;
        if (ticks <= 0)
            return new EngineError("INVALID_ARGS", "sim", _state.Tick, "ticks must be a positive integer");

        for (int i = 0; i < ticks; i++)
        {
            int nextTick = _state.Tick + 1;
            InputEvent[] tickEvents;
            if (_scheduledInputs.Remove(nextTick, out var list) && list.Count > 0)
                tickEvents = list.ToArray();
            else
                tickEvents = [];

            var err = Ludivium.Conformance.Core.Tick(_state, tickEvents, out var nextState);
            if (err is not null)
                return new EngineError(err.Code, err.Stage, err.Tick, err.Code);

            _state = nextState;
        }

        newTick = _state.Tick;
        return null;
    }

    public void Reset(uint seed = 0)
    {
        EnsureLoopThread();
        _scheduledInputs.Clear();
        _state = Ludivium.Conformance.Core.Start(seed);
    }

    /// <summary>
    /// Fast zero-allocation single idle tick step used for loop overhead measurements.
    /// </summary>
    public int StepIdleTickDirect()
    {
        var err = Ludivium.Conformance.Core.Tick(_state, ReadOnlySpan<InputEvent>.Empty, out var nextState);
        if (err is not null)
            throw new InvalidOperationException(err.Code);
        _state = nextState;
        return (_state.Y << 8) | (_state.X & 0xFF);
    }
}

/// <summary>
/// ADR-034 exact-rational fixed-tick accumulator (60 Hz, MaxCatchUpTicks=4, DropExcess).
/// </summary>
public sealed class ExactRationalClock
{
    public const long NanosecondsPerSecond = 1_000_000_000L;
    public const int TickHz = Ludivium.Conformance.Core.TickHz;
    public const int MaxCatchUpTicks = 4;

    private long _accumulatorNumerator;

    public int ConsumeDeltaNs(long deltaNs)
    {
        if (deltaNs <= 0)
            return 0;

        _accumulatorNumerator += deltaNs * TickHz;
        int ticks = 0;
        while (_accumulatorNumerator >= NanosecondsPerSecond && ticks < MaxCatchUpTicks)
        {
            _accumulatorNumerator -= NanosecondsPerSecond;
            ticks++;
        }

        if (_accumulatorNumerator >= NanosecondsPerSecond)
        {
            _accumulatorNumerator %= NanosecondsPerSecond;
        }

        return ticks;
    }

    public void Reset() => _accumulatorNumerator = 0;
}
