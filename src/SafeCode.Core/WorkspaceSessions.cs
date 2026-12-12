using System.Text.Json;
using Renci.SshNet.Common;

namespace SafeCode.Core;

// Own only sessions explicitly left by switching servers. A saved address alone
// never starts an SSH connection or authorizes a different login.
public sealed class WorkspaceSessions : IDisposable
{
    private readonly record struct Identity(string Host, string User, int Port)
    {
        public static Identity Of(string host, string user, int port) => new(host.ToLowerInvariant(), user, port);
    }

    private readonly Dictionary<Identity, SshSession> idle = [];
    private bool disposed;

    public bool IsConnected(string host, string user, int port)
    {
        lock (idle) return idle.TryGetValue(Identity.Of(host, user, port), out var saved) && saved.IsConnected;
    }

    public async Task<SshSession> FindIssuerAsync(SshSession foreground, string pin, CancellationToken ct)
    {
        SshSession[] candidates;
        lock (idle) candidates = [foreground, .. idle.Values];
        async Task<bool> MatchesAsync(SshSession target)
        {
            using var timeout = CancellationTokenSource.CreateLinkedTokenSource(ct);
            timeout.CancelAfter(TimeSpan.FromSeconds(5));
            try
            {
                if (!target.IsConnected || !target.StillTrusted()) return false;
                // Only query existing connections. Never send the Key or its ID
                // to other hosts, or reconnect a server to find the issuer.
                var result = await target.RequestAsync<JsonElement>("safe_code_api",
                    new { action = "gateway_certificate" }, timeout.Token);
                return result.TryGetProperty("pin", out var value) && value.GetString() == pin;
            }
            catch (Exception error) when (!ct.IsCancellationRequested &&
                error is SshException or IOException or System.Net.Sockets.SocketException or TimeoutException
                    or OperationCanceledException or InvalidOperationException or UnauthorizedAccessException or JsonException)
            {
                return false;
            }
        }
        var matches = await Task.WhenAll(candidates.Select(MatchesAsync));
        ct.ThrowIfCancellationRequested();
        // Different SSH accounts may point to the same gateway. Prefer the
        // foreground one. Key ownership still has to be checked separately.
        int index = Array.IndexOf(matches, true);
        if (index < 0) throw new InvalidOperationException("已连接的服务器与当前 Key 不匹配，请登录签发这把 Key 的服务器。");
        return candidates[index];
    }

    public void Park(SshSession session)
    {
        session.LeaveWorkspace();
        var id = Identity.Of(session.Host, session.LoginUsername, session.Port);
        bool keep = session.HasHostControl || (session.IsConnected && session.Server != null);
        SshSession? previous;
        lock (idle)
        {
            ObjectDisposedException.ThrowIf(disposed, this);
            idle.Remove(id, out previous);
            if (keep) idle.Add(id, session);
        }
        if (!keep) session.Dispose();
        if (previous != session) previous?.Dispose();
    }

    public async Task<SshSession?> TakeAsync(ConnectionSettings settings, bool savedProfile, CancellationToken ct)
    {
        var id = Identity.Of(settings.Host, settings.Username, settings.Port);
        SshSession? candidate;
        lock (idle)
        {
            ObjectDisposedException.ThrowIf(disposed, this);
            if (!idle.TryGetValue(id, out candidate)) return null;
            if (!savedProfile && candidate.HasHostControl)
                throw new InvalidOperationException("这台服务器正在为 API Key 提供回连，请从已连接的服务器列表切换。");
            idle.Remove(id);
        }
        try
        {
            if (savedProfile && await candidate.CanReturnToWorkspaceAsync(settings, ct))
            {
                lock (idle) ObjectDisposedException.ThrowIf(disposed, this);
                ct.ThrowIfCancellationRequested();
                return candidate;
            }
            if (candidate.HasHostControl)
                throw new InvalidOperationException("无法核验这台服务器的 SSH 连接。已保留 API Key 回连，请检查网络后重试。");
        }
        catch
        {
            bool restored;
            lock (idle) restored = !disposed && idle.TryAdd(id, candidate);
            if (!restored) candidate.Dispose();
            throw;
        }
        await Task.Run(candidate.Dispose);
        return null;
    }

    public void Dispose()
    {
        SshSession[] sessions;
        lock (idle)
        {
            disposed = true;
            sessions = idle.Values.ToArray();
            idle.Clear();
        }
        Parallel.ForEach(sessions, session => session.Dispose());
    }
}

public sealed partial class SshSession
{
    internal bool StillTrusted()
    {
        var pins = new HostTrustStore(dataDirectory);
        return Fingerprint.Length > 0 && pins.Matches(pins.Describe(Host, Port, Fingerprint));
    }

    internal void LeaveWorkspace()
    {
        if (HasMounts) throw new InvalidOperationException("请先安全卸载目录，再切换服务器。");
        lock (codexGate) codexSignIn?.Cancel();
        CloseCloudCliForward(permanently: false);
        CloseDesktopForward();
        foreach (var tunnel in tunnels) DisposeMountResource(tunnel);
        tunnels.Clear();
    }

    internal async Task<bool> CanReturnToWorkspaceAsync(ConnectionSettings settings, CancellationToken ct)
    {
        if (client?.IsConnected != true || Server == null || connection != settings || Fingerprint.Length == 0)
            return false;
        try
        {
            if (!StillTrusted()) return false;
            // One round trip on the same transport detects half-open sockets
            // and a cleaned-up remote working directory before resuming.
            using var deadline = CancellationTokenSource.CreateLinkedTokenSource(ct);
            deadline.CancelAfter(TimeSpan.FromSeconds(3));
            using var probe = client.CreateCommand("test -r " + Quote(remoteDirectory + "/agent.py"));
            probe.CommandTimeout = TimeSpan.FromSeconds(3);
            await probe.ExecuteAsync(deadline.Token).WaitAsync(deadline.Token);
            return probe.ExitStatus == 0 && client.IsConnected;
        }
        catch (Exception error) when (!ct.IsCancellationRequested &&
            error is SshException or IOException or System.Net.Sockets.SocketException or TimeoutException
                or OperationCanceledException or InvalidOperationException or UnauthorizedAccessException or JsonException)
        {
            return false;
        }
    }
}
