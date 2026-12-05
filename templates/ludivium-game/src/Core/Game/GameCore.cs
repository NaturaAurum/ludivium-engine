namespace MyGame;

/// <summary>
/// Fixed-tick game core. State changes only inside <see cref="Tick"/>, from inputs ordered by
/// (tick, sequence). It never reads clocks, threads, or host APIs (ADR-009, ADR-034).
/// </summary>
public static class GameCore
{
    public const int Version = 1;
    public const int TickHz = 60;

    public static Snapshot Start(uint seed) => new(Version, 0, seed, 8, 8);

    public static GameError? Validate(ReplayInput input) =>
        input.Version != Version || input.TickHz != TickHz ? new("UNSUPPORTED_CONFIG", "init", null) : null;

    /// <summary>Applies one tick. On error <paramref name="next"/> equals <paramref name="state"/>.</summary>
    public static GameError? Tick(Snapshot state, ReadOnlySpan<InputEvent> events, out Snapshot next)
    {
        next = state;
        if (state.Version != Version)
            return new("UNSUPPORTED_SNAPSHOT", "restore", null);

        int tick = state.Tick + 1;
        int x = state.X, y = state.Y;
        for (int sequence = 0; sequence < events.Length; sequence++)
        {
            InputEvent input = events[sequence];
            if (input.Tick != tick || input.Sequence != sequence)
                return new("INVALID_INPUT_ORDER", "input", tick);

            (int dx, int dy) = PlayerScript.Move(input.Action);
            if (dx == 0 && dy == 0)
                return new("INVALID_INPUT", "input", tick);
            x += dx;
            y += dy;
        }
        next = state with { Tick = tick, X = x, Y = y };
        return null;
    }

    public static Frame Render(Snapshot state) => new(Version, state.Tick, 64, 32, state.X, state.Y);

    /// <summary>Runs a replay up to <paramref name="finalTick"/> and returns the final state, or the first error.</summary>
    public static ReplayResult Replay(ReplayInput input, int finalTick)
    {
        Snapshot state = Start(input.Seed);
        if (Validate(input) is { } invalid)
            return new(state, Render(state), invalid);

        for (int tick = 1; tick <= finalTick; tick++)
        {
            InputEvent[] events = [.. input.Events.Where(e => e.Tick == tick).OrderBy(e => e.Sequence)];
            if (Tick(state, events, out Snapshot next) is { } error)
                return new(state, Render(state), error);
            state = next;
        }
        return new(state, Render(state), null);
    }
}
