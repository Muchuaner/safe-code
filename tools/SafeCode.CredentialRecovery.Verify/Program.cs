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
