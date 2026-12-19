using System.Text;
using System.Text.RegularExpressions;

namespace Mountain.DirectoryAgent;

public static class LdapNames
{
    public static string Filter(string value) => Filter(Encoding.UTF8.GetBytes(value));
    public static string Filter(byte[] value) =>
        string.Concat(value.Select(b => $"\\{b:x2}"));
    public static string UserFilter(Guid id) =>
        $"(&(objectCategory=person)(objectClass=user)(objectGUID={Filter(id.ToByteArray())}))";
    public static string GuidBinding(Guid id) => $"<GUID={id:D}>";
    public static string EscapeRdn(string value)
    {
        if (value.Length == 0 || value.Contains('\0') || !ValueCodec.IsValidUnicode(value))
            throw AgentException.Validation();
        var result = new StringBuilder();
        for (var i = 0; i < value.Length; i++)
        {
            var c = value[i];
            if (",+\"\\<>;=".Contains(c) || c == '#' && i == 0 ||
                c == ' ' && (i == 0 || i == value.Length - 1))
                result.Append('\\');
            if (char.IsControl(c))
            {
                foreach (var b in Encoding.UTF8.GetBytes(c.ToString()))
                    result.Append($"\\{b:x2}");
            }
            else result.Append(c);
        }
        return result.ToString();
    }
}

public sealed partial class DistinguishedName
{
    private readonly string[][] rdns;
    public string Text { get; }
    public string FirstRdn { get; }
    public string RdnAttribute { get; }
    public string Parent { get; }
    private DistinguishedName(string text, string[][] components, string first, string type, string parent)
    {
        Text = text;
        rdns = components;
        FirstRdn = first;
        RdnAttribute = type;
        Parent = parent;
    }
    [GeneratedRegex(@"^(?:[A-Za-z][A-Za-z0-9-]*|[0-9]+(?:\.[0-9]+)+)$")]
    private static partial Regex TypeName();

    public static DistinguishedName Parse(string text)
    {
        if (string.IsNullOrEmpty(text) || text.Length > 8192 || text.Contains('\0') ||
            !ValueCodec.IsValidUnicode(text))
            throw AgentException.Validation();
        var parts = Split(text, ',');
        var result = new List<string[]>();
        string? firstType = null;
        foreach (var part in parts)
        {
            var avas = new List<string>();
            foreach (var ava in Split(part, '+'))
            {
                var equals = ava.IndexOf('=');
                if (equals < 1 || !TypeName().IsMatch(ava[..equals].Trim()))
                    throw AgentException.Validation();
                var type = ava[..equals].Trim();
                var encoded = ava[(equals + 1)..];
                if (encoded.Length == 0 || encoded[0] is ' ' or '#' || encoded[^1] == ' ' && !IsEscaped(encoded, encoded.Length - 1))
                    throw AgentException.Validation();
                var value = Decode(encoded);
                firstType ??= type;
                avas.Add(type.ToUpperInvariant() + "=" + value.Normalize().ToUpperInvariant());
            }
            result.Add(avas.Order(StringComparer.Ordinal).ToArray());
        }
        return new(text, result.ToArray(), parts[0], firstType!, string.Join(",", parts.Skip(1)));
    }
    public bool IsWithin(DistinguishedName root)
    {
        if (rdns.Length < root.rdns.Length) return false;
        return root.rdns.Select((r, i) =>
            r.SequenceEqual(rdns[rdns.Length - root.rdns.Length + i], StringComparer.Ordinal)).All(x => x);
    }
    private static List<string> Split(string text, char separator)
    {
        var output = new List<string>();
        var start = 0;
        for (var i = 0; i < text.Length; i++)
        {
            if (text[i] == '\\')
            {
                if (++i == text.Length) throw AgentException.Validation();
            }
            else if (text[i] == separator)
            {
                output.Add(text[start..i]);
                start = i + 1;
            }
        }
        output.Add(text[start..]);
        if (output.Any(string.IsNullOrEmpty)) throw AgentException.Validation();
        return output;
    }
    private static bool IsEscaped(string text, int index)
    {
        var count = 0;
        while (--index >= 0 && text[index] == '\\') count++;
        return (count & 1) != 0;
    }
    private static string Decode(string text)
    {
        using var bytes = new MemoryStream();
        for (var i = 0; i < text.Length; i++)
        {
            if (text[i] == '\\')
            {
                if (++i >= text.Length) throw AgentException.Validation();
                if (i + 1 < text.Length && Uri.IsHexDigit(text[i]) && Uri.IsHexDigit(text[i + 1]))
                {
                    bytes.WriteByte(Convert.ToByte(text.Substring(i, 2), 16));
                    i++;
                }
                else if (" ,+\"\\<>;=#".Contains(text[i]))
                    bytes.WriteByte((byte)text[i]);
                else throw AgentException.Validation();
            }
            else
            {
                if ("\"<>;=".Contains(text[i]) || char.IsControl(text[i]))
                    throw AgentException.Validation();
                var size = char.IsHighSurrogate(text[i]) ? 2 : 1;
                bytes.Write(Encoding.UTF8.GetBytes(text.Substring(i, size)));
                i += size - 1;
            }
        }
        try { return new UTF8Encoding(false, true).GetString(bytes.ToArray()); }
        catch (DecoderFallbackException) { throw AgentException.Validation(); }
    }
}
