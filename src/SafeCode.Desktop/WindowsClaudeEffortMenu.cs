using System.IO;
using System.Security.Cryptography;
using System.Text;

namespace SafeCode.Desktop;

internal static class WindowsClaudeEffortMenu
{
    private const string Version = "18.35363.2";
    private const string Module = "c41507aab-1XcpQH53.js";
    private const string Original = "2cb2d0ed7ac2cb3c722553aa114a62b722a9be807aaf74233559737c5eefc611";

    private static string Hash(byte[] data) => Convert.ToHexStringLower(SHA256.HashData(data));

    private static byte[] Adapt(byte[] source)
    {
        if (Hash(source) != Original)
            throw new InvalidDataException("菜单文件与已验证的 Claude Desktop 版本不匹配，已保留原菜单。");
        using var adapter = typeof(WindowsClaudeEffortMenu).Assembly.GetManifestResourceStream("SafeCode.CodexEffortMenu.mjs")
            ?? throw new InvalidDataException("安装包缺少 GPT 菜单组件，请重新安装 Safe Code。");
        using var reader = new StreamReader(adapter);
        const string start = "o(ue,{surface:\"code\"";
        const string end = "children:bt})),Rt=";
        string code = Encoding.UTF8.GetString(source)
            .Replace(start, "o(ue,safeCodeModelMenu({surface:\"code\"", StringComparison.Ordinal)
            .Replace(end, "children:bt},Y,q,_))),Rt=", StringComparison.Ordinal);
        return Encoding.UTF8.GetBytes(code + "\n" + reader.ReadToEnd().ReplaceLineEndings("\n") + "\n");
    }

    // Some standalone Windows builds have a loose renderer tree. Never modify a
    // package, an ASAR seal, an executable, or files outside the verified tree.
    internal static bool PrepareLoose(string resources, string? version, bool enabled)
    {
        if (version != Version || File.Exists(Path.Combine(resources, "ion-dist.asar"))) return false;
        var path = resources;
        foreach (var part in new[] { "", "ion-dist", "assets", "v1", Module })
        {
            if (part.Length != 0) path = Path.Combine(path, part);
            if (!Path.Exists(path) || File.GetAttributes(path).HasFlag(FileAttributes.ReparsePoint)) return false;
        }
        var backup = path + ".safecode-original";
        byte[] Read(string file)
        {
            var info = new FileInfo(file);
            if (!info.Exists || info.Length > 128 * 1024 || info.Attributes.HasFlag(FileAttributes.ReparsePoint))
                throw new InvalidDataException("Claude Desktop 菜单资源已变化，请核对安装版本。");
            return File.ReadAllBytes(file);
        }
        var current = Read(path);
        bool unmodified = Hash(current) == Original;
        if (unmodified && !enabled) return true;
        if (!unmodified && !File.Exists(backup)) return false;
        byte[] source = unmodified ? current : Read(backup);
        if (Hash(source) != Original) return false;
        var updated = Adapt(source);
        if (!unmodified && !current.AsSpan().SequenceEqual(updated)) return false;
        if (enabled && !unmodified) return true;
        if (enabled)
        {
            if (!Path.Exists(backup)) DesktopKeyAccess.WriteProfileFile(backup, source, overwrite:false);
            if (Hash(Read(backup)) != Original) return false;
        }
        DesktopKeyAccess.WriteProfileFile(path, enabled ? updated : source, temp => {
            if (!Read(path).AsSpan().SequenceEqual(current)) throw new IOException("Claude Desktop 正在更新，请稍后再试。");
            File.Move(temp, path, overwrite:true);
        });
        return true;
    }
}
