using System;
using System.Text.Json;
using System.Text.Json.Serialization;

namespace Ludivium.Automation;

public sealed record CommandRequest(
    int V,
    string Id,
    string Cmd,
    JsonElement? Args,
    int? TimeoutMs,
    string? Token = null);

public sealed record ErrorPayload(
    string Code,
    string Stage,
    int? Tick,
    string Message);

public sealed record ResponseMeta(
    string Transport,
    string Host,
    double ElapsedMs,
    bool CaptureAvailable,
    bool DomMirrorAvailable,
    double? PollWaitMs = null);

public sealed record CommandResponse(
    int V,
    string Id,
    bool Ok,
    int? Tick,
    JsonElement? Result,
    ErrorPayload? Error,
    ResponseMeta Meta);

public sealed record HelloResult(
    int ProtocolVersion,
    string BuildKind,
    string StepMode,
    int CurrentTick,
    string[] Commands);

public sealed record SceneNodeDto(
    string Id,
    [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] string? TestId,
    string Type,
    [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] int? X,
    [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] int? Y,
    int Width,
    int Height,
    bool Visible,
    SceneNodeDto[] Children);

public sealed record SceneTreeResult(SceneNodeDto Root);
public sealed record SceneSnapshotResult(string Format, string Content);
public sealed record SceneFindResult(SceneNodeDto Node);
public sealed record StateSnapshotResult(int Version, int Tick, uint Seed, int X, int Y);
public sealed record InputEnqueueResult(int Accepted);
public sealed record SimStepResult(int Tick);
public sealed record SimWaitResult(int Tick, bool Satisfied);
public sealed record SimResetResult(int Tick);

public sealed record InputEventArg(int Tick, int Sequence, string Action);

public sealed record RenderFrameDto(int Version, int Tick, int Width, int Height, int SpriteX, int SpriteY);

[JsonSourceGenerationOptions(
    PropertyNamingPolicy = JsonKnownNamingPolicy.CamelCase,
    DefaultIgnoreCondition = JsonIgnoreCondition.WhenWritingNull)]
[JsonSerializable(typeof(CommandRequest))]
[JsonSerializable(typeof(CommandResponse))]
[JsonSerializable(typeof(ErrorPayload))]
[JsonSerializable(typeof(ResponseMeta))]
[JsonSerializable(typeof(HelloResult))]
[JsonSerializable(typeof(SceneNodeDto))]
[JsonSerializable(typeof(SceneTreeResult))]
[JsonSerializable(typeof(SceneSnapshotResult))]
[JsonSerializable(typeof(SceneFindResult))]
[JsonSerializable(typeof(StateSnapshotResult))]
[JsonSerializable(typeof(InputEnqueueResult))]
[JsonSerializable(typeof(SimStepResult))]
[JsonSerializable(typeof(SimWaitResult))]
[JsonSerializable(typeof(SimResetResult))]
[JsonSerializable(typeof(InputEventArg))]
[JsonSerializable(typeof(InputEventArg[]))]
[JsonSerializable(typeof(RenderFrameDto))]
internal partial class AutomationJsonContext : JsonSerializerContext;
