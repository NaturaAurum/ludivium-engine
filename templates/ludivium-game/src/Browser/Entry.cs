using System.Runtime.InteropServices.JavaScript;
using System.Runtime.Versioning;
using System.Text.Json;
using System.Text.Json.Serialization;

[assembly: SupportedOSPlatform("browser")]

namespace MyGame;

[JsonSourceGenerationOptions(PropertyNamingPolicy = JsonKnownNamingPolicy.CamelCase)]
[JsonSerializable(typeof(ReplayInput))]
[JsonSerializable(typeof(ReplayResult))]
internal partial class HostJson : JsonSerializerContext;

// Sample host entry. The JS <-> C# entry point contract is undecided (ADR-009); do not treat this as an API.
internal static partial class Entry
{
    [JSExport]
    internal static string Run(string replayJson, int finalTick)
    {
        ReplayInput? input = JsonSerializer.Deserialize(replayJson, HostJson.Default.ReplayInput);
        ReplayResult result = input is null
            ? new(GameCore.Start(0), GameCore.Render(GameCore.Start(0)), new("INVALID_REPLAY", "init", null))
            : GameCore.Replay(input, finalTick);
        return JsonSerializer.Serialize(result, HostJson.Default.ReplayResult);
    }

    private static void Main() { }
}
