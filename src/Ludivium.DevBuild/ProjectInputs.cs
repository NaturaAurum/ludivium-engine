using System.Collections.Immutable;
using System.Runtime.InteropServices;
using System.Security.Cryptography;

namespace Ludivium.DevBuild;

internal sealed record FileContents(ImmutableArray<byte> Bytes, string Sha256)
{
    internal static FileContents Read(string path)
    {
        byte[] bytes = File.ReadAllBytes(path);
        return new(ImmutableCollectionsMarshal.AsImmutableArray(bytes),
            Convert.ToHexStringLower(SHA256.HashData(bytes)));
    }
}

internal sealed record ProjectInputs(
    ImmutableDictionary<string, FileContents> Code,
    ImmutableDictionary<string, FileContents> Assets)
{
    private static readonly HashSet<string> IgnoredNames = new(StringComparer.OrdinalIgnoreCase)
    {
        ".git", ".idea", ".vs", ".vscode", ".DS_Store", "bin", "obj", "node_modules"
    };

    internal static bool IsIgnored(string path) =>
        path.Split('/').Any(part => IgnoredNames.Contains(part) ||
            part.EndsWith('~') || part.EndsWith(".tmp", StringComparison.OrdinalIgnoreCase));

    internal static string RelativePath(string root, string path) =>
        Path.GetRelativePath(root, path).Replace(Path.DirectorySeparatorChar, '/');

    internal static ProjectInputs Capture(string root, string webPrefix, Func<string, bool> isLiveAsset)
    {
        // Fail if a source disappears during capture. The watcher's next signal will settle
        // the new tree. Never follow links outside the project or recurse into linked folders.
        var code = ImmutableDictionary.CreateBuilder<string, FileContents>(StringComparer.Ordinal);
        var assets = ImmutableDictionary.CreateBuilder<string, FileContents>(StringComparer.Ordinal);
        foreach (string path in Walk(root))
        {
            string relative = RelativePath(root, path);
            bool asset = relative.StartsWith(webPrefix, StringComparison.Ordinal) &&
                !relative.StartsWith(webPrefix + "_framework/", StringComparison.Ordinal) &&
                !relative.Equals(webPrefix + "index.html", StringComparison.Ordinal) &&
                isLiveAsset(relative[webPrefix.Length..]);
            (asset ? assets : code).Add(relative, FileContents.Read(path));
        }

        return new(code.ToImmutable(), assets.ToImmutable());
    }

    internal static IEnumerable<string> Differences(
        IReadOnlyDictionary<string, FileContents> before,
        IReadOnlyDictionary<string, FileContents> after) =>
        before.Keys.Union(after.Keys).Where(path =>
            !before.TryGetValue(path, out var oldFile) ||
            !after.TryGetValue(path, out var newFile) ||
            oldFile.Sha256 != newFile.Sha256);

    private static IEnumerable<string> Walk(string directory)
    {
        foreach (string path in Directory.EnumerateFileSystemEntries(directory))
        {
            if (IsIgnored(Path.GetFileName(path)))
                continue;

            var attributes = File.GetAttributes(path);
            if ((attributes & FileAttributes.ReparsePoint) != 0)
                throw new IOException($"Linked project input: {Path.GetFileName(path)}");

            if ((attributes & FileAttributes.Directory) == 0)
            {
                yield return path;
                continue;
            }

            foreach (string child in Walk(path))
                yield return child;
        }
    }
}
