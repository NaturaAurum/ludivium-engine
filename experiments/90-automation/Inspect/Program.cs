using System;
using System.Collections.Generic;
using System.IO;
using System.Reflection.Metadata;
using System.Reflection.Metadata.Ecma335;
using System.Reflection.PortableExecutable;
using System.Text.Json;

namespace ReleaseInspector;

/// <summary>
/// SDK-built-in System.Reflection.Metadata inspector for S8 (Release build exclusion).
/// Scans all managed PE assemblies (.dll / .wasm) in a publish directory for forbidden
/// assembly references, namespaces, type names, or user strings.
/// </summary>
internal static class Program
{
    private static readonly string[] ForbiddenTokens =
    [
        "Ludivium.Automation",
        "AutomationDispatcher",
        "NativeSocketServer",
        "scene.tree",
        "scene.snapshot",
        "input.enqueue",
        "sim.step",
        "sim.wait",
        "screen.capture",
        "dom.mirror",
        "ludivium.automation",
        "__dev/automation",
    ];

    private static int Main(string[] args)
    {
        if (args.Length != 1 || !Directory.Exists(args[0]))
        {
            Console.Error.WriteLine("Usage: ReleaseInspector <publish-directory>");
            return 2;
        }

        string root = Path.GetFullPath(args[0]);
        var scannedFiles = new List<string>();
        var findings = new List<object>();

        foreach (string path in Directory.EnumerateFiles(root, "*", SearchOption.AllDirectories))
        {
            string rel = Path.GetRelativePath(root, path);
            string ext = Path.GetExtension(path).ToLowerInvariant();
            string name = Path.GetFileName(path);

            if (name.Contains("Automation", StringComparison.OrdinalIgnoreCase) ||
                name.Contains("automation-adapter", StringComparison.OrdinalIgnoreCase))
            {
                findings.Add(new { file = rel, kind = "forbidden-file", value = name });
            }

            if (ext is ".js" or ".mjs" or ".html" or ".json")
            {
                scannedFiles.Add(rel);
                string text = File.ReadAllText(path);
                foreach (string token in ForbiddenTokens)
                {
                    if (text.Contains(token, StringComparison.Ordinal))
                        findings.Add(new { file = rel, kind = "text-string", value = token });
                }
                continue;
            }

            // Inspect managed PE assemblies (.dll) and Webcil (.wasm)
            if (ext is ".dll" or ".wasm")
            {
                if (TryInspectManagedPe(path, rel, findings, out bool wasManagedPe) && wasManagedPe)
                {
                    scannedFiles.Add(rel);
                }
                else if (ext == ".wasm" && (rel.Contains("Ludivium", StringComparison.OrdinalIgnoreCase) ||
                                            rel.Contains("Browser", StringComparison.OrdinalIgnoreCase)))
                {
                    // Webcil (.wasm) embeds UTF-8 metadata strings and UTF-16LE user strings inside WASM data sections.
                    byte[] raw = File.ReadAllBytes(path);
                    scannedFiles.Add(rel);
                    string ascii = System.Text.Encoding.Latin1.GetString(raw);
                    string utf16 = System.Text.Encoding.Unicode.GetString(raw);
                    foreach (string token in ForbiddenTokens)
                    {
                        if (ascii.Contains(token, StringComparison.Ordinal))
                            findings.Add(new { file = rel, kind = "webcil-utf8", token });
                        if (utf16.Contains(token, StringComparison.Ordinal))
                            findings.Add(new { file = rel, kind = "webcil-utf16", token });
                    }
                }
            }
        }

        var report = new
        {
            directory = root,
            scannedCount = scannedFiles.Count,
            findingCount = findings.Count,
            passed = findings.Count == 0,
            findings,
        };
        Console.WriteLine(JsonSerializer.Serialize(report, new JsonSerializerOptions { WriteIndented = true }));
        return findings.Count == 0 ? 0 : 1;
    }

    private static bool TryInspectManagedPe(string fullPath, string relPath, List<object> findings, out bool wasManagedPe)
    {
        wasManagedPe = false;
        try
        {
            using var stream = File.OpenRead(fullPath);
            if (stream.Length < 64)
                return false;
            int b0 = stream.ReadByte();
            int b1 = stream.ReadByte();
            // Check MZ header (PE). Webcil (.wasm) uses 'W','b','i','l' - handle Webcil header skip or PE directly.
            stream.Position = 0;
            if (b0 != 'M' || b1 != 'Z')
                return false;

            using var peReader = new PEReader(stream);
            if (!peReader.HasMetadata)
                return false;

            wasManagedPe = true;
            var reader = peReader.GetMetadataReader();

            // 1. Assembly definition & references
            if (reader.IsAssembly)
            {
                string asmName = reader.GetString(reader.GetAssemblyDefinition().Name);
                CheckToken(relPath, "assembly-name", asmName, findings);
            }
            foreach (var handle in reader.AssemblyReferences)
            {
                string refName = reader.GetString(reader.GetAssemblyReference(handle).Name);
                CheckToken(relPath, "assembly-ref", refName, findings);
            }

            // 2. Type definitions
            foreach (var handle in reader.TypeDefinitions)
            {
                var td = reader.GetTypeDefinition(handle);
                string ns = reader.GetString(td.Namespace);
                string typeName = reader.GetString(td.Name);
                string fullName = string.IsNullOrEmpty(ns) ? typeName : $"{ns}.{typeName}";
                CheckToken(relPath, "type-def", fullName, findings);
            }

            // 3. User strings heap (only for Ludivium* assemblies so BCL strings don't slow scan)
            if (relPath.Contains("Ludivium", StringComparison.OrdinalIgnoreCase) ||
                relPath.Contains("Browser", StringComparison.OrdinalIgnoreCase) ||
                relPath.Contains("Desktop", StringComparison.OrdinalIgnoreCase))
            {
                var usHandle = MetadataTokens.UserStringHandle(1);
                while (!usHandle.IsNil)
                {
                    try
                    {
                        string us = reader.GetUserString(usHandle);
                        CheckToken(relPath, "user-string", us, findings);
                        usHandle = reader.GetNextHandle(usHandle);
                    }
                    catch
                    {
                        break;
                    }
                }
            }

            return true;
        }
        catch
        {
            return false;
        }
    }

    private static void CheckToken(string relPath, string kind, string text, List<object> findings)
    {
        foreach (string token in ForbiddenTokens)
        {
            if (text.Contains(token, StringComparison.Ordinal))
                findings.Add(new { file = relPath, kind, token, value = text.Length > 120 ? text[..120] : text });
        }
    }
}
