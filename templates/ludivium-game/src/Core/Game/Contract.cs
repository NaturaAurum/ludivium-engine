namespace MyGame;

// Template-local sample contract (tick, sequence, action). It copies the shape of the #32 replay
// experiment so the sample scene stays comparable. It is not a public Ludivium API.
public sealed record InputEvent(int Tick, int Sequence, string Action);

public sealed record ReplayInput(int Version, int TickHz, uint Seed, InputEvent[] Events);

public sealed record Snapshot(int Version, int Tick, uint Seed, int X, int Y);

public sealed record Frame(int Version, int Tick, int Width, int Height, int SpriteX, int SpriteY);

public sealed record GameError(string Code, string Stage, int? Tick);

public sealed record ReplayResult(Snapshot Final, Frame Frame, GameError? Error);
