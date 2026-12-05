using System;
using System.Text.Json;
using System.Text.Json.Serialization;

namespace Ludivium.Conformance;

internal sealed record InputEvent(int Tick, int Sequence, string Action);
internal sealed record ReplayInput(int Version, int TickHz, uint Seed, InputEvent[] Events);
internal sealed record Snapshot(int Version, int Tick, uint Seed, int X, int Y);
internal sealed record Frame(int Version, int Tick, int Width, int Height, int SpriteX, int SpriteY);
internal sealed record Error(string Code, string Stage, int? Tick);
internal sealed record Case(string Name, bool Passed, Error? Error = null);
internal sealed record ReplayResult(Snapshot[] Snapshots, Frame Frame, Case[] Cases);

[JsonSourceGenerationOptions(PropertyNamingPolicy = JsonKnownNamingPolicy.CamelCase)]
[JsonSerializable(typeof(ReplayInput))]
[JsonSerializable(typeof(Snapshot))]
[JsonSerializable(typeof(ReplayResult))]
internal partial class ContractJson : JsonSerializerContext;

internal static class Core
{
    internal const int Version = 1;
    internal const int TickHz = 60;

    internal static Snapshot Start(uint seed) => new(Version, 0, seed, 8, 8);

    internal static Error? Validate(ReplayInput input) =>
        input.Version != Version || input.TickHz != TickHz ? new("UNSUPPORTED_CONFIG", "init", null) : null;

    internal static Error? Tick(Snapshot state, ReadOnlySpan<InputEvent> events, out Snapshot next)
    {
        next = state;
        if (state.Version != Version)
            return new("UNSUPPORTED_SNAPSHOT", "restore", null);

        int tick = state.Tick + 1;
        int x = state.X, y = state.Y;
        for (int sequence = 0; sequence < events.Length; sequence++)
        {
            var input = events[sequence];
            if (input.Tick != tick || input.Sequence != sequence)
                return new("INVALID_INPUT_ORDER", "input", tick);

            switch (input.Action)
            {
                case "R": x++; break;
                case "L": x--; break;
                case "D": y++; break;
                case "U": y--; break;
                default: return new("INVALID_INPUT", "input", tick);
            }
        }
        next = state with { Tick = tick, X = x, Y = y };
        return null;
    }

    internal static Frame Render(Snapshot state) => new(Version, state.Tick, 64, 32, state.X, state.Y);
}
