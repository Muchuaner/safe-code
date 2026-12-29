using System.IO;
using System.Text.Json;
using SafeCode.Core;

namespace SafeCode.Desktop;

// A native picker grants access to a single file. The WebView only receives a
// temporary handle and cannot select an arbitrary path in a connect request.
internal sealed class SshLogin
{
    private sealed record Selection(string Id, string Path);
    private volatile Selection? selected;

    internal object Select(string path)
    {
        if (!Path.IsPathFullyQualified(path))
            throw new InvalidOperationException("请选择本机 SSH 私钥文件。");
        var file = new Selection(Guid.NewGuid().ToString("N"), path);
        selected = file;
        return new { keyId = file.Id, name = Path.GetFileName(path) };
    }

    internal void ClearSelection() => selected = null;

    internal static object? ForLoginForm(ConnectionSettings? settings) =>
        settings is { UsesPrivateKey: true }
            ? new { settings.Host, settings.Username, settings.Port, savedProfile = true,
                    settings.UsesPrivateKey, settings.NeedsPassphrase }
            : settings;

    internal (ConnectionSettings Settings, bool UseSaved) Resolve(JsonElement args, SavedLoginStore store, SshSession? current = null)
    {
        string Read(string name) => args.TryGetProperty(name, out var value) ? value.GetString() ?? "" : "";
        // Credential updates are confined to the active SSH endpoint.
        string host = current?.Host ?? Read("host"), username = current?.LoginUsername ?? Read("username");
        int port = current?.Port ?? (args.TryGetProperty("port", out var number) ? number.GetInt32() : 22);
        bool saved = args.TryGetProperty("savedProfile", out var flag) && flag.ValueKind == JsonValueKind.True;
        bool picked = args.TryGetProperty("keyId", out var keyId);
        if ((saved && (picked || current != null)) || ((picked || saved) && args.TryGetProperty("password", out _)))
            throw new ArgumentException("请选择一种 SSH 登录方式。");

        ConnectionSettings settings;
        if (saved)
            settings = store.Find(host, username, port);
        else if (picked)
        {
            var file = selected;
            if (file == null || file.Id != keyId.GetString())
                throw new InvalidOperationException("SSH 私钥选择已失效，请重新选择文件。");
            settings = new(host, username, "", port) { PrivateKeyPath = file.Path };
        }
        else
            settings = new(host, username, Read("password"), port);

        string passphrase = Read("passphrase");
        if (passphrase.Length > 0)
        {
            if (!settings.UsesPrivateKey) throw new ArgumentException("请先选择 SSH 私钥文件。");
            settings = settings with { Passphrase = passphrase, NeedsPassphrase = true };
        }
        return (settings, saved);
    }
}
