using System.IO;
using System.Text.Json;
using System.Text.Json.Nodes;

namespace SafeCode.Desktop;

// Derive Ultra only from matching routes in the current Key's live catalog.
internal static class CodexEffortMenu
{
    private const string Base = "safecode-claude-desktop/";
    private const string Ultra = "safecode-claude-desktop-ultra/";

    internal static bool IsGptRoute(string id) =>
        id.StartsWith(Base, StringComparison.Ordinal) || id.StartsWith(Ultra, StringComparison.Ordinal) ||
        id.StartsWith("safecode-codex-gpt-", StringComparison.Ordinal) ||
        id.StartsWith("safecode-codex-ultra/gpt-", StringComparison.Ordinal);

    internal static bool Offered(JsonArray models)
    {
        var names = models.Select(row => (string?)row?["name"] ?? "").ToHashSet(StringComparer.Ordinal);
        return names.Any(name => name.StartsWith(Ultra, StringComparison.Ordinal) && name.Length > Ultra.Length &&
            names.Contains(Base + name[Ultra.Length..]));
    }

    // On macOS and Windows MSIX keep the normal row and use the
    // session's native Ultracode switch for the matching hidden route.
    internal static IReadOnlyDictionary<string,string> PrepareNativeModels(JsonArray models, bool useNativeUltracode)
    {
        var routes = new Dictionary<string,string>(StringComparer.Ordinal);
        if (!useNativeUltracode) return routes;
        var eligible = models.Where(row => (string?)row?["maxEffort"] is "max" or "xhigh")
            .Select(row => (string?)row?["name"]).ToHashSet(StringComparer.Ordinal);
        for (int i = models.Count - 1; i >= 0; --i)
        {
            if ((string?)models[i]?["name"] is not { } name ||
                !name.StartsWith(Ultra, StringComparison.Ordinal) || name.Length == Ultra.Length) continue;
            var normal = Base + name[Ultra.Length..];
            if (!eligible.Contains(normal)) continue;
            routes[normal] = name;
            models.RemoveAt(i);
        }
        return routes;
    }

    // Change only the top-level model token. Leave messages, tools, ordinary
    // effort and all other bytes intact, including for device recovery retries.
    internal static async Task<Stream> RouteAsync(Stream source, int length, string model, string route, CancellationToken ct)
    {
        var body = new MemoryStream(length + Ultra.Length - Base.Length);
        await source.CopyToAsync(body, ct);
        body.Position = 0;
        var bytes = body.GetBuffer().AsSpan(0, (int)body.Length);
        var reader = new Utf8JsonReader(bytes);
        int start = -1, end = -1;
        try
        {
            if (!reader.Read() || reader.TokenType != JsonTokenType.StartObject) return body;
            while (reader.Read())
            {
                if (reader.TokenType != JsonTokenType.PropertyName) continue;
                if (!reader.ValueTextEquals("model"u8)) { reader.Skip(); continue; }
                if (start >= 0 || !reader.Read() || reader.TokenType != JsonTokenType.String ||
                    !reader.ValueTextEquals(model)) return body;
                start = (int)reader.TokenStartIndex;
                end = (int)reader.BytesConsumed;
            }
        }
        catch (JsonException) { return body; } // Preserve the gateway's normal error response.
        if (start < 0) return body;
        var token = JsonSerializer.SerializeToUtf8Bytes(route);
        int size = bytes.Length - (end - start) + token.Length;
        if (size > body.Length) body.SetLength(size);
        var buffer = body.GetBuffer().AsSpan();
        buffer.Slice(end, bytes.Length - end).CopyTo(buffer[(start + token.Length)..]);
        token.CopyTo(buffer[start..]);
        body.SetLength(size);
        return body;
    }
}
