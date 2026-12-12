using System.Net;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.RegularExpressions;

namespace SafeCode.Core;

internal static class GatewayRelease
{
    private const string Repository = "Muchuaner/safe-code";
    private const string Api = "https://api.github.com/repos/" + Repository;
    private const string Raw = "https://raw.githubusercontent.com/" + Repository;
    // The last stable release before installer protocol markers were introduced.
    private const string LegacyTag = "v0.4.45";
    private const string LegacyCommit = "062f1d4507412920e3fa4dc93e1d3c858b0b3f89";
    private const string Directory = "tools/desktop-api/";
    private const string Remote = "src/SafeCode.Core/Remote/";
    private static readonly HttpClient Client = new(new HttpClientHandler { AllowAutoRedirect = false, UseCookies = false })
    {
        DefaultRequestHeaders = { { "User-Agent", "SafeCode-Gateway-Installer" } },
        MaxResponseContentBufferSize = 12 * 1024 * 1024
    };

    internal static async Task<Dictionary<string, string>?> DownloadAsync(Dictionary<string, string> bundled, CancellationToken ct)
    {
        using var deadline = CancellationTokenSource.CreateLinkedTokenSource(ct);
        deadline.CancelAfter(TimeSpan.FromSeconds(75));
        try
        {
            return await ResolveAsync(Client, bundled, deadline.Token);
        }
        catch (OperationCanceledException) when (!ct.IsCancellationRequested) { return null; }
        catch (HttpRequestException ex) when (ex.HttpRequestError is HttpRequestError.NameResolutionError or HttpRequestError.ConnectionError or HttpRequestError.ProxyTunnelError
            || ex.StatusCode is HttpStatusCode.TooManyRequests or HttpStatusCode.RequestTimeout || (int?)ex.StatusCode >= 500)
        { return null; }
        catch (HttpRequestException ex)
        { throw new IOException("无法验证 GitHub 正式发布源，请检查网络或更新客户端。", ex); }
        catch (Exception ex) when (ex is JsonException or KeyNotFoundException or InvalidOperationException or FormatException)
        { throw new InvalidDataException("GitHub 正式版的网关清单无效，请稍后重试。", ex); }
    }

    private static async Task<byte[]> ReadAsync(HttpClient http, string url, CancellationToken ct)
    {
        using var response = await http.GetAsync(url, ct);
        if (response.StatusCode == HttpStatusCode.Forbidden && response.Headers.TryGetValues("X-RateLimit-Remaining", out var limits)
            && limits.Contains("0"))
            throw new HttpRequestException("GitHub 请求额度暂时用完。", null, HttpStatusCode.TooManyRequests);
        response.EnsureSuccessStatusCode();
        return await response.Content.ReadAsByteArrayAsync(ct);
    }

    private static string BlobHash(byte[] data)
    {
        using var hash = IncrementalHash.CreateHash(HashAlgorithmName.SHA1);
        hash.AppendData(Encoding.ASCII.GetBytes(FormattableString.Invariant($"blob {data.Length}\0")));
        hash.AppendData(data);
        return Convert.ToHexStringLower(hash.GetHashAndReset());
    }

    internal static async Task<Dictionary<string, string>> ResolveAsync(HttpClient http, Dictionary<string,string> bundled, CancellationToken ct)
    {
        var tags = new SortedDictionary<Version, string>();
        for (int page = 1; ; page++)
        {
            using var list = JsonDocument.Parse(await ReadAsync(http, $"{Api}/releases?per_page=100&page={page}", ct));
            foreach (var release in list.RootElement.EnumerateArray())
            {
                if (release.GetProperty("draft").GetBoolean() || release.GetProperty("prerelease").GetBoolean()) continue;
                var tag = release.GetProperty("tag_name").GetString();
                if (tag is not null && Regex.IsMatch(tag, @"^v[0-9]+\.[0-9]+\.[0-9]+\z")
                    && Version.TryParse(tag[1..], out var version) && version >= new Version(0, 4, 45))
                    tags[version] = tag;
            }
            if (list.RootElement.GetArrayLength() < 100) break;
        }

        // Select the dashboard and server from one release tree, including for older protocol-v1 tags.
        var paths = bundled.Keys.ToDictionary(name => name switch
        {
            "desktop_gateway.py" or "codex_bridge.zip" => Remote + name,
            _ when name.StartsWith("web/", StringComparison.Ordinal) => name,
            _ => Directory + name
        });
        string supportedBridge = BlobHash(Convert.FromBase64String(bundled["codex_bridge.zip"]));
        foreach (var tag in tags.Values.Reverse())
        {
            string reference = tag == LegacyTag ? LegacyCommit : tag;
            using var tree = JsonDocument.Parse(await ReadAsync(http, $"{Api}/git/trees/{reference}?recursive=1", ct));
            if (tree.RootElement.GetProperty("truncated").GetBoolean())
                throw new InvalidDataException("GitHub 返回的网关文件清单不完整。");
            var entries = tree.RootElement.GetProperty("tree").EnumerateArray().ToDictionary(e => e.GetProperty("path").GetString()!);
            if (tag != LegacyTag && !entries.ContainsKey(Directory + "installer-protocol-v1")) continue;
            if (!paths.Keys.All(entries.ContainsKey))
                throw new InvalidDataException("GitHub 正式版缺少必需的网关组件。");
            if (entries[Remote + "codex_bridge.zip"].GetProperty("sha").GetString() != supportedBridge) continue;

            var downloads = new System.Collections.Concurrent.ConcurrentDictionary<string,string>();
            await Parallel.ForEachAsync(paths, new ParallelOptions { MaxDegreeOfParallelism = 4, CancellationToken = ct }, async (pair, token) =>
            {
                var file = entries[pair.Key];
                int size = file.GetProperty("size").GetInt32();
                if (file.GetProperty("type").GetString() != "blob" || file.GetProperty("mode").GetString() is not ("100644" or "100755")
                    || size <= 0 || size > 1536 * 1024)
                    throw new InvalidDataException("GitHub 网关组件的类型或大小不受支持。");
                byte[] data = await ReadAsync(http, $"{Raw}/{reference}/{pair.Key}", token);
                if (data.Length != size || BlobHash(data) != file.GetProperty("sha").GetString())
                    throw new InvalidDataException("GitHub 网关组件内容与正式版清单不一致，已停止安装。");
                downloads[pair.Value] = Convert.ToBase64String(data);
            });
            return new(downloads);
        }
        throw new InvalidDataException("GitHub 上没有此客户端支持的网关正式版，请先更新 Safe Code。");
    }
}
