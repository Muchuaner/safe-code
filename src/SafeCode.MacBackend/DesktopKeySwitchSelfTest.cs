using System.Net;
using System.Security.Cryptography;
using System.Security.Cryptography.X509Certificates;
using System.Text;
using System.Text.Json;
using Microsoft.AspNetCore.Builder;
using Microsoft.AspNetCore.Hosting;
using Microsoft.AspNetCore.Http;
using Microsoft.Extensions.Logging;
using SafeCode.Core;

namespace SafeCode.Desktop;

internal static class DesktopKeySwitchSelfTest
{
    private static readonly JsonSerializerOptions Json=new(JsonSerializerDefaults.Web);

    internal static async Task RunAsync()
    {
        using var deadline=new CancellationTokenSource(TimeSpan.FromSeconds(90));
        var ct=deadline.Token;
        using var rsa=RSA.Create(2048);
        var certificateRequest=new CertificateRequest("CN=localhost",rsa,HashAlgorithmName.SHA256,RSASignaturePadding.Pkcs1);
        using var generated=certificateRequest.CreateSelfSigned(DateTimeOffset.UtcNow.AddMinutes(-1),DateTimeOffset.UtcNow.AddHours(1));
        using var certificate=X509CertificateLoader.LoadPkcs12(generated.Export(X509ContentType.Pkcs12),null);
        await using var first=new FixtureGateway(certificate,"first",'a');
        await using var second=new FixtureGateway(certificate,"second",'b');
        await first.StartAsync(ct);
        await second.StartAsync(ct);
        var folder=Directory.CreateTempSubdirectory("safecode-key-switch-");
        string library=Path.Combine(folder.FullName,"configLibrary");
        DesktopKeyAccess Open()=>new(folder.FullName,b=>b,b=>b,library,
            windowsPolicyPath:@"Software\SafeCode.Tests\"+folder.Name,authorizePolicy:(_,_)=>{});
        JsonElement ReadEntry(string id)
        {
            using var list=JsonDocument.Parse(File.ReadAllBytes(Path.Combine(folder.FullName,"desktop-key-list.state")));
            return list.RootElement.EnumerateArray().Single(entry=>entry.GetProperty("id").GetString()==id).Clone();
        }
        async Task AssertEntryAsync(DesktopKeyAccess access,string id,bool current,bool retained,bool pending)
        {
            var list=JsonSerializer.SerializeToElement(await access.ListKeysAsync(ct),Json);
            var row=list.EnumerateArray().Single(entry=>entry.GetProperty("id").GetString()==id);
            var saved=ReadEntry(id);
            Assert(row.GetProperty("current").GetBoolean()==current&&
                (saved.GetProperty("device").ValueKind!=JsonValueKind.Null)==retained&&
                saved.GetProperty("unbindPending").GetBoolean()==pending,
                "The active or archived Key has the wrong binding state.");
        }

        try
        {
            string firstId,secondId;
            using(var access=Open())
            {
                firstId=await access.SaveKeyAsync(Encode(first.Ticket),"Gateway A",ct);
                secondId=await access.SaveKeyAsync(Encode(second.Ticket),"Gateway B",ct);
                await SwitchAsync(access,firstId,first,expectRetained:false,switching:false,ct);
                await MessageAsync(library,first.Name,ct);

                await second.StopAsync(ct);
                try
                {
                    await access.EnableAsync("",ct,replace:true,savedId:secondId,checkDevice:true);
                    throw new Exception("An offline destination passed validation.");
                }
                catch(HttpRequestException){}
                await MessageAsync(library,first.Name,ct);
                await second.StartAsync(ct);

                await first.StopAsync(ct);
                await access.SuspendForSwitchAsync(second.Ticket,ct);
                await first.StartAsync(ct);
                await access.RetryParkedUnbindsAsync(ct);
                Assert(first.Revocations==0,"The old device was revoked before the switch committed.");

                await first.StopAsync(ct);
                await SwitchAsync(access,secondId,second,expectRetained:false,switching:true,ct);
                await MessageAsync(library,second.Name,ct);
                await AssertEntryAsync(access,firstId,current:false,retained:true,pending:true);
                Assert(first.Revocations==0,"Switch attempted to revoke the old device before recovery.");
            }

            using(var access=Open())
            {
                await RestoreAsync(access,second,ct);
                await MessageAsync(library,second.Name,ct);
                await AssertEntryAsync(access,firstId,current:false,retained:true,pending:true);
                using(var retriesLifetime=CancellationTokenSource.CreateLinkedTokenSource(ct))
                {
                    first.ConfirmRevoke=false;
                    var retries=access.RunParkedUnbindRetriesAsync(retriesLifetime.Token,TimeSpan.FromMilliseconds(100));
                    try
                    {
                        await first.StartAsync(ct);
                        while(first.Revocations==0)await Task.Delay(50,ct);
                        await AssertEntryAsync(access,firstId,current:false,retained:true,pending:true);
                        try
                        {
                            await access.EnableAsync("",ct,replace:true,savedId:firstId,checkDevice:true);
                            throw new Exception("A pending unbind was allowed to reactivate.");
                        }
                        catch(InvalidOperationException error)when(error.Message.Contains("解绑",StringComparison.Ordinal)){}
                        first.ConfirmRevoke=true;
                        while(ReadEntry(firstId).GetProperty("unbindPending").GetBoolean())
                            await Task.Delay(50,ct);
                        await AssertEntryAsync(access,firstId,current:false,retained:false,pending:false);
                        await AssertEntryAsync(access,secondId,current:true,retained:false,pending:false);
                        await MessageAsync(library,second.Name,ct);
                    }
                    finally
                    {
                        retriesLifetime.Cancel();
                        await retries;
                    }
                }
                Assert(first.Revocations>=2&&second.Revocations==0,"Recovery did not automatically retry the old gateway without confirmation.");
                int confirmedRevocations=first.Revocations;
                await access.RetryParkedUnbindsAsync(ct);
                Assert(first.Revocations==confirmedRevocations,"The old gateway was contacted again after confirming revocation.");
                await SwitchAsync(access,firstId,first,expectRetained:false,switching:true,ct);
                await MessageAsync(library,first.Name,ct);
                await SwitchAsync(access,secondId,second,expectRetained:true,switching:true,ct);
                await AssertEntryAsync(access,firstId,current:false,retained:true,pending:false);
                await access.RetryParkedUnbindsAsync(ct);
                Assert(first.Revocations==confirmedRevocations,"A healthy old gateway was automatically unbound.");

                await SwitchAsync(access,firstId,first,expectRetained:true,switching:true,ct);
                await first.StopAsync(ct);
                // A failed explicit unbind from an older client is already recorded
                // on the active binding. Switching must preserve that request.
                var disabled=JsonSerializer.SerializeToElement(await access.DisableAsync(ct),Json);
                Assert(disabled.GetProperty("unbindPending").GetBoolean(),"The active unbind was not saved.");
                await SwitchAsync(access,secondId,second,expectRetained:true,switching:true,ct);
                await AssertEntryAsync(access,firstId,current:false,retained:true,pending:true);
                await first.StartAsync(ct);
                await access.RetryParkedUnbindsAsync(ct);
                await AssertEntryAsync(access,firstId,current:false,retained:false,pending:false);
                await MessageAsync(library,second.Name,ct);
            }
            Console.WriteLine("KEY_SWITCH_OFFLINE_RESTART_AND_AUTOMATIC_REVOCATION_ON_RECOVERY_OK");
        }
        finally{folder.Delete(recursive:true);}
    }

    private static async Task SwitchAsync(DesktopKeyAccess access,string id,FixtureGateway gateway,bool expectRetained,bool switching,CancellationToken ct)
    {
        Console.WriteLine($"Testing gateway {gateway.Name}, retained={expectRetained}");
        var setup=await access.EnableAsync("",ct,replace:true,savedId:id,checkDevice:true) as DesktopKeyAccess.DeviceSetup
            ??throw new Exception("The destination did not request device setup.");
        Assert(setup.Remote==gateway.Ticket&&setup.Switching==switching,"The destination setup is incorrect.");
        Assert(setup.Existing==(expectRetained?gateway.Device:null),"The saved device proof was not restored correctly.");
        if(setup.Switching)await access.SuspendForSwitchAsync(setup.Remote,ct);
        if(setup.Existing!=null)
            await DesktopKeyAccess.DeviceControlAsync(setup.Remote,new
            {
                action="renew",setup.Existing.DeviceId,setup.Existing.DeviceProof
            },ct);
        await access.EnableAsync("",ct,replace:setup.Replace,verified:setup,device:gateway.Device);
    }

    private static async Task RestoreAsync(DesktopKeyAccess access,FixtureGateway gateway,CancellationToken ct)
    {
        var saved=await access.ReadAuthorizedDeviceAsync(ct)
            ??throw new Exception("The selected device was not available after reopening the state.");
        Assert(saved.Remote==gateway.Ticket&&saved.Existing==gateway.Device,"Reopening selected the wrong key.");
        await access.EnableAsync("",ct,useSaved:true,verified:saved,device:saved.Existing);
    }

    private static async Task MessageAsync(string library,string gateway,CancellationToken ct)
    {
        string profile=(string)DesktopKeyAccess.ReadProfileMeta(library)["appliedId"]!;
        using var configuration=JsonDocument.Parse(File.ReadAllBytes(Path.Combine(library,profile+".json")));
        var content=configuration.RootElement;
        using var client=new HttpClient {BaseAddress=new Uri(content.GetProperty("inferenceGatewayBaseUrl").GetString()!)};
        client.DefaultRequestHeaders.Authorization=new("Bearer",content.GetProperty("inferenceGatewayApiKey").GetString());
        using var res=await client.PostAsync("/v1/messages",new StringContent(
            "{\"model\":\"claude-fixture\",\"max_tokens\":16,\"messages\":[{\"role\":\"user\",\"content\":\"test\"}]}",
            Encoding.UTF8,"application/json"),ct);
        Assert(res.IsSuccessStatusCode&&
            (await res.Content.ReadAsStringAsync(ct)).Contains(gateway,StringComparison.Ordinal),
            $"The message did not reach {gateway}. HTTP {(int)res.StatusCode}.");
    }

    private static string Encode(PublicGatewayTicket ticket)=>"sc1."+Convert.ToBase64String(JsonSerializer.SerializeToUtf8Bytes(ticket,Json))
        .TrimEnd('=').Replace('+','-').Replace('/','_');

    private static void Assert(bool success,string message)
    {
        if(!success)throw new Exception(message);
    }

    private sealed class FixtureGateway(X509Certificate2 certificate,string name,char key) : IAsyncDisposable
    {
        private WebApplication? app;
        private int port;
        private int revocations;
        public string Name=>name;
        public volatile bool ConfirmRevoke=true;
        public int Revocations=>Volatile.Read(ref revocations);
        public PublicGatewayTicket Ticket=>new($"https://127.0.0.1:{port}",Convert.ToHexStringLower(SHA256.HashData(certificate.RawData)),new string(key,43));
        public DesktopKeyAccess.DeviceBinding Device=>new(new string(key,20),name+"-proof",name,18000,name+"-public");

        public async Task StartAsync(CancellationToken ct)
        {
            var builder=WebApplication.CreateSlimBuilder();
            builder.Logging.ClearProviders();
            builder.WebHost.ConfigureKestrel(options=>options.Listen(IPAddress.Loopback,port,listener=>listener.UseHttps(certificate)));
            app=builder.Build();
            app.MapGet("/v1/cloudcli/models",()=>new {data=new[]{new {id="claude-fixture"}}});
            app.MapPost("/v1/cloudcli/messages/{mode?}",(HttpRequest request)=>Authorized(request)&&
                request.Headers["X-SafeCode-Device-Proof"]==Device.DeviceProof
                ?Results.Json(new {type="message",content=new[]{new {type="text",text=name}}}):Results.Unauthorized());
            app.MapPost("/v1/device-control",async (HttpRequest request)=>
            {
                if(!Authorized(request))return Results.Unauthorized();
                using var body=await JsonDocument.ParseAsync(request.Body);
                var action=body.RootElement.GetProperty("action").GetString();
                if(action=="capability")return Results.Json(new {httpsTunnel=true});
                if(body.RootElement.GetProperty("deviceId").GetString()!=Device.DeviceId||
                    body.RootElement.GetProperty("deviceProof").GetString()!=Device.DeviceProof)return Results.BadRequest();
                if(action=="renew")return Results.Json(new {ready=true});
                if(action!="revoke")return Results.BadRequest();
                Interlocked.Increment(ref revocations);
                return Results.Json(new {revoked=ConfirmRevoke});
            });
            await app.StartAsync(ct);
            port=new Uri(app.Urls.Single()).Port;
        }

        private bool Authorized(HttpRequest request)=>request.Headers.Authorization=="Bearer "+Ticket.Key;

        public async Task StopAsync(CancellationToken ct)
        {
            if(app==null)return;
            await app.StopAsync(ct);
            await app.DisposeAsync();
            app=null;
        }
        public async ValueTask DisposeAsync()=>await StopAsync(CancellationToken.None);
    }
}
