using System.Globalization;
using System.IO;
using System.Net;
using System.Net.Http;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using System.Text.RegularExpressions;

namespace SafeCode.Desktop;

internal static class DesktopWebHistory
{
    private const string Endpoint = "/v1/desktop-history";
    private const string Followups = "/v1/desktop-followups";
    private const string MirrorFormat = "text-auto-v1/";
    private const int ResponseLimit = 40 * 1024 * 1024;
    private const long PrefetchLimit = 96 * 1024 * 1024;
    private sealed record Entry(string Stamp, string Cwd);
    private sealed record Pending(string Project, string Scope, string Session, string Title, long Updated,
                                  Entry Entry, bool Placeholder);
    private sealed class HistoryAuthorizationException() : HttpRequestException(
        "CloudCLI 网页授权不可用。请签发 Key 的网关管理员在 Safe Code「网关设置」核对 CloudCLI 网页账号授权。",null,HttpStatusCode.ServiceUnavailable);

    internal static async Task SyncFollowupsAsync(HttpClient gateway, string userData, string? organization,
                                                  CancellationToken ct)
    {
        var accountRoot = AccountRoot(userData);
        if (accountRoot == null || !Directory.Exists(accountRoot)) return;
        var roots = organization != null
            ? new[]{Path.Combine(accountRoot, Uuid(organization))}
            : Directory.EnumerateDirectories(accountRoot).Where(path => Guid.TryParse(Path.GetFileName(path),out _)).Take(2).ToArray();
        if (roots.Length != 1) return;
        var root = roots[0];
        if (!Directory.Exists(root)) return;
        using var index = await GetAsync(gateway,Followups,optional:true,ct);
        if (index is null) return;
        var scopes = index.RootElement.GetProperty("scopes").EnumerateArray()
                          .Select(value => Uuid(value.GetString())).ToHashSet();
        ct.ThrowIfCancellationRequested();
        if (scopes.Count == 0) return;
        var nativeProjects = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.UserProfile),".claude","projects");
        var records = Directory.EnumerateFiles(root,"local_*.json").Select(path =>
        {
            using var metadata = JsonDocument.Parse(File.ReadAllBytes(path));
            return (Path:path, Scope:Text(metadata.RootElement,"cliSessionId"));
        }).Where(row => row.Scope is not null && scopes.Contains(row.Scope));
        await Parallel.ForEachAsync(records, new ParallelOptions { MaxDegreeOfParallelism=4,CancellationToken=ct },
            async (row, token) =>
            {
                using var batch = await GetAsync(gateway,Followups+"/"+row.Scope,optional:true,token);
                if (batch is not null) ApplyFollowups(batch.RootElement,row.Path,nativeProjects);
            });
    }

    internal static int ApplyFollowups(JsonElement batch, string metadataPath, string nativeProjects)
    {
        var records = batch.GetProperty("messages");
        var hasResume = batch.TryGetProperty("resume",out var resume) && resume.ValueKind == JsonValueKind.Object;
        if (records.GetArrayLength() == 0 && !hasResume) return 0;
        var earliest = batch.TryGetProperty("after",out var after) ? after.GetInt64() : 0;
        var metadataBytes = File.ReadAllBytes(metadataPath);
        var metadata = JsonNode.Parse(metadataBytes)!.AsObject();
        var cli = Uuid((string?)metadata["cliSessionId"]);
        var cwd = (string?)metadata["cwd"];
        if (string.IsNullOrEmpty(cwd) || !Path.IsPathFullyQualified(cwd)) return 0;
        var project = Regex.Replace(cwd,@"[^A-Za-z0-9]","-");
        var transcript = Path.Combine(nativeProjects,project,cli+".jsonl");
        if (!File.Exists(transcript) && Directory.Exists(nativeProjects))
        {
            var candidates = Directory.EnumerateDirectories(nativeProjects).Select(path => Path.Combine(path,cli+".jsonl"))
                                      .Where(File.Exists).Take(2).ToArray();
            if (candidates.Length != 1) return 0;
            transcript = candidates[0];
        }
        if (!File.Exists(transcript) || File.GetAttributes(transcript).HasFlag(FileAttributes.ReparsePoint) ||
            File.GetAttributes(Path.GetDirectoryName(transcript)!).HasFlag(FileAttributes.ReparsePoint) ||
            File.GetAttributes(metadataPath).HasFlag(FileAttributes.ReparsePoint)) return 0;
        var original = new FileInfo(transcript);
        var length = original.Length;
        var modified = original.LastWriteTimeUtc;
        if (length == 0 || length > 64 * 1024 * 1024) return 0;
        var history = File.ReadAllBytes(transcript);
        var seen = new HashSet<string>();
        var recent = new List<string>();
        string? parent = null, lastRole = null, lastUserText = null;
        long lastUserAt = 0;
        int assistantCount = 0, lastAssistantLine = -1;
        var lines = Encoding.UTF8.GetString(history).Split('\n');
        for (int index = 0; index < lines.Length; index++)
        {
            var line = lines[index];
            if (string.IsNullOrWhiteSpace(line)) continue;
            using var entry = JsonDocument.Parse(line);
            var frame = entry.RootElement;
            var id = Text(frame,"uuid");
            if (id is null || Text(frame,"sessionId") != cli) continue;
            seen.Add(id);
            var role = Text(frame,"type");
            if (role is not ("user" or "assistant")) continue;
            parent = id;
            lastRole = role;
            if (role == "user")
            {
                lastUserText = frame.TryGetProperty("message",out var user) &&
                    user.ValueKind == JsonValueKind.Object && user.TryGetProperty("content",out var userContent)
                    ? UserPrompt(userContent) : null;
                lastUserAt = Timestamp(frame,"timestamp",0);
                assistantCount = 0;
            }
            else
            {
                assistantCount++;
                lastAssistantLine = index;
            }
            if (role != "assistant" || Timestamp(frame,"timestamp",0) < earliest ||
                !frame.TryGetProperty("message",out var message) ||
                !message.TryGetProperty("content",out var parts)) continue;
            if (parts.ValueKind == JsonValueKind.Array)
                recent.Add(string.Concat(parts.EnumerateArray().Select(part => Text(part,"text"))));
        }
        if (parent is null) return 0;
        var matches = hasResume && MatchesRecoveredTurn(resume,lastUserText,lastUserAt);
        var recover = lastRole == "user" && matches;
        if (!recover && lastRole != "assistant") return 0;

        var activity = (long?)metadata["lastActivityAt"] ?? 0;
        var count = 0;
        if (matches && lastRole == "assistant" && assistantCount == 1 &&
            FinishPartialTurn(lines[lastAssistantLine], Text(resume,"text") ?? "") is {} completed)
        {
            lines[lastAssistantLine] = completed;
            history = Encoding.UTF8.GetBytes(string.Join("\n",lines));
            recent.Add(resume.GetProperty("text").GetString()!);
            activity = Math.Max(activity,Timestamp(resume,"timestamp",0));
            count++;
        }
        using var appended = new MemoryStream();
        if (history[^1] != (byte)'\n') appended.WriteByte((byte)'\n');
        var pending = recover ? new[]{resume}.Concat(records.EnumerateArray()) : records.EnumerateArray().AsEnumerable();
        foreach (var record in pending)
        {
            var id = Uuid(Text(record,"id"));
            var text = record.GetProperty("text").GetString() ?? "";
            if (seen.Contains(id) || text.Length == 0 || recent.Any(value => value.Contains(text,StringComparison.Ordinal)))
                continue;
            var timestamp = record.GetProperty("timestamp").GetInt64();
            var model = Text(record,"model") ?? (string?)metadata["model"] ?? "claude";
            var body = recover && count == 0 ? text : "\n\n"+text;
            if (recover && count == 0) recent.Add(text);
            var message = new { id="msg_"+id.Replace("-",""),type="message",role="assistant",model,
                  content=new[]{new {type="text",text=body}},stop_reason="end_turn",
                  usage=new {input_tokens=0,output_tokens=0} };
            JsonSerializer.Serialize(appended,new { parentUuid=parent,isSidechain=false,userType="external",cwd,
                sessionId=cli,timestamp=DateTimeOffset.FromUnixTimeMilliseconds(timestamp).ToString("O"),
                type="assistant",uuid=id,message });
            appended.WriteByte((byte)'\n');
            parent = id;
            activity = Math.Max(activity,timestamp);
            count++;
        }
        if (count == 0) return 0;
        original.Refresh();
        if (original.Length != length || original.LastWriteTimeUtc != modified ||
            !File.ReadAllBytes(metadataPath).AsSpan().SequenceEqual(metadataBytes))
            throw new IOException("桌面会话正在写入，已保留原记录。");
        metadata["lastAssistantUuid"] = parent;
        metadata["lastAssistantCliSessionId"] = cli;
        metadata["lastActivityAt"] = activity;
        var tail = appended.GetBuffer().AsSpan(0, checked((int)appended.Length));
        DesktopKeyAccess.WriteProfileFile(transcript, tail.IsEmpty ? history : [.. history, .. tail]);
        DesktopKeyAccess.WriteProfileFile(metadataPath,JsonSerializer.SerializeToUtf8Bytes(metadata));
        return count;
    }

    private static string? UserPrompt(JsonElement content)
    {
        if (content.ValueKind == JsonValueKind.String) return content.GetString();
        if (content.ValueKind != JsonValueKind.Array) return null;
        var parts = content.EnumerateArray().ToArray();
        if (parts.Any(part => part.ValueKind != JsonValueKind.Object || Text(part,"type") == "tool_result"))
            return null;
        return string.Join("\n",parts.Where(part => Text(part,"type") == "text").Select(part => Text(part,"text")));
    }

    private static bool MatchesRecoveredTurn(JsonElement resume, string? prompt, long userAt)
    {
        var started = Timestamp(resume,"started",0);
        // Require the same visible prompt and a nearby timestamp in the same native session.
        if (prompt == null || userAt <= 0 || started <= 0 || userAt < started-300_000 || userAt > started+30_000)
            return false;
        var clean = Regex.Replace(prompt,@"<system-reminder>.*?</system-reminder>","",RegexOptions.Singleline).Trim();
        return clean.Length > 0 && Convert.ToHexStringLower(SHA256.HashData(Encoding.UTF8.GetBytes(clean))) == Text(resume,"prompt");
    }

    private static string? FinishPartialTurn(string line, string reply)
    {
        var frame = JsonNode.Parse(line)!.AsObject();
        if (frame["isSidechain"]?.GetValue<bool>() == true || frame["message"] is not JsonObject message ||
            message["content"] is not JsonArray parts || parts.Any(part => part is not JsonObject obj ||
                (string?)obj["type"] is not ("text" or "thinking" or "redacted_thinking")))
            return null;
        var textParts = parts.OfType<JsonObject>().Where(part => (string?)part["type"] == "text").ToArray();
        var partial = string.Concat(textParts.Select(part => (string?)part["text"]));
        if (partial.Length == 0 || partial.Length >= reply.Length || !reply.StartsWith(partial,StringComparison.Ordinal))
            return null;
        textParts[^1]["text"] = (string?)textParts[^1]["text"] + reply[partial.Length..];
        message["stop_reason"] = "end_turn";
        return frame.ToJsonString();
    }

    internal static void MergeLocalHistory(string userData,string organization,IEnumerable<string> previous)
    {
        var root=SessionRoot(userData,organization);
        if (root is null) return;
        var marker=Path.Combine(root,"safecode-migrated-organizations.json");
        var migrated=File.Exists(marker)
            ? JsonSerializer.Deserialize<HashSet<string>>(File.ReadAllBytes(marker)) ?? []
            : new HashSet<string>(StringComparer.Ordinal);
        foreach (var id in previous.Select(Uuid).Distinct())
        {
            if (id == organization || migrated.Contains(id)) continue;
            var source=Path.Combine(Path.GetDirectoryName(root)!,id);
            if (!Directory.Exists(source) || File.GetAttributes(source).HasFlag(FileAttributes.ReparsePoint)) continue;
            foreach (var file in Directory.EnumerateFiles(source,"local_*.json"))
            {
                var name=Path.GetFileName(file);
                var destination=Path.Combine(root,name);
                if (!Guid.TryParse(Path.GetFileNameWithoutExtension(name)[6..],out _) ||
                    File.Exists(destination) || File.GetAttributes(file).HasFlag(FileAttributes.ReparsePoint)) continue;
                var bytes=File.ReadAllBytes(file);
                var metadata=JsonNode.Parse(bytes)?.AsObject() ?? throw new InvalidDataException("无法读取旧桌面会话。");
                if (metadata["stagedTranscriptPath"]?.GetValue<string>() is string staged &&
                    Path.GetDirectoryName(staged) == Path.Combine(source,"imported-staging") &&
                    File.Exists(staged) && !File.GetAttributes(staged).HasFlag(FileAttributes.ReparsePoint) &&
                    !File.GetAttributes(Path.GetDirectoryName(staged)!).HasFlag(FileAttributes.ReparsePoint))
                {
                    var transcript=Path.Combine(root,"imported-staging",Path.GetFileName(staged));
                    DesktopKeyAccess.WriteProfileFile(transcript,File.ReadAllBytes(staged));
                    metadata["stagedTranscriptPath"]=transcript;
                    bytes=JsonSerializer.SerializeToUtf8Bytes(metadata);
                }
                DesktopKeyAccess.WriteProfileFile(destination,bytes);
            }
            migrated.Add(id);
            DesktopKeyAccess.WriteProfileFile(marker,JsonSerializer.SerializeToUtf8Bytes(migrated));
        }
    }

    internal static async Task PrefetchAsync(HttpClient gateway, string userData, string dataDirectory,
                                             string organization, Func<byte[],byte[]> protect, CancellationToken ct,
                                             string? source=null)
    {
        var root = SessionRoot(userData,organization);
        if (root is null) return;
        using var index = await GetAsync(gateway,Endpoint,optional:true,ct,prefetch:true);
        if (index is null) return;
        var cache = HistoryCache(dataDirectory,source??organization,root);
        if (!index.RootElement.GetProperty("developer").GetBoolean())
        {
            PruneCache(cache,[]);
            return;
        }
        if (!index.RootElement.TryGetProperty("deferredSessions",out var deferred)) return;
        var running = deferred.EnumerateArray().Select(row => row.GetString()).ToHashSet();
        var before = ReadManifest(ManifestPath(root,source));
        var nativeIds = NativeSessionIds(root);
        var pending = new List<(string File,string Project,string Session,string Scope,long Updated)>();
        foreach (var project in index.RootElement.GetProperty("projects").EnumerateArray())
        {
            var id = Uuid(Text(project,"id"));
            foreach (var row in project.GetProperty("sessions").EnumerateArray())
            {
                var session = Uuid(Text(row,"id"));
                var scope = Uuid(Text(row,"scope"));
                if (running.Contains(session) || SkipMirror(root,row,scope,session,nativeIds)) continue;
                var stamp = HistoryStamp(row);
                if (before.TryGetValue(scope,out var prior) && prior.Stamp == stamp &&
                    File.Exists(Path.Combine(root,"local_"+scope+".json"))) continue;
                pending.Add((CacheFile(scope,stamp),id,session,scope,Timestamp(row,"updated",0)));
            }
        }
        if (!IsPartial(index.RootElement))
            PruneCache(cache,pending.Select(row => row.File).ToHashSet(StringComparer.Ordinal));
        Directory.CreateDirectory(cache);
        long bytes = Directory.EnumerateFiles(cache,"*.aes").Sum(path => new FileInfo(path).Length);
        foreach (var row in pending.OrderByDescending(row => row.Updated))
        {
            ct.ThrowIfCancellationRequested();
            if (bytes >= PrefetchLimit) break;
            var path = Path.Combine(cache,row.File);
            if (File.Exists(path)) continue;
            try
            {
                using var document = await GetAsync(gateway,$"{Endpoint}/{row.Project}/{row.Session}",optional:true,ct,prefetch:true);
                if (document is null || Text(document.RootElement,"scope") != row.Scope ||
                    document.RootElement.GetProperty("messages").GetArrayLength() == 0) continue;
                var plain = JsonSerializer.SerializeToUtf8Bytes(document.RootElement);
                try
                {
                    if (plain.LongLength > ResponseLimit || plain.LongLength + 4096 > PrefetchLimit - bytes) continue;
                    var encrypted = protect(plain);
                    if (encrypted.LongLength > PrefetchLimit - bytes) continue;
                    DesktopKeyAccess.WriteProfileFile(path,encrypted);
                    bytes += encrypted.LongLength;
                }
                finally { CryptographicOperations.ZeroMemory(plain); }
            }
            catch (HttpRequestException error) when (CanDeferSession(error,ct)) { }
        }
    }

    internal static async Task SyncAsync(HttpClient gateway, string userData, string dataDirectory,
                                        string organization, string fallbackModel, CancellationToken ct,
                                        Func<byte[],byte[]>? unprotect=null,string? source=null)
    {
        using var index = await GetAsync(gateway, Endpoint, optional:true, ct);
        if (index is null) return;
        var root = SessionRoot(userData,organization);
        if (root is null) return;
        var cache = HistoryCache(dataDirectory,source??organization,root);
        var staging = Path.Combine(root, "imported-staging");
        var manifest = ManifestPath(root,source);
        var before = ReadManifest(manifest);
        var enabled = index.RootElement.GetProperty("developer").GetBoolean();
        var partial = IsPartial(index.RootElement);
        if (!enabled) PruneCache(cache,[]);
        var projectManifest = Path.Combine(root,source is null?"safecode-web-projects.json":$"safecode-web-projects-{Uuid(source)}.json");
        var inactiveHistory = OtherManifests(root,"safecode-web-history",manifest).ToArray();
        var inactiveProjects = OtherManifests(root,"safecode-web-projects",projectManifest).ToArray();
        var otherEntries = inactiveHistory.SelectMany(ReadManifest).ToLookup(entry => entry.Key, entry => entry.Value);
        var oldFolders = inactiveProjects.Append(projectManifest).Where(File.Exists).SelectMany(path =>
            JsonSerializer.Deserialize<string[]>(File.ReadAllBytes(path)) ?? []).ToHashSet();
        if (!enabled && before.Count == 0 && otherEntries.Count == 0 && oldFolders.Count == 0) return;
        var projects = Path.Combine(dataDirectory, "CloudCLI Projects", organization);
        var removed = new HashSet<string>();
        var next = new Dictionary<string, Entry>();
        var pending = new List<Pending>();
        if (enabled)
        {
            var nativeIds = NativeSessionIds(root);
            if (index.RootElement.TryGetProperty("removedScopes", out var stale))
                foreach (var value in stale.EnumerateArray()) removed.Add(Uuid(value.GetString()));
            foreach (var project in index.RootElement.GetProperty("projects").EnumerateArray())
            {
                var id = Uuid(Text(project, "id"));
                var name = Regex.Replace(Text(project, "name") ?? "", @"[^\p{L}\p{M}\p{N} ._()·-]", "_").Trim(' ', '.');
                var directory = Text(project,"directory");
                var placeholder = directory == null || !Path.IsPathFullyQualified(directory) || !Directory.Exists(directory);
                var cwd = placeholder
                    ? Path.Combine(projects, id, name.Length == 0 ? "CloudCLI" : name[..Math.Min(name.Length, 60)])
                    : directory!;
                foreach (var row in project.GetProperty("sessions").EnumerateArray())
                {
                    var scope = Uuid(Text(row, "scope"));
                    var session = Uuid(Text(row, "id"));
                    if (SkipMirror(root,row,scope,session,nativeIds)) continue;
                    var updated = Timestamp(row, "updated", 0);
                    var stamp = HistoryStamp(row);
                    var entry = new Entry(stamp, cwd);
                    var metadata = Path.Combine(root, "local_"+scope+".json");
                    if (File.Exists(metadata) && !IsStagedMirror(metadata,staging,scope)) continue;
                    if (partial && otherEntries.Contains(scope) && !before.ContainsKey(scope)) continue;
                    next.Add(scope, entry);
                    if (before.TryGetValue(scope, out var prior) && File.Exists(metadata))
                    {
                        if (!prior.Stamp.StartsWith(MirrorFormat,StringComparison.Ordinal))
                            MigrateMirror(metadata, staging, scope);
                        else
                            SetMissingMirrorMode(metadata);
                        if ((prior == entry || prior == new Entry(stamp[MirrorFormat.Length..],cwd)) &&
                            (!placeholder || Directory.Exists(cwd)))
                            continue;
                    }
                    pending.Add(new(id, scope, session, Text(row, "title") ?? "CloudCLI", updated, entry, placeholder));
                }
            }
        }
        Directory.CreateDirectory(staging);
        // Register ownership before writing the first visible record. If a launch
        // is interrupted, the next run can refresh or hide those exact records.
        var tracked = new Dictionary<string, Entry>(before);
        foreach (var (scope, entry) in next)
            tracked.TryAdd(scope, entry with { Stamp = "" });
        DesktopKeyAccess.WriteProfileFile(manifest, JsonSerializer.SerializeToUtf8Bytes(tracked));
        var retry = new System.Collections.Concurrent.ConcurrentBag<string>();
        HttpRequestException? exportFailure = null;
        await Parallel.ForEachAsync(pending, new ParallelOptions { MaxDegreeOfParallelism = 2, CancellationToken = ct },
            async (row, token) =>
            {
                try
                {
                    var file = Path.Combine(cache,CacheFile(row.Scope,row.Entry.Stamp));
                    using var response = ReadCached(file,unprotect) ??
                        await GetAsync(gateway, $"{Endpoint}/{row.Project}/{row.Session}", optional:false, token);
                    if (Text(response!.RootElement, "scope") != row.Scope)
                        throw new InvalidDataException("CloudCLI 返回了错误的网页会话。");
                    var messages = response.RootElement.GetProperty("messages");
                    if (!WriteSession(root, staging, row, messages, fallbackModel)) retry.Add(row.Scope);
                }
                catch (HttpRequestException error) when (CanDeferSession(error,token))
                {
                    retry.Add(row.Scope);
                    if (error.StatusCode is HttpStatusCode.BadGateway or HttpStatusCode.ServiceUnavailable or HttpStatusCode.GatewayTimeout)
                        Interlocked.CompareExchange(ref exportFailure,error,null);
                }
            });
        bool allDeferred = exportFailure != null && retry.Count == pending.Count;
        if (allDeferred) partial = true;
        // A missing, unfinished or temporarily unreadable transcript is eligible for the next sync.
        foreach (var scope in retry) next[scope] = next[scope] with { Stamp = "" };
        if (partial)
        {
            foreach (var (scope, entry) in before) next.TryAdd(scope,entry);
        }
        else
        {
            // The complete index authorizes this source's mirrors. Hide other
            // staged records, retaining their metadata and transcript on disk.
            var keep = next.Keys.Except(retry.Where(scope => otherEntries.Contains(scope) && !before.ContainsKey(scope)));
            foreach (var scope in before.Keys.Concat(otherEntries.Select(entry => entry.Key)).Concat(removed).Except(keep))
            {
                Uuid(scope);
                var file = Path.Combine(root, "local_"+scope+".json");
                if (IsStagedMirror(file,staging,scope))
                    File.Move(file, Path.Combine(staging, "safecode-inactive-"+scope+".json"), overwrite:true);
            }
            foreach (var path in inactiveHistory.Concat(inactiveProjects)) File.Delete(path);
        }
        var folders = next.Values.Select(entry => entry.Cwd)
            .Where(folder => IsManagedProject(folder,projects) && Directory.Exists(folder)).ToHashSet();
        if (partial) folders.UnionWith(oldFolders);
        var previousFolders = oldFolders.Concat(before.Values.Select(entry => entry.Cwd))
            .Concat(otherEntries.SelectMany(entries => entries).Select(entry => entry.Cwd));
        foreach (var folder in partial ? [] : previousFolders.Distinct().Except(folders))
        {
            var parent = Path.GetDirectoryName(folder);
            if (!IsManagedProject(folder,projects) || parent == null || !Directory.Exists(folder) ||
                File.GetAttributes(parent).HasFlag(FileAttributes.ReparsePoint)) continue;
            // Only remove empty directories directly created by this mirror.
            foreach (var path in new[] {folder, parent})
                if (Directory.Exists(path) && !File.GetAttributes(path).HasFlag(FileAttributes.ReparsePoint) &&
                    !Directory.EnumerateFileSystemEntries(path).Any()) Directory.Delete(path);
        }
        DesktopKeyAccess.WriteProfileFile(projectManifest, JsonSerializer.SerializeToUtf8Bytes(folders));
        DesktopKeyAccess.WriteProfileFile(manifest, JsonSerializer.SerializeToUtf8Bytes(next));
        if (allDeferred)
            throw new HttpRequestException("本次需要更新的会话均未读到，已保留原历史。"+exportFailure!.Message,
                                          exportFailure,exportFailure.StatusCode);
    }

    private static bool IsPartial(JsonElement index) =>
        index.TryGetProperty("partial",out var partial) && partial.ValueKind==JsonValueKind.True;

    private static bool CanDeferSession(HttpRequestException error,CancellationToken ct) =>
        !ct.IsCancellationRequested && error is not HistoryAuthorizationException &&
        (error.StatusCode is HttpStatusCode.NotFound or HttpStatusCode.Conflict or HttpStatusCode.RequestEntityTooLarge or
            HttpStatusCode.TooManyRequests or HttpStatusCode.BadGateway or HttpStatusCode.ServiceUnavailable or HttpStatusCode.GatewayTimeout ||
         error.StatusCode is null && error.HttpRequestError!=HttpRequestError.SecureConnectionError);

    // Windows packaged installations may read managed profiles from the package cache
    // while the running Desktop keeps its signed-in account and sessions in LocalAppData.
    private static string[] AccountDirectories(string userData) => OperatingSystem.IsWindows()
        ? [userData, DesktopKeyAccess.WindowsUserData(null), .. DesktopKeyAccess.WindowsPackageFamilies.Select(DesktopKeyAccess.WindowsUserData)]
        : [userData];

    private static string? AccountRoot(string userData) => FindAccountRoot(AccountDirectories(userData));

    internal static string? FindAccountRoot(params string[] userDirectories) => AccountRoots(userDirectories).FirstOrDefault();

    private static IEnumerable<string> AccountRoots(string[] userDirectories)
    {
        var comparer = OperatingSystem.IsWindows() ? StringComparer.OrdinalIgnoreCase : StringComparer.Ordinal;
        Guid activeAccount = Guid.Empty;
        foreach (var directory in userDirectories.Distinct(comparer))
        {
            var path = Path.Combine(directory,"config.json");
            if (!File.Exists(path)) continue;
            Guid account;
            try
            {
                using var config = JsonDocument.Parse(File.ReadAllBytes(path));
                if (!Guid.TryParse(Text(config.RootElement,"lastKnownAccountUuid"),out account) || account == Guid.Empty)
                    continue;
            }
            catch (Exception error) when (activeAccount != Guid.Empty &&
                error is (IOException or UnauthorizedAccessException or JsonException))
            {
                continue;
            }
            if (activeAccount == Guid.Empty) activeAccount = account;
            if (account == activeAccount)
                yield return Path.Combine(directory,"claude-code-sessions",account.ToString("D"));
        }
    }

    internal static string? SessionRoot(string userData,string organization) =>
        AccountRoot(userData) is { } account ? Path.Combine(account,Uuid(organization)) : null;

    private static string ManifestPath(string root,string? source) => Path.Combine(root,
        source is null?"safecode-web-history.json":$"safecode-web-history-{Uuid(source)}.json");

    private static Dictionary<string,Entry> ReadManifest(string path) =>
        File.Exists(path) ? JsonSerializer.Deserialize<Dictionary<string,Entry>>(File.ReadAllBytes(path)) ?? new() : new();

    private static IEnumerable<string> OtherManifests(string root,string prefix,string active)
    {
        if (!Directory.Exists(root)) yield break;
        foreach (var path in Directory.EnumerateFiles(root,prefix+"*.json"))
        {
            var name = Path.GetFileNameWithoutExtension(path);
            if (path != active && (name == prefix || name.StartsWith(prefix+"-",StringComparison.Ordinal) &&
                Guid.TryParseExact(name[(prefix.Length+1)..],"D",out _)))
                yield return path;
        }
    }

    private static bool IsManagedProject(string folder,string projects) =>
        Path.IsPathFullyQualified(folder) && Path.GetFullPath(folder) == folder &&
        Path.GetDirectoryName(folder) is {} parent && Path.GetDirectoryName(parent) == projects &&
        Guid.TryParseExact(Path.GetFileName(parent),"D",out _);

    private static bool IsStagedMirror(JsonElement record,string staging,string scope) =>
        Text(record,"importedFrom") == "local-1p-code" && Text(record,"cliSessionId") == scope &&
        Text(record,"stagedTranscriptPath") == Path.Combine(staging,scope+".jsonl");

    private static bool IsStagedMirror(string metadata,string staging,string scope)
    {
        if (!File.Exists(metadata)) return false;
        try
        {
            if (File.GetAttributes(metadata).HasFlag(FileAttributes.ReparsePoint)) return false;
            using var record=JsonDocument.Parse(File.ReadAllBytes(metadata));
            return IsStagedMirror(record.RootElement,staging,scope);
        }
        catch (Exception error) when (error is IOException or UnauthorizedAccessException or JsonException) { return false; }
    }

    private static HashSet<string> NativeSessionIds(string root)
    {
        var ids = new HashSet<string>(StringComparer.Ordinal);
        if (!Directory.Exists(root)) return ids;
        var staging = Path.Combine(root,"imported-staging");
        foreach (var file in Directory.EnumerateFiles(root,"local_*.json"))
        {
            if (!Guid.TryParseExact(Path.GetFileNameWithoutExtension(file)[6..],"D",out var ui)) continue;
            var scope = ui.ToString("D");
            try
            {
                if (File.GetAttributes(file).HasFlag(FileAttributes.ReparsePoint)) continue;
                using var record = JsonDocument.Parse(File.ReadAllBytes(file));
                if (IsStagedMirror(record.RootElement,staging,scope)) continue;
                if (Guid.TryParse(Text(record.RootElement,"cliSessionId"),out var cli)) ids.Add(cli.ToString("D"));
            }
            catch (Exception error) when (error is IOException or UnauthorizedAccessException or JsonException) { }
            ids.Add(scope);
        }
        return ids;
    }

    private static bool SkipMirror(string root,JsonElement row,string scope,string session,HashSet<string> nativeIds)
    {
        IEnumerable<string> ids = row.TryGetProperty("localScopes",out var scopes)
            ? scopes.EnumerateArray().Select(local => Uuid(local.GetString())).Prepend(session).Prepend(scope)
            : [scope,session];
        return ids.Any(id => nativeIds.Contains(id) || File.Exists(Path.Combine(root,"deleted_"+id)));
    }

    private static string HistoryStamp(JsonElement row) => MirrorFormat+row.GetProperty("updated").GetRawText()
        +"/"+row.GetProperty("count").GetRawText()+"/"+Text(row,"title");

    private static string HistoryCache(string dataDirectory,string organization,string root) =>
        Path.Combine(dataDirectory,"CloudCLI History Cache",Uuid(organization),Path.GetFileName(Path.GetDirectoryName(root))!);

    private static string CacheFile(string scope,string stamp) =>
        scope+"-"+Convert.ToHexStringLower(SHA256.HashData(Encoding.UTF8.GetBytes(stamp)))+".aes";

    private static void PruneCache(string cache,HashSet<string> keep)
    {
        if (!Directory.Exists(cache)) return;
        foreach (var path in Directory.EnumerateFiles(cache,"*.aes"))
            if (!keep.Contains(Path.GetFileName(path))) File.Delete(path);
    }

    private static JsonDocument? ReadCached(string path,Func<byte[],byte[]>? unprotect)
    {
        if (unprotect is null || !File.Exists(path)) return null;
        try { return JsonDocument.Parse(unprotect(File.ReadAllBytes(path))); }
        catch(Exception error) when(error is IOException or CryptographicException or JsonException) { return null; }
    }

    private static void SetMissingMirrorMode(string metadataPath)
    {
        var metadata = JsonNode.Parse(File.ReadAllBytes(metadataPath))!.AsObject();
        if (metadata["permissionMode"] is not null) return;
        metadata["permissionMode"] = "auto";
        DesktopKeyAccess.WriteProfileFile(metadataPath,JsonSerializer.SerializeToUtf8Bytes(metadata));
    }

    // Native Desktop sessions may have different UI and CLI UUIDs. Scope the lookup to
    // the active account and organization, cache only paths, and reread the choice each turn.
    internal sealed class SessionModes(string userData, string organization, params string[] alternateDirectories)
    {
        private static readonly int[] ModeWriteRetryMs = [100,250,500,750,1200];
        private readonly System.Collections.Concurrent.ConcurrentDictionary<Guid,string> files = new();
        private readonly string[] userDirectories = alternateDirectories.Length == 0
            ? AccountDirectories(userData) : [userData, .. alternateDirectories];

        private IEnumerable<string> SessionRoots(bool includeChatProfiles = false)
        {
            var org = Uuid(organization);
            string? accountId = null;
            foreach (var account in AccountRoots(userDirectories))
            {
                accountId ??= Path.GetFileName(account);
                yield return Path.Combine(account,org);
            }
            if (accountId == null) yield break;

            // A Store install can keep config.json in one location and only the
            // session tree in another. Use the confirmed account and organization.
            string? alternate = null;
            var comparer = OperatingSystem.IsWindows() ? StringComparer.OrdinalIgnoreCase : StringComparer.Ordinal;
            foreach (var directory in userDirectories.Distinct(comparer))
            {
                var root = Path.Combine(directory,"claude-code-sessions",accountId,org);
                if (!Directory.Exists(root) &&
                    (!includeChatProfiles || !Directory.Exists(ChatRoot(directory,accountId,org)))) continue;
                try { File.GetAttributes(Path.Combine(directory,"config.json")); }
                catch (FileNotFoundException)
                {
                    if (alternate != null) yield break;
                    alternate = root;
                }
            }
            if (alternate != null) yield return alternate;
        }

        internal readonly record struct Selection(string Mode, string? UltracodeModel);

        internal async Task<Selection?> ReadForSendAsync(Guid session, CancellationToken ct)
        {
            // Desktop can send the first prompt while its session metadata is still being saved.
            // Wait for that session's mode before forwarding the original request.
            foreach (int delay in ModeWriteRetryMs)
            {
                ct.ThrowIfCancellationRequested();
                try
                {
                    if (ReadSelection(session) is { } mode) return mode;
                }
                catch (Exception error) when (error is IOException or JsonException) { }
                await Task.Delay(delay,ct).ConfigureAwait(false);
            }
            ct.ThrowIfCancellationRequested();
            return ReadSelection(session);
        }

        internal string? Read(Guid session) => ReadSelection(session)?.Mode;

        private Selection? ReadSelection(Guid session)
        {
            // A Windows package can have an account config beside its managed
            // profile while the matching native session is in LocalAppData.
            foreach (var root in SessionRoots())
                if (ReadRoot(root,session) is { } mode) return mode;
            return ReadCowork(session);
        }

        private Selection? ReadRoot(string root,Guid session,bool cowork = false)
        {
            if (!Directory.Exists(root)) return null;
            var direct = Path.Combine(root,"local_"+session.ToString("D")+".json");
            if (TryRead(direct,session,out var mode,cowork))
            {
                files[session]=direct;
                return mode;
            }
            if (files.TryGetValue(session,out var known) && known != direct &&
                Path.GetDirectoryName(known) == root && TryRead(known,session,out mode,cowork)) return mode;
            foreach (var file in Directory.EnumerateFiles(root,"local_*.json"))
            {
                if (file == direct) continue;
                try
                {
                    if (!TryRead(file,session,out mode,cowork)) continue;
                }
                catch (Exception error) when (error is IOException or UnauthorizedAccessException or JsonException)
                {
                    // Desktop may be writing another session while this one sends.
                    continue;
                }
                files[session]=file;
                return mode;
            }
            return null;
        }

        private static string ChatRoot(string profile,string account,string organization) =>
            Path.Combine(profile,"local-agent-mode-sessions",account[..8],organization[..8]);

        private Selection? ReadCowork(Guid session)
        {
            // Unified Claude stores local Chat sessions under short account and
            // organization directories. The origin record confirms the full organization.
            foreach (var codeRoot in SessionRoots(includeChatProfiles:true))
            {
                var codeDirectory = new DirectoryInfo(codeRoot);
                var account = codeDirectory.Parent;
                var profile = account?.Parent?.Parent;
                if (profile == null) continue;
                var org = codeDirectory.Name;
                var root = ChatRoot(profile.FullName,account!.Name,org);
                var origin = root+".profile-origin.json";
                if (!Directory.Exists(root) || !File.Exists(origin)) continue;
                using var stream = new FileStream(origin,FileMode.Open,FileAccess.Read,FileShare.ReadWrite|FileShare.Delete);
                using var metadata = JsonDocument.Parse(stream);
                if (Text(metadata.RootElement,"mode") != "local" ||
                    !string.Equals(Text(metadata.RootElement,"org"),org,StringComparison.OrdinalIgnoreCase)) continue;
                if (ReadRoot(root,session,cowork:true) is { } mode) return mode;
            }
            return null;
        }

        internal string? PlanWorkspace(Guid session)
        {
            if (Read(session) != "plan" || !files.TryGetValue(session,out var path)) return null;
            using var stream = new FileStream(path,FileMode.Open,FileAccess.Read,FileShare.ReadWrite|FileShare.Delete);
            using var record = JsonDocument.Parse(stream);
            var value = record.RootElement;
            if (!MatchesSession(value,path,session) || Text(value,"permissionMode") != "plan") return null;
            return Text(value,"cwd");
        }

        private static bool MatchesSession(JsonElement value,string file,Guid session)
        {
            if (Guid.TryParse(Text(value,"cliSessionId"),out var cli) && cli == session) return true;
            var name = "local_"+session.ToString("D");
            return Path.GetFileNameWithoutExtension(file).Equals(name,StringComparison.OrdinalIgnoreCase) &&
                string.Equals(Text(value,"sessionId"),name,StringComparison.OrdinalIgnoreCase);
        }

        private static bool TryRead(string file,Guid session,out Selection mode,bool cowork=false)
        {
            mode=default;
            if (!File.Exists(file)) return false;
            try
            {
                if (cowork && File.GetAttributes(file).HasFlag(FileAttributes.ReparsePoint)) return false;
                using var stream = new FileStream(file,FileMode.Open,FileAccess.Read,FileShare.ReadWrite|FileShare.Delete);
                using var record = JsonDocument.Parse(stream);
                var value=record.RootElement;
                if (!MatchesSession(value,file,session)) return false;
                var permission=Text(value,"permissionMode") ?? (cowork ? "cowork" : null);
                if (string.IsNullOrEmpty(permission)) return false;
                // Read both settings from the same Code session on every turn.
                bool ultra=!cowork && value.TryGetProperty("sessionSettings",out var settings) &&
                    settings.ValueKind==JsonValueKind.Object && settings.TryGetProperty("ultracode",out var enabled) &&
                    enabled.ValueKind==JsonValueKind.True;
                mode=new Selection(permission=="manual" ? "default" : permission,ultra ? Text(value,"model") : null);
                return true;
            }
            catch (FileNotFoundException) { return false; }
        }
    }

    // Full sync runs before Claude Desktop starts. Only migrate scopes owned by this mirror,
    // and preserve the IDs of every retained frame, including any newer local turns.
    internal static void MigrateMirror(string metadataPath, string staging, string scope, string? nativeProjects = null)
    {
        var metadata = JsonNode.Parse(File.ReadAllBytes(metadataPath))!.AsObject();
        var staged = Path.Combine(staging,scope+".jsonl");
        var nativeRoot = nativeProjects ?? Path.Combine(
            Environment.GetFolderPath(Environment.SpecialFolder.UserProfile),".claude","projects");
        var cwd = (string?)metadata["cwd"];
        Dictionary<string,string?> removed = new(StringComparer.Ordinal);
        if (File.Exists(staged)) StripMirroredTools(staged,scope,removed);
        if (cwd is not null && Path.IsPathFullyQualified(cwd))
        {
            var project = Regex.Replace(cwd,@"[^A-Za-z0-9]","-");
            var native = Path.Combine(nativeRoot,project,scope+".jsonl");
            if (File.Exists(native)) StripMirroredTools(native,scope,removed);
        }
        var lastAssistant = (string?)metadata["lastAssistantUuid"];
        var retained = RetainedParent(lastAssistant,removed);
        if (metadata["permissionMode"] is null || retained != lastAssistant)
        {
            metadata["permissionMode"] ??= "auto";
            if (retained != lastAssistant)
            {
                if (retained == null) metadata.Remove("lastAssistantUuid");
                else metadata["lastAssistantUuid"] = retained;
            }
            DesktopKeyAccess.WriteProfileFile(metadataPath,JsonSerializer.SerializeToUtf8Bytes(metadata));
        }
    }

    private static string? RetainedParent(string? id, Dictionary<string,string?> removed)
    {
        while (id != null && removed.TryGetValue(id,out var parent))
            id = parent;
        return id;
    }

    private static void StripMirroredTools(string path, string scope, Dictionary<string,string?> removed)
    {
        var file = new FileInfo(path);
        if (file.Length == 0 || file.Length > 64*1024*1024 || file.Attributes.HasFlag(FileAttributes.ReparsePoint) ||
            file.Directory!.Attributes.HasFlag(FileAttributes.ReparsePoint)) return;
        var changed = false;
        using var output = new MemoryStream();
        foreach (var line in File.ReadLines(path))
        {
            if (string.IsNullOrWhiteSpace(line)) continue;
            var frame = JsonNode.Parse(line)!.AsObject();
            var parent = (string?)frame["parentUuid"];
            var retained = RetainedParent(parent,removed);
            if ((string?)frame["sessionId"] == scope && LegacyMirroredTool(frame) && (string?)frame["uuid"] is string id &&
                id != retained)
            {
                removed[id] = retained;
                changed = true;
                continue;
            }
            if (retained != parent)
            {
                frame["parentUuid"] = retained;
                JsonSerializer.Serialize(output,frame);
                changed = true;
            }
            else
                output.Write(Encoding.UTF8.GetBytes(line));
            output.WriteByte((byte)'\n');
        }
        if (changed) DesktopKeyAccess.WriteProfileFile(path,output.ToArray());
    }

    private static bool LegacyMirroredTool(JsonObject frame)
    {
        var id = (string?)frame["uuid"];
        if ((string?)frame["type"] != "assistant" || (string?)frame["userType"] != "external" ||
            id == null || frame["message"] is not JsonObject message ||
            (string?)message["id"] != "msg_"+id.Replace("-","") ||
            (string?)message["stop_reason"] != "end_turn" ||
            message["usage"] is not JsonObject usage || usage.Count != 2 ||
            (long?)usage["input_tokens"] != 0 || (long?)usage["output_tokens"] != 0 ||
            message["content"] is not JsonArray parts) return false;
        if (parts.Count == 2 && parts[0] is JsonObject call && parts[1] is JsonObject result &&
            (string?)call["type"] == "server_tool_use" && (string?)call["name"] == "bash_code_execution" &&
            (string?)result["type"] == "bash_code_execution_tool_result" &&
            (string?)call["id"] is string callId && callId.StartsWith("srvtoolu_sc",StringComparison.Ordinal) &&
            (string?)result["tool_use_id"] == callId) return true;
        if (parts.Count != 1 || parts[0] is not JsonObject part || (string?)part["type"] != "text" ||
            (string?)part["text"] is not string text) return false;
        var header = Regex.Match(text,@"\A\*\*[a-zA-Z0-9_]+\*\*\n(?=\{)");
        if (!header.Success) return false;
        try
        {
            return JsonNode.Parse(text[header.Length..]) is JsonObject tool &&
                   (tool.ContainsKey("isError") || tool.ContainsKey("toolUseResult"));
        }
        catch (JsonException) { return false; }
    }

    private static bool WriteSession(string root, string staging, Pending row, JsonElement messages, string fallbackModel)
    {
        var sessionId = "local_"+row.Scope;
        var transcript = Path.Combine(staging, row.Scope+".jsonl");
        var model = fallbackModel;
        var created = 0L;
        var updated = row.Updated;
        string? parent = null;
        using var output = new MemoryStream();
        foreach (var message in messages.EnumerateArray())
        {
            var role = Text(message,"role");
            var text = Text(message,"content");
            var kind = Text(message,"kind");
            if (role is not ("user" or "assistant") || string.IsNullOrEmpty(text) ||
                kind is not (null or "text") || Text(message,"toolName") is not null ||
                Text(message,"parentToolUseId") is not null ||
                role == "user" && text.TrimStart().StartsWith("<task-notification>",StringComparison.Ordinal))
                continue;
            var time = Timestamp(message, "timestamp", updated);
            if (created == 0) created = time;
            updated = Math.Max(updated, time);
            var id = Guid.NewGuid().ToString("D");
            model = Text(message,"model") ?? model;
            object body = role == "assistant"
                ? new { role, id = "msg_"+id.Replace("-", ""), type = "message", model,
                        content = new[]{new {type="text",text}}, stop_reason="end_turn",
                        usage = new { input_tokens=0, output_tokens=0 } }
                : new { role, content = text };
            var frame = new { parentUuid=parent, isSidechain=false, userType="external", cwd=row.Entry.Cwd,
                              sessionId=row.Scope, timestamp=DateTimeOffset.FromUnixTimeMilliseconds(time).ToString("O"),
                              type=role, uuid=id, message=body };
            JsonSerializer.Serialize(output,frame);
            output.WriteByte((byte)'\n');
            parent = id;
        }
        var metadataPath = Path.Combine(root,sessionId+".json");
        if (output.Length == 0 || File.Exists(Path.Combine(root,"deleted_"+row.Scope))) return false;
        var mode = "auto";
        if (File.Exists(metadataPath))
        {
            using var previous = JsonDocument.Parse(File.ReadAllBytes(metadataPath));
            if (!IsStagedMirror(previous.RootElement,staging,row.Scope)) return false;
            mode = Text(previous.RootElement,"permissionMode") ?? mode;
        }
        else
        {
            var inactive = Path.Combine(staging,"safecode-inactive-"+row.Scope+".json");
            if (IsStagedMirror(inactive,staging,row.Scope))
            {
                using var previous = JsonDocument.Parse(File.ReadAllBytes(inactive));
                mode = Text(previous.RootElement,"permissionMode") ?? mode;
            }
        }
        if (row.Placeholder) Directory.CreateDirectory(row.Entry.Cwd);
        DesktopKeyAccess.WriteProfileFile(transcript, output.ToArray());
        DesktopKeyAccess.WriteProfileFile(metadataPath, JsonSerializer.SerializeToUtf8Bytes(new
        {
            sessionId, cliSessionId=row.Scope, cwd=row.Entry.Cwd, originCwd=row.Entry.Cwd, title=row.Title,
            createdAt=created == 0 ? updated : created, lastActivityAt=updated, indexedAt=updated, titleSetAtMs=updated,
            model, isArchived=false, permissionMode=mode, importedFrom="local-1p-code", stagedTranscriptPath=transcript
        }));
        return true;
    }

    internal static async Task<JsonDocument?> GetAsync(HttpClient client, string url, bool optional, CancellationToken ct,
                                                       bool prefetch=false)
    {
        for (var attempt = 1; ; attempt++)
        {
            try
            {
                using var request = new HttpRequestMessage(HttpMethod.Get,url);
                if (url == Endpoint)
                {
                    request.Headers.Add("X-SafeCode-History-Mirror","1");
                    request.Headers.Add("X-SafeCode-History-Partial","1");
                }
                if (prefetch) request.Headers.Add("X-SafeCode-History-Prefetch","1");
                using var response = await client.SendAsync(request,HttpCompletionOption.ResponseHeadersRead,ct);
                if (optional && (response.StatusCode == HttpStatusCode.NotFound ||
                    (response.StatusCode == HttpStatusCode.Conflict && (prefetch || url.StartsWith(Followups+"/",StringComparison.Ordinal))))) return null;
                if (response.IsSuccessStatusCode)
                {
                    await response.Content.LoadIntoBufferAsync(ResponseLimit,ct);
                    return JsonDocument.Parse(await response.Content.ReadAsByteArrayAsync(ct));
                }
                var status = response.StatusCode;
                var code = status is HttpStatusCode.BadGateway or HttpStatusCode.ServiceUnavailable or HttpStatusCode.GatewayTimeout
                    ? (await DesktopKeyAccess.GatewayErrorDetailsAsync(response,ct)).Code : null;
                if (code == "cloudcli_web_auth_unavailable") throw new HistoryAuthorizationException();
                if (attempt == 3 || status is not
                    (HttpStatusCode.BadGateway or HttpStatusCode.ServiceUnavailable or HttpStatusCode.GatewayTimeout))
                {
                    var detail = code switch
                    {
                        "device_offline" => "请先在本机 SafeCode 恢复设备连接，再同步历史。",
                        "cloudcli_not_configured" => "请签发 Key 的网关管理员配置 CloudCLI 服务。",
                        "cloudcli_history_read_failed" => "请网关管理员检查 CloudCLI 的历史索引和会话读取日志。",
                        _ when status is HttpStatusCode.ServiceUnavailable or HttpStatusCode.BadGateway or HttpStatusCode.GatewayTimeout
                            => "请签发 Key 的网关管理员检查 CloudCLI 服务、网页授权和历史读取日志。",
                        _ => ""
                    };
                    throw new HttpRequestException($"CloudCLI 历史同步失败（HTTP {(int)status}）。"+detail, null, status);
                }
            }
            catch (HttpRequestException error) when (attempt < 3 && !ct.IsCancellationRequested &&
                error.StatusCode == null && error.HttpRequestError != HttpRequestError.SecureConnectionError) { }
            catch (HttpIOException) when (attempt < 3 && !ct.IsCancellationRequested) { }
            await Task.Delay(TimeSpan.FromMilliseconds(attempt * 400),ct);
        }
    }

    private static string Uuid(string? value) => Guid.TryParseExact(value,"D",out var id)
        ? id.ToString("D") : throw new InvalidDataException("CloudCLI 返回了无效的历史标识。");

    private static string? Text(JsonElement element, string key) =>
        element.ValueKind == JsonValueKind.Object && element.TryGetProperty(key,out var value) &&
        value.ValueKind == JsonValueKind.String ? value.GetString() : null;

    private static long Timestamp(JsonElement element,string key,long fallback)
    {
        if (!element.TryGetProperty(key,out var value)) return fallback;
        if (value.ValueKind == JsonValueKind.Number && value.TryGetInt64(out var number) && number > 0 && number < 253402300799000)
            return number < 100000000000 ? number*1000 : number;
        if (value.ValueKind == JsonValueKind.String && DateTimeOffset.TryParse(value.GetString(),CultureInfo.InvariantCulture,
                DateTimeStyles.AssumeUniversal,out var date)) return date.ToUnixTimeMilliseconds();
        return fallback;
    }
}
