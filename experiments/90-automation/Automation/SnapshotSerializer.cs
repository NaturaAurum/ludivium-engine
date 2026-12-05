using System;
using System.Globalization;
using System.Text;
using Ludivium.Baseline;

namespace Ludivium.Automation;

/// <summary>
/// Deterministic HTML and XML snapshot serializer derived directly from the JSON scene tree.
/// Generated strictly on demand (never synchronized per frame).
/// </summary>
public static class SnapshotSerializer
{
    public static string ToHtml(SceneTreeSnapshot tree)
    {
        var sb = new StringBuilder(256);
        WriteHtmlNode(sb, tree.Root, tree.Tick, depth: 0);
        return sb.ToString();
    }

    public static string ToXml(SceneTreeSnapshot tree)
    {
        var sb = new StringBuilder(256);
        WriteXmlRoot(sb, tree.Root, tree.Tick);
        return sb.ToString();
    }

    private static void WriteHtmlNode(StringBuilder sb, SceneNode node, int tick, int depth)
    {
        if (depth > 0)
            sb.Append('\n');
        sb.Append(' ', depth * 2);
        sb.Append("<div data-ld-type=\"").Append(EscapeAttr(node.Type)).Append('"');
        sb.Append(" id=\"").Append(EscapeAttr(node.Id)).Append('"');
        if (node.TestId is not null)
            sb.Append(" data-testid=\"").Append(EscapeAttr(node.TestId)).Append('"');
        if (depth == 0)
            sb.Append(" data-tick=\"").Append(tick.ToString(CultureInfo.InvariantCulture)).Append('"');
        if (node.X.HasValue)
            sb.Append(" data-x=\"").Append(node.X.Value.ToString(CultureInfo.InvariantCulture)).Append('"');
        if (node.Y.HasValue)
            sb.Append(" data-y=\"").Append(node.Y.Value.ToString(CultureInfo.InvariantCulture)).Append('"');
        sb.Append(" data-width=\"").Append(node.Width.ToString(CultureInfo.InvariantCulture)).Append('"');
        sb.Append(" data-height=\"").Append(node.Height.ToString(CultureInfo.InvariantCulture)).Append('"');
        sb.Append(" data-visible=\"").Append(node.Visible ? "true" : "false").Append('"');
        sb.Append('>');

        if (node.Children.Length > 0)
        {
            for (int i = 0; i < node.Children.Length; i++)
                WriteHtmlNode(sb, node.Children[i], tick, depth + 1);
            sb.Append('\n');
            sb.Append(' ', depth * 2);
        }

        sb.Append("</div>");
    }

    private static void WriteXmlRoot(StringBuilder sb, SceneNode root, int tick)
    {
        sb.Append("<scene id=\"").Append(EscapeAttr(root.Id)).Append('"');
        sb.Append(" type=\"").Append(EscapeAttr(root.Type)).Append('"');
        sb.Append(" tick=\"").Append(tick.ToString(CultureInfo.InvariantCulture)).Append('"');
        sb.Append(" width=\"").Append(root.Width.ToString(CultureInfo.InvariantCulture)).Append('"');
        sb.Append(" height=\"").Append(root.Height.ToString(CultureInfo.InvariantCulture)).Append('"');
        sb.Append(" visible=\"").Append(root.Visible ? "true" : "false").Append('"');
        if (root.Children.Length == 0)
        {
            sb.Append("/>");
            return;
        }
        sb.Append('>');
        for (int i = 0; i < root.Children.Length; i++)
            WriteXmlChild(sb, root.Children[i], depth: 1);
        sb.Append("\n</scene>");
    }

    private static void WriteXmlChild(StringBuilder sb, SceneNode node, int depth)
    {
        sb.Append('\n');
        sb.Append(' ', depth * 2);
        sb.Append("<node id=\"").Append(EscapeAttr(node.Id)).Append('"');
        if (node.TestId is not null)
            sb.Append(" testId=\"").Append(EscapeAttr(node.TestId)).Append('"');
        sb.Append(" type=\"").Append(EscapeAttr(node.Type)).Append('"');
        if (node.X.HasValue)
            sb.Append(" x=\"").Append(node.X.Value.ToString(CultureInfo.InvariantCulture)).Append('"');
        if (node.Y.HasValue)
            sb.Append(" y=\"").Append(node.Y.Value.ToString(CultureInfo.InvariantCulture)).Append('"');
        sb.Append(" width=\"").Append(node.Width.ToString(CultureInfo.InvariantCulture)).Append('"');
        sb.Append(" height=\"").Append(node.Height.ToString(CultureInfo.InvariantCulture)).Append('"');
        sb.Append(" visible=\"").Append(node.Visible ? "true" : "false").Append('"');

        if (node.Children.Length == 0)
        {
            sb.Append("/>");
            return;
        }
        sb.Append('>');
        for (int i = 0; i < node.Children.Length; i++)
            WriteXmlChild(sb, node.Children[i], depth + 1);
        sb.Append('\n');
        sb.Append(' ', depth * 2);
        sb.Append("</node>");
    }

    private static string EscapeAttr(string value)
    {
        if (value.AsSpan().IndexOfAny("&\"<>") < 0)
            return value;
        return value
            .Replace("&", "&amp;", StringComparison.Ordinal)
            .Replace("\"", "&quot;", StringComparison.Ordinal)
            .Replace("<", "&lt;", StringComparison.Ordinal)
            .Replace(">", "&gt;", StringComparison.Ordinal);
    }
}
