using System.IO;
using System.Security.Cryptography;
using System.Text.Json;
using SafeCode.Core;

namespace SafeCode.Desktop;

internal sealed class SavedLoginStore(string path, Func<byte[], byte[]> protect, Func<byte[], byte[]> unprotect)
{
    private readonly string backup = path + ".previous";
    internal bool Exists => File.Exists(path) || File.Exists(backup);

    // The top-level fields retain the single-login format for older clients.
    private sealed record Entry(string Host, string Username, string Password, int Port = 22, string Note = "",
                                string? PrivateKeyPath = null, bool NeedsPassphrase = false)
    {
        internal ConnectionSettings Settings() => new(Host, Username, Password, Port)
        {
            PrivateKeyPath = PrivateKeyPath, NeedsPassphrase = NeedsPassphrase
        };
    }
    private sealed record Document(string Host, string Username, string Password, int Port = 22,
                                   Entry[]? Profiles = null, string Note = "",
                                   string? PrivateKeyPath = null, bool NeedsPassphrase = false);
    private static readonly object Sync = new();

    internal ConnectionSettings? Load() => ReadProfiles().FirstOrDefault()?.Settings();

    internal sealed record ServerProfile(string Host, string Username, int Port, string Note, bool Connected,
                                         bool UsesPrivateKey, bool NeedsPassphrase);
    internal ServerProfile[] List(Func<string, string, int, bool>? connected = null) =>
        ReadProfiles().Select(s => new ServerProfile(s.Host, s.Username, s.Port, s.Note,
            connected?.Invoke(s.Host, s.Username, s.Port) == true, s.PrivateKeyPath != null, s.NeedsPassphrase)).ToArray();

    internal string SetNote(string host, string username, int port, string note)
    {
        note = note.Trim();
        if (note.Length > 64 || note.Any(char.IsControl))
            throw new InvalidOperationException("请使用不超过 64 个字符的单行备注。");
        lock (Sync)
        {
            var entries = ReadProfiles();
            int index = Array.FindIndex(entries, s => Matches(s, host, username, port));
            if (index < 0) throw new InvalidOperationException("本机没有这条登录记录，请重新登录服务器后再保存备注。");
            entries[index] = entries[index] with { Note = note };
            Persist(entries[0], entries[1..]);
            return note;
        }
    }

    internal ConnectionSettings Find(string host, string username, int port) =>
        ReadProfiles().FirstOrDefault(s => Matches(s, host, username, port))?.Settings()
        ?? throw new InvalidOperationException("这条服务器记录已不可用，请重新填写登录信息。");

    internal void MoveHost(string oldHost, SshSession session)
    {
        // The last saved login may belong to another server if saving this one failed.
        lock (Sync)
        {
            var original = Find(oldHost, session.LoginUsername, session.Port);
            Save(original with { Host = session.Host }, original);
        }
    }

    private static bool Matches(Entry item, string host, string username, int port) =>
        string.Equals(item.Host, host, StringComparison.OrdinalIgnoreCase) &&
        item.Username == username && item.Port == port;

    private Entry[] ReadProfiles()
    {
        Exception? fault = null;
        foreach (string candidate in new[] { path, backup })
        {
            try { return Decode(File.ReadAllBytes(candidate)); }
            catch (FileNotFoundException) { }
            catch (DirectoryNotFoundException) { }
            catch (Exception error) when (error is CryptographicException or JsonException or IOException or UnauthorizedAccessException)
            {
                fault ??= error;
            }
        }
        if (fault != null)
            throw new IOException("无法解锁已保存的登录信息。请确认当前系统账户与保存时一致，或登录后重新保存。", fault);
        return [];
    }

    internal void Save(ConnectionSettings settings, ConnectionSettings? previousAddress = null)
    {
        lock (Sync)
        {
            Entry[] old;
            try { old = ReadProfiles(); }
            catch (IOException error) when (error.InnerException is CryptographicException or JsonException)
            {
                // A successful manual login can replace an unreadable legacy file.
                old = [];
            }
            var others = old.Where(s => !Matches(s, settings.Host, settings.Username, settings.Port) &&
                (previousAddress == null || !Matches(s, previousAddress.Host, previousAddress.Username, previousAddress.Port))).ToArray();
            var source = previousAddress ?? settings;
            var note = old.FirstOrDefault(s => Matches(s, source.Host, source.Username, source.Port))?.Note ?? "";
            // Only the reference belongs in the encrypted profile. Never copy a key or save its passphrase.
            Persist(new(settings.Host, settings.Username, settings.UsesPrivateKey ? "" : settings.Password,
                settings.Port, note, settings.PrivateKeyPath, settings.UsesPrivateKey && settings.NeedsPassphrase), others);
        }
    }

    private void Persist(Entry current, Entry[] others)
    {
        var document = new Document(current.Host, current.Username, current.Password, current.Port, others, current.Note,
                                    current.PrivateKeyPath, current.NeedsPassphrase);
        byte[] plain = JsonSerializer.SerializeToUtf8Bytes(document, JsonDefaults.Options);
        try
        {
            byte[] encrypted = protect(plain);
            Checkpoint();
            Write(path, encrypted);
        }
        finally { CryptographicOperations.ZeroMemory(plain); }
    }

    internal void Checkpoint()
    {
        lock (Sync)
        {
            if (!File.Exists(path)) return;
            byte[] previous;
            try
            {
                previous = File.ReadAllBytes(path);
                Decode(previous);
            }
            catch (Exception error) when (error is CryptographicException or JsonException or IOException or UnauthorizedAccessException)
            {
                return;
            }
            Write(backup, previous);
        }
    }

    private Entry[] Decode(byte[] encrypted)
    {
        byte[] plain = unprotect(encrypted);
        try
        {
            var document = JsonSerializer.Deserialize<Document>(plain, JsonDefaults.Options)
                ?? throw new JsonException("已保存的登录信息不完整。");
            Entry[] profiles = [new(document.Host, document.Username, document.Password, document.Port, document.Note,
                                    document.PrivateKeyPath, document.NeedsPassphrase),
                                .. document.Profiles ?? []];
            if (profiles.Any(s => s == null || string.IsNullOrWhiteSpace(s.Host) ||
                string.IsNullOrWhiteSpace(s.Username) || s.Password == null || s.Port is < 1 or > 65535 ||
                (s.PrivateKeyPath != null && (!Path.IsPathFullyQualified(s.PrivateKeyPath) || s.Password.Length != 0))))
                throw new JsonException("已保存的登录信息不完整。");
            return profiles;
        }
        finally { CryptographicOperations.ZeroMemory(plain); }
    }

    private static void Write(string target, byte[] encrypted)
    {
        Directory.CreateDirectory(Path.GetDirectoryName(target)!);
        string temporary = target + "." + Guid.NewGuid().ToString("N") + ".tmp";
        try
        {
            var options = new FileStreamOptions { Mode = FileMode.CreateNew, Access = FileAccess.Write, Share = FileShare.None };
            if (!OperatingSystem.IsWindows()) options.UnixCreateMode = UnixFileMode.UserRead | UnixFileMode.UserWrite;
            using (var stream = new FileStream(temporary, options))
            {
                stream.Write(encrypted);
                stream.Flush(true);
            }
            File.Move(temporary, target, true);
        }
        finally { File.Delete(temporary); }
    }
}
