using System.Net;
using System.Net.Sockets;
using System.Text;
using System.Text.Json;
using System.Web;
using Renci.SshNet;

namespace SafeCode.Core;

public sealed partial class SshSession
{
    private readonly object codexGate = new();
    private CodexSignIn? codexSignIn;
    private bool codexClosed;

    // The long-running login has its own SSH channel. It never enters the job
    // queue, event log, or the normal deployment stdout/stderr forwarding path.
    public async Task<object> CodexLoginAsync(string action, string attempt, CancellationToken ct)
    {
        if (action == "codexLogin.status")
            return await RequestAsync<string>("codex_login_status", null, ct);
        if (!Guid.TryParseExact(attempt, "D", out var id))
            throw new ArgumentException("登录请求已失效，请重新登录 Codex。");
        CodexSignIn login;
        lock (codexGate)
        {
            if (action == "codexLogin.start")
            {
                if (codexClosed || client?.IsConnected != true || Server?.Statuses.GetValueOrDefault("account") != true)
                    throw new InvalidOperationException("请连接服务器并设置工作用户后重试。");
                if (codexSignIn is { Finished.IsCompleted: false })
                    throw new InvalidOperationException("上一轮 Codex 登录还未结束，请稍后再试。");
                var command = prefix + "python3 -u " + Quote(remoteDirectory + "/agent.py") + " --codex-login";
                login = codexSignIn = new CodexSignIn(id, client, command, ct);
            }
            else
            {
                if (codexSignIn == null || codexSignIn.Id != id)
                    return new CodexPrompt("cancelled");
                login = codexSignIn;
                if (action == "codexLogin.cancel") login.Cancel();
            }
        }
        if (action == "codexLogin.start")
        {
            var prompt = login.Ready.Task;
            await Task.WhenAny(prompt, login.Finished);
            if (!login.Finished.IsCompleted) return await prompt;
        }
        var result = await login.Finished;
        lock (codexGate)
            if (codexSignIn == login) codexSignIn = null;
        return result;
    }

    private void CloseCodexLogin()
    {
        lock (codexGate)
        {
            codexClosed = true;
            codexSignIn?.Cancel();
            codexSignIn = null;
        }
    }

    private sealed record CodexPrompt(string State, string? Url = null);

    private sealed class CodexSignIn
    {
        private readonly CancellationTokenSource stop;
        public Guid Id { get; }
        public TaskCompletionSource<CodexPrompt> Ready { get; } = new(TaskCreationOptions.RunContinuationsAsynchronously);
        public Task<CodexPrompt> Finished { get; }

        public CodexSignIn(Guid id, SshClient owner, string command, CancellationToken ct)
        {
            Id = id;
            stop = CancellationTokenSource.CreateLinkedTokenSource(ct);
            Finished = Task.Run(() => RunAsync(owner, command));
        }

        public void Cancel()
        {
            try { stop.Cancel(); } catch (ObjectDisposedException) { }
        }

        private static bool ValidLink(string? link)
        {
            if (link is not { Length: > 0 and <= 8192 } ||
                !link.StartsWith("https://auth.openai.com/oauth/authorize?", StringComparison.Ordinal) ||
                link.Any(c => c is < '!' or > '~' or '#' or '\\') || !Uri.TryCreate(link, UriKind.Absolute, out var uri))
                return false;
            var query = HttpUtility.ParseQueryString(uri.Query);
            return query["redirect_uri"] is "http://localhost:1455/auth/callback" or "http://127.0.0.1:1455/auth/callback"
                && query["response_type"] == "code" && query["code_challenge_method"] == "S256"
                && !string.IsNullOrEmpty(query["state"]) && !string.IsNullOrEmpty(query["code_challenge"])
                && !string.IsNullOrEmpty(query["client_id"]);
        }

        private async Task<CodexPrompt> RunAsync(SshClient owner, string command)
        {
            var forwards = new List<ForwardedPortLocal>();
            using var deadline = CancellationTokenSource.CreateLinkedTokenSource(stop.Token);
            deadline.CancelAfter(TimeSpan.FromSeconds(30));
            var ct = deadline.Token;
            try
            {
                ct.ThrowIfCancellationRequested();
                // The redirect URI belongs to the VPS CLI. Both browsers must be
                // able to reach that exact port without exposing it on the LAN.
                foreach (var address in new[] { IPAddress.Loopback, IPAddress.IPv6Loopback })
                {
                    if (address.AddressFamily == AddressFamily.InterNetworkV6 && !Socket.OSSupportsIPv6) continue;
                    var forward = new ForwardedPortLocal(address.ToString(), 1455, "127.0.0.1", 1455);
                    forwards.Add(forward);
                    owner.AddForwardedPort(forward);
                    try { forward.Start(); }
                    catch (SocketException) { return new("localBusy"); }
                }
                using var remote = owner.CreateCommand(command);
                remote.CommandTimeout = TimeSpan.FromMinutes(6);
                var execution = remote.ExecuteAsync(ct);
                using var reader = new StreamReader(remote.OutputStream, Encoding.UTF8, false, 4096, true);
                async Task<CodexPrompt?> ReadAsync()
                {
                    var line = await reader.ReadLineAsync(ct).AsTask().WaitAsync(ct);
                    return line == null ? null : JsonSerializer.Deserialize<CodexPrompt>(line, JsonDefaults.Options);
                }
                var message = await ReadAsync();
                if (message?.State == "waiting")
                {
                    // A fast status-only result may already have closed the channel.
                    // Keep stdin open only for a real authorization. EOF cancels the CLI.
                    using var input = remote.CreateInputStream();
                    if (!ValidLink(message.Url)) return new("invalid");
                    deadline.CancelAfter(TimeSpan.FromMinutes(5));
                    Ready.TrySetResult(message);
                    message = await ReadAsync();
                }
                await execution.WaitAsync(ct);
                if (remote.ExitStatus != 0 || message == null) return new("failed");
                return message.State switch
                {
                    "signedIn" or "missing" or "unknown" or "busy" or "expired" or "invalid" or
                    "cancelled" or "unverified" => new(message.State),
                    _ => new("failed")
                };
            }
            catch (Exception)
            {
                // Neither SSH errors nor parser messages may echo OAuth parameters.
                return new(stop.IsCancellationRequested ? "cancelled" : ct.IsCancellationRequested ? "expired" : "failed");
            }
            finally
            {
                foreach (var listener in forwards)
                {
                    try { owner.RemoveForwardedPort(listener); } catch { }
                    DisposeMountResource(listener);
                }
                stop.Dispose();
            }
        }
    }
}
