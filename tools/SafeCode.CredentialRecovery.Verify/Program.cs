using System.Reflection;
using System.Text.Json;
using Renci.SshNet;
using Renci.SshNet.Common;
using SafeCode.Core;
using SafeCode.Desktop;

using var config=JsonDocument.Parse(File.ReadAllText(args[0]));var value=config.RootElement;
string directory=value.GetProperty("directory").GetString()!;int port=value.GetProperty("port").GetInt32();
byte[] key=Convert.FromBase64String(value.GetProperty("key").GetString()!);
static FieldInfo Field(string name)=>typeof(SshSession).GetField(name,BindingFlags.NonPublic|BindingFlags.Instance)!;
static void Check(bool condition,string message){if(!condition)throw new Exception(message);}
using var session=new SshSession(directory){MountGuardInterval=TimeSpan.FromHours(1)};
var settings=new ConnectionSettings("127.0.0.1","root","fixture-old",port);
var second=settings with {Port=value.GetProperty("second").GetInt32()};
await VerifyPrivateKeyLogin();

async Task VerifyPrivateKeyLogin()
{
    string keys=Path.Combine(directory,"local identities"), state=Path.Combine(directory,"key-session");
    var encrypted=new ConnectionSettings(settings.Host,"keyuser","",port)
    {
        PrivateKeyPath=Path.Combine(keys,"encrypted"), Passphrase="fixture-local-passphrase", NeedsPassphrase=true
    };
    var plain=encrypted with {PrivateKeyPath=Path.Combine(keys,"plain"), Passphrase=null, NeedsPassphrase=false, Port=second.Port};
    var logs=new List<string>();
    async Task Reject(ConnectionSettings login,string reason)
    {
        using var failed=new SshSession(state);
        failed.Log+=logs.Add;
        try { await failed.ConnectAsync(login,_=>true); throw new Exception("Invalid SSH key accepted"); }
        catch(InvalidOperationException error) when (error.Message.Contains(reason))
        {
            Check(!failed.IsConnected,"rejected session kept connection");
            logs.Add(error.ToString());
        }
    }
    await Reject(encrypted with {Passphrase=null},"口令");
    await Reject(encrypted with {Passphrase="incorrect-fixture"},"口令");
    await Reject(encrypted with {PrivateKeyPath=Path.Combine(keys,"missing")},"私钥");
    await Reject(plain with {PrivateKeyPath=Path.Combine(keys,"other")},"认证失败");
    using(var untrusted=new SshSession(state))
    {
        try { await untrusted.ConnectAsync(encrypted,_=>false); throw new Exception("Untrusted host accepted"); }
        catch(HostTrustRequiredException trust) { new HostTrustStore(state).Accept(trust.Key); }
    }
    using(var rsa=new SshSession(state))
    {
        var info=await rsa.ConnectAsync(plain,_=>false);
        Check(info.Hostname=="fixture-"+plain.Port,"RSA login failed on second port");
    }
    using var active=new SshSession(state){MountGuardInterval=TimeSpan.FromHours(1),IpVerificationTimeout=TimeSpan.FromSeconds(5)};
    active.Log+=logs.Add;
    var server=await active.ConnectAsync(encrypted,_=>false);
    Check(server.Hostname=="fixture-"+port && active.KeyPath=="","login key mixed with workspace key");
    using var pool=new WorkspaceSessions();
    pool.Park(active);
    Check(ReferenceEquals(await pool.TakeAsync(encrypted with {Passphrase=null},true,default),active),"key session reuse failed");
    server.MountReady=true;
    try { await active.ApplyMountsAsync([new(keys,"/home/workspace/keys")]); throw new Exception("Private key directory exposed"); }
    catch(InvalidOperationException error) when (error.Message.Contains("私钥")) { logs.Add(error.Message); }
    string share=Directory.CreateDirectory(Path.Combine(directory,"shared")).FullName;
    await active.ApplyMountsAsync([new(share,"/home/workspace/shared")]);
    Check(active.KeyPath!=encrypted.PrivateKeyPath,"login key reused as workspace identity");
    // A live, authenticated session must not reload a replaced key or retain its passphrase.
    File.Delete(encrypted.PrivateKeyPath!);
    ((SshClient)Field("mountTransport").GetValue(active)!).Dispose();
    Field("mountTransport").SetValue(active,null);
    // The fixture server may still be releasing the old forwarding port.
    for(var attempt=0;attempt<5;attempt++)
    {
        await active.RecoverMountsAsync();
        if(active.GetMountStatus().State!="reconnecting")break;
        await Task.Delay(200);
    }
    Check(active.GetMountStatus().State=="connected","key mount reconnection failed: "+active.GetMountStatus().Message);
    var originalBridge=Field("fileServer").GetValue(active);
    var replacement=plain with {Port=port};
    try
    {
        await active.ReauthenticateAsync(replacement with {PrivateKeyPath=Path.Combine(keys,"other")});
        throw new Exception("Rejected key replaced active SSH connection");
    }
    catch(InvalidOperationException error) when(error.Message.Contains("认证失败")){}
    Check(active.IsConnected && active.HasMounts,"failed rotation interrupted original connection");
    await active.ReauthenticateAsync(replacement);
    Check(active.GetMountStatus().State=="connected" && ReferenceEquals(originalBridge,Field("fileServer").GetValue(active)),
          "key rotation replaced file bridge");
    await active.UnmountAsync();
    Check(await active.ForwardCloudCliAsync() > 0,"CloudCLI key tunnel failed");
    await active.ApplyIpPolicyAsync(new(settings.Host,settings.Host,false,false,port));
    Check(active.IsConnected && active.Port==port,"key IP verification failed");
    Check(logs.All(line=>!line.Contains(keys) && !line.Contains(encrypted.Passphrase!) && !line.Contains("incorrect-fixture")),
          "SSH private key details exposed in logs or exceptions");
    Console.WriteLine("SSH RSA and encrypted Ed25519, trust, SFTP, pool, mount recovery, key rotation, CloudCLI, IP verification and log privacy passed");
}

