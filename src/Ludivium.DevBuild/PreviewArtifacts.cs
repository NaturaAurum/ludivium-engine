using System.Collections.Immutable;
using System.Text;
using System.Text.Json;

namespace Ludivium.DevBuild;

internal sealed record PreviewArtifacts(
    long CodeRevision,
    long AssetRevision,
    ImmutableDictionary<string, FileContents> Files);

internal static class WasmArtifacts
{
    private static readonly Uri PageRoot = new("http://localhost/");
    private static readonly Uri FrameworkRoot = new(PageRoot, "_framework/");
    private static readonly char[] InvalidPathChars = Path.GetInvalidPathChars();
    private static readonly char[] InvalidFileNameChars = Path.GetInvalidFileNameChars();
    private static readonly char[] PathSeparators = [Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar];
    private const string BootMarker = ".withConfig(/*json-start*/";

    internal static ImmutableDictionary<string, FileContents> Capture(
        string manifestPath, string assembly, string webPrefix, ProjectInputs inputs)
    {
        using var manifest = JsonDocument.Parse(File.ReadAllBytes(manifestPath));
        string[] roots = ReadContentRoots(manifest.RootElement);
        var outputs = ImmutableDictionary.CreateBuilder<string, FileContents>(StringComparer.Ordinal);
        Visit("", manifest.RootElement.GetProperty("Root"));

        void Visit(string route, JsonElement entry)
        {
            if (entry.TryGetProperty("Asset", out var asset) && asset.ValueKind == JsonValueKind.Object)
            {
                if (!route.EndsWith(".gz", StringComparison.Ordinal) &&
                    !route.EndsWith(".br", StringComparison.Ordinal))
                {
                    outputs.Add(route, FileContents.Read(ReadAssetPath(asset, roots)));
                }
            }

            if (entry.TryGetProperty("Children", out var children) && children.ValueKind == JsonValueKind.Object)
                foreach (var child in children.EnumerateObject())
                    Visit(route + "/" + child.Name, child.Value);
        }

        // The SDK may omit newly added loose assets from a cached static-assets
        // manifest. Live assets use their explicit project-relative routes.
        var files = WithAssets(outputs.ToImmutable(), [], inputs.Assets, webPrefix);
        Validate(files, assembly);
        return files;
    }

    private static string[] ReadContentRoots(JsonElement manifest)
    {
        if (manifest.ValueKind != JsonValueKind.Object ||
            !manifest.TryGetProperty("ContentRoots", out var contentRoots) ||
            contentRoots.ValueKind != JsonValueKind.Array)
            throw new InvalidDataException("ContentRoots must be an array of absolute directory paths.");

        var roots = new string[contentRoots.GetArrayLength()];
        for (int index = 0; index < roots.Length; index++)
        {
            var entry = contentRoots[index];
            string? path = entry.ValueKind == JsonValueKind.String ? entry.GetString() : null;
            string field = $"ContentRoots[{index}]";
            if (string.IsNullOrWhiteSpace(path) || !Path.IsPathFullyQualified(path) ||
                path.IndexOfAny(InvalidPathChars) >= 0)
                throw new InvalidDataException($"{field} must be an absolute directory path.");

            roots[index] = NormalizePath(path, field);
        }

        return roots;
    }

    private static string ReadAssetPath(JsonElement asset, string[] roots)
    {
        if (!asset.TryGetProperty("ContentRootIndex", out var rootIndex) ||
            rootIndex.ValueKind != JsonValueKind.Number || !rootIndex.TryGetInt32(out int index) ||
            index < 0 || index >= roots.Length)
            throw new InvalidDataException("ContentRootIndex must be an integer within ContentRoots.");

        string? subPath = asset.TryGetProperty("SubPath", out var entry) && entry.ValueKind == JsonValueKind.String
            ? entry.GetString() : null;
        if (string.IsNullOrWhiteSpace(subPath) || Path.IsPathRooted(subPath) ||
            subPath.Split(PathSeparators).Any(part => part == ".." || part.IndexOfAny(InvalidFileNameChars) >= 0))
            throw new InvalidDataException("SubPath must be a relative file path within its content root.");

        return NormalizePath(Path.Combine(roots[index], subPath), "SubPath");
    }

    private static string NormalizePath(string path, string field)
    {
        try
        {
            return Path.GetFullPath(path);
        }
        catch (Exception error) when (error is ArgumentException or NotSupportedException or PathTooLongException)
        {
            throw new InvalidDataException($"{field} is not a valid path.", error);
        }
    }

    internal static ImmutableDictionary<string, FileContents> WithAssets(
        ImmutableDictionary<string, FileContents> files, IEnumerable<string> previous,
        ImmutableDictionary<string, FileContents> assets, string webPrefix)
    {
        var updated = files.ToBuilder();
        foreach (string path in previous)
            updated.Remove("/" + path[webPrefix.Length..]);
        foreach (var (path, contents) in assets)
            updated["/" + path[webPrefix.Length..]] = contents;
        return updated.ToImmutable();
    }

    private static void Validate(ImmutableDictionary<string, FileContents> files, string assembly)
    {
        if (!files.ContainsKey("/index.html") || !files.TryGetValue("/_framework/dotnet.js", out var loader))
            throw new InvalidDataException("Missing index.html or the .NET WASM loader.");

        string js = Encoding.UTF8.GetString(loader.Bytes.AsSpan());
        int marker = js.IndexOf(BootMarker, StringComparison.Ordinal);
        if (marker < 0)
            throw new InvalidDataException("Missing WASM boot manifest.");

        var reader = new Utf8JsonReader(Encoding.UTF8.GetBytes(js[(marker + BootMarker.Length)..]));
        using var boot = JsonDocument.ParseValue(ref reader);
        if (boot.RootElement.GetProperty("mainAssemblyName").GetString() != assembly)
            throw new InvalidDataException($"Expected main assembly {assembly}.");

        bool hasAssembly = false;
        bool hasRuntime = false;
        foreach (var group in boot.RootElement.GetProperty("resources").EnumerateObject())
        {
            if (group.Value.ValueKind != JsonValueKind.Array)
                continue;

            foreach (var resource in group.Value.EnumerateArray())
            {
                string name = resource.GetProperty("name").GetString()!;
                if (!files.TryGetValue(new Uri(FrameworkRoot, name).AbsolutePath, out var file) &&
                    !files.TryGetValue(new Uri(PageRoot, name).AbsolutePath, out file))
                    throw new InvalidDataException($"Missing boot resource {name}.");

                if (resource.TryGetProperty("hash", out var hash) &&
                    hash.GetString() != "sha256-" + Convert.ToBase64String(Convert.FromHexString(file.Sha256)))
                    throw new InvalidDataException($"Boot resource hash mismatch: {name}.");

                if (group.NameEquals("wasmNative"))
                {
                    if (!file.Bytes.AsSpan().StartsWith("\0asm\u0001\0\0\0"u8))
                        throw new InvalidDataException($"Invalid WASM v1 header: {name}.");
                    hasRuntime = true;
                }

                if (group.NameEquals("assembly") && name.StartsWith(assembly + ".", StringComparison.Ordinal))
                    hasAssembly = true;
            }
        }

        if (!hasAssembly || !hasRuntime)
            throw new InvalidDataException("Main assembly or WASM runtime absent from the boot manifest.");
    }
}