using(var pool=new WorkspaceSessions())
{
    using var firstLogin=new SshSession(directory);
    using var secondLogin=new SshSession(directory);
    await firstLogin.ConnectAsync(settings,_=>true);
    pool.Park(firstLogin);
    await secondLogin.ConnectAsync(second,_=>true);
    Check(firstLogin.IsConnected && secondLogin.IsConnected,"first login lost");
    await Task.Delay(400); // finish disposable SFTP cleanup from initial egress checks
    string before=await secondLogin.ExecuteTextAsync("fixture.auth");
    var elapsed=System.Diagnostics.Stopwatch.StartNew();
    for(int visit=0;visit<3;visit++)
    {
        pool.Park(secondLogin);
        Check(await pool.TakeAsync(settings with {Username="other"},true,default)==null,"wrong user");
        Check(ReferenceEquals(await pool.TakeAsync(settings,true,default),firstLogin),"lost first session");
        var server=await firstLogin.RequestAsync<ServerInfo>("inspect");
        Check(await firstLogin.RequestAsync<string>("codex_login_status")=="signedOut","wrong login status");
        Check(server.Hostname=="fixture-"+settings.Port,"wrong server");
        pool.Park(firstLogin);
        Check(ReferenceEquals(await pool.TakeAsync(second,true,default),secondLogin),"lost second session");
    }
    elapsed.Stop();
    Check(before==await secondLogin.ExecuteTextAsync("fixture.auth"),"switched using a fresh authentication");
    Console.WriteLine($"SSH_POOL_SIX_SWITCHES_ZERO_REAUTH elapsed_ms={elapsed.ElapsedMilliseconds}");
    var origin=await pool.FindIssuerAsync(secondLogin,new string('b',64),default);
    Check(ReferenceEquals(firstLogin,origin),"management followed the wrong workspace");
    await origin.RequireIssuedGatewayKeyAsync(new("https://issuer.example.test",new string('b',64),new string('A',43)),default);
    Check(ReferenceEquals(secondLogin,await pool.FindIssuerAsync(secondLogin,new string('c',64),default)),"wrong foreground issuer");
    try{await pool.FindIssuerAsync(secondLogin,new string('d',64),default);throw new Exception("unknown issuer accepted");}
    catch(InvalidOperationException){}
    Console.WriteLine("SSH_POOL_PINNED_BACKGROUND_ISSUER_CHECKED");
    var pins=new HostTrustStore(directory);
    pins.Accept(pins.Describe(settings.Host,settings.Port,"replaced"));
    Check(await pool.TakeAsync(settings,true,default)==null&&!firstLogin.IsConnected,"stale pin reused");
    pool.Park(secondLogin);
    File.Delete(Path.Combine((string)Field("remoteDirectory").GetValue(secondLogin)!,"agent.py"));
    Check(await pool.TakeAsync(second,true,default)==null&&!secondLogin.IsConnected,"expired remote directory reused");
    using var reconnected=new SshSession(directory);
    await reconnected.ConnectAsync(second,_=>false);
    pool.Park(reconnected);
    pool.Dispose();
    Check(!reconnected.IsConnected,"background connection survived exit");
    Console.WriteLine("SSH_POOL_EXPIRED_DIRECTORY_RECONNECTED_CLEAN_EXIT");
}
var client=new SshClient(settings.Host,settings.Port,settings.Username,settings.Password);await client.ConnectAsync(default);
Field("client").SetValue(session,client);Field("connection").SetValue(session,settings);Field("trustedKey").SetValue(session,key);Field("remoteDirectory").SetValue(session,directory);
typeof(SshSession).GetProperty("Fingerprint")!.SetValue(session,"fixture-fingerprint");
typeof(SshSession).GetProperty("Server")!.SetValue(session,new ServerInfo{MountReady=true});
var ticket = new PublicGatewayTicket("https://alias.example.test", new string('b', 64), new string('A', 43));
await session.RequireIssuedGatewayKeyAsync(ticket, default);
try
{
    await session.RequireIssuedGatewayKeyAsync(ticket with { Pin = new string('c', 64) }, default);
    throw new Exception("Gateway management accepted an issuer with a different pin");
}
catch (InvalidOperationException error) when (error.Message.Contains("不匹配")) { }
try
{
    await session.RequireIssuedGatewayKeyAsync(ticket with { Key = new string('D', 43) }, default);
    throw new Exception("Gateway management accepted a Key issued elsewhere");
}
catch (InvalidOperationException error) when (error.Message.Contains("不存在或已撤销")) { }
Check(session.IsConnected,"Issuer verification interrupted SSH management");
Console.WriteLine("GATEWAY_ISSUER_KEY_AND_CERTIFICATE_VERIFIED_OVER_SSH");
var prefs=new ClientPreferences(Path.Combine(directory,"preferences"));
Check(!prefs.RequiresAccountConfirmation(session),"First account configuration prompted");
prefs.SaveDraft(session,new("workspace","fixture-host","fixture-work-password"));
Check(prefs.RequiresAccountConfirmation(session),"Second account configuration did not prompt");prefs.ClearDraft(session);
Check(prefs.RequiresAccountConfirmation(session),"Account confirmation history lost after deployment");
Console.WriteLine("ACCOUNT_FIRST_USE_AND_PERSISTED_CONFIRMATION_PASSED");
var result=await session.ApplyMountsAsync([new(directory,"/home/workspace/fixture")]);
var bridge=Field("fileServer").GetValue(session);var id=Field("mountClientId").GetValue(session);var remotePort=Field("mountRemotePort").GetValue(session);
await session.ExecuteTextAsync("fixture.rotate");
((SshClient)Field("mountTransport").GetValue(session)!).Dispose();Field("mountTransport").SetValue(session,null);await session.RecoverMountsAsync();
Check(session.GetMountStatus().AuthenticationRequired&&session.GetMountStatus().State=="attention","Old password did not pause recovery");
try{await session.ReauthenticateAsync("wrong");throw new Exception("Wrong password accepted");}catch(SshAuthenticationException){}
Check(ReferenceEquals(bridge,Field("fileServer").GetValue(session))&&session.HasMounts,"Wrong password destroyed file bridge");
Check(((ConnectionSettings)Field("connection").GetValue(session)!).Password=="fixture-old","Failed authentication replaced credentials");
Check(session.IsConnected,"Failed authentication closed working control connection");
await session.ExecuteTextAsync("fixture.fail-sftp");
try{await session.ReauthenticateAsync("fixture-new");throw new Exception("Failed SFTP preparation accepted");}catch(SftpPermissionDeniedException){}
Check(ReferenceEquals(bridge,Field("fileServer").GetValue(session))&&session.IsConnected,"Failed recovery preparation destroyed old resources");
Check(((ConnectionSettings)Field("connection").GetValue(session)!).Password=="fixture-old","Failed preparation committed new credentials");
Console.WriteLine("AUTHENTICATED_BUT_FAILED_SFTP_PREPARATION_PRESERVES_OLD_SESSION_PASSED");
await session.ReauthenticateAsync("fixture-new");
Check(session.GetMountStatus().State=="connected"&&!session.GetMountStatus().AuthenticationRequired,"New password did not recover mount");
Check(ReferenceEquals(bridge,Field("fileServer").GetValue(session)),"Recovery replaced file bridge");
Check(Equals(id,Field("mountClientId").GetValue(session))&&Equals(remotePort,Field("mountRemotePort").GetValue(session)),"Recovery changed mount identity or port");
Check(((ConnectionSettings)Field("connection").GetValue(session)!).Password=="fixture-new","New credentials not installed");
await session.RequestAsync<ServerInfo>("inspect");await session.UnmountAsync();Check(!session.HasMounts,"Safe unmount failed after password recovery");
Console.WriteLine("ROOT_PASSWORD_ROTATION_WRONG_PASSWORD_PRESERVATION_SAME_BRIDGE_PORT_AND_SAFE_UNMOUNT_PASSED");
var changedKey=key.ToArray();changedKey[^1]^=1;Field("trustedKey").SetValue(session,changedKey);
try{await session.ReauthenticateAsync("fixture-new");throw new Exception("Changed host identity accepted");}catch(SshConnectionException){}
Check(session.IsConnected,"Host identity rejection closed old connection");Console.WriteLine("CHANGED_HOST_IDENTITY_REJECTED_PASSED");

// Fixture-only protection; all state lives in a disposable directory, no OS credentials are used.
namespace SafeCode.Desktop
{
    internal static class LocalSecrets
    {
        public static byte[] Protect(byte[] bytes)=>bytes.ToArray();
        public static byte[] Unprotect(byte[] bytes)=>bytes.ToArray();
    }
}
