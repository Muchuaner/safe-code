"""Real local SSH/SFTP authentication rotation; no VPS access or system password changes."""
import base64,hashlib,json,os,shlex,socket,subprocess,tempfile,threading,time
from pathlib import Path
import paramiko
from cryptography.hazmat.primitives import serialization as encoding
from cryptography.hazmat.primitives.asymmetric import ed25519

root=Path(__file__).resolve().parents[1]
key=paramiko.RSAKey.generate(2048)
state={'password':'fixture-old','auth':0}
key_attempts=[]
leaks=[]
def check_payload(data):
 if any(marker in data for marker in private_markers):leaks.append('unexpected SSH login data')
gateway_key_id=hashlib.sha256(b'A'*43).hexdigest()
class Files(paramiko.SFTPServerInterface):
 def stat(self,path):return paramiko.SFTPAttributes.from_stat(os.stat(path))
 def lstat(self,path):return paramiko.SFTPAttributes.from_stat(os.lstat(path))
 def open(self,path,flags,attr):
  if path.endswith('/agent.py') and state.pop('fail_upload',False):return paramiko.SFTP_PERMISSION_DENIED
  try:
   f=os.fdopen(os.open(path,flags,0o600),'r+b' if flags&(os.O_WRONLY|os.O_RDWR) else 'rb')
   h=paramiko.SFTPHandle(flags);h.readfile=f;h.writefile=f;return h
  except OSError as e:return paramiko.SFTPServer.convert_errno(e.errno)
 def chattr(self,path,attr):paramiko.SFTPServer.set_file_attr(path,attr);return paramiko.SFTP_OK
 def remove(self,path):
  if os.path.isfile(path):check_payload(Path(path).read_bytes())
  try:os.unlink(path);return paramiko.SFTP_OK
  except OSError as e:return paramiko.SFTPServer.convert_errno(e.errno)
class Server(paramiko.ServerInterface):
 def __init__(self):self.listeners={}
 def check_auth_password(self,user,password):
  if user=='keyuser':key_attempts.append('password')
  if user!='root' or password!=state['password']:return paramiko.AUTH_FAILED
  state['auth']+=1
  return paramiko.AUTH_SUCCESSFUL
 def check_auth_publickey(self,user,public_key):
  if user=='keyuser':
   key_attempts.append(public_key.get_name())
   if public_key.asbytes() in authorized:return paramiko.AUTH_SUCCESSFUL
  return paramiko.AUTH_FAILED
 def get_allowed_auths(self,user):return 'publickey,password' if user=='keyuser' else 'password'
 def check_channel_request(self,kind,channel):return paramiko.OPEN_SUCCEEDED
 def check_port_forward_request(self,address,port):
  listener=socket.socket();listener.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
  try:listener.bind(('127.0.0.1',port))
  except OSError:listener.close();return False
  actual=listener.getsockname()[1];self.listeners[actual]=listener;return actual
 def cancel_port_forward_request(self,address,port):
  if port in self.listeners:self.listeners.pop(port).close()
 def check_channel_exec_request(self,channel,command):
  check_payload(command)
  def reply():
   cmd=command.decode();parts=shlex.split(cmd);output='';status=0
   if cmd=='fixture.rotate':state['password']='fixture-new'
   elif cmd=='fixture.auth':output=str(state['auth'])
   elif cmd.startswith('test -r '):status=0 if Path(parts[-1]).is_file() else 1
   elif parts and parts[-1]=='--codex-login-status':output='SC_RESULT:"signedOut"\n'
   elif parts and parts[-1]=='--inspect':
    output='SC_RESULT:'+json.dumps({'osId':'ubuntu','hostname':'fixture-'+str(channel.get_transport().sock.getsockname()[1]),'statuses':{}})+'\n'
   elif cmd=='fixture.fail-sftp':state['fail_upload']=True
   elif cmd=='cat /etc/os-release':output='ID=ubuntu\n'
   elif cmd=='id -u':output='0\n'
   elif cmd.startswith('mktemp '):output=tempfile.mkdtemp(prefix='safe-code.',dir='/tmp')+'\n';remote_dirs.append(Path(output.strip()))
   elif '/proc/self/mountinfo' in cmd:output='mounted\n'
   elif 'network-apply-' in cmd and ' status ' in cmd:output='{"ready":true}'
   elif parts and parts[-1]=='--gateway-stdin':
    with channel.makefile('r') as stream:request=json.loads(stream.read())
    primary=channel.get_transport().sock.getsockname()[1]==listener.getsockname()[1]
    if request=={'action':'gateway_certificate'}:
     output='SC_RESULT:'+json.dumps({'pin':('b' if primary else 'c')*64})+'\n'
    elif primary and request.get('action')=='ticket_endpoint' and request.get('keyId')==gateway_key_id and 'key' not in request:
     output='SC_RESULT:'+json.dumps({'origin':'https://issuer.example.test','pin':'b'*64})+'\n'
    else:
     output='SC_ERROR:这把 Key 在当前 VPS 上不存在或已撤销。\n';status=1
   elif 'agent.py' in cmd and len(parts)>1:
    request=json.loads(Path(parts[-1]).read_text());options=request.get('options') or {}
    result={'clientId':options.get('clientId',''),'paths':[m['remote'] for m in options.get('mappings',[])]} if request['op'].startswith('mount_') else {'osId':'ubuntu','statuses':{}}
    if request['op']=='ip_prepare':result={'token':'fixture','policy':options}
    if request['op']=='ip_commit':result={'committed':True,'observedEgress':'127.0.0.1'}
    output='SC_RESULT:'+json.dumps(result)+'\n'
   if output:channel.sendall(output.encode())
   channel.send_exit_status(status);channel.shutdown_write();time.sleep(.03);channel.close()
  threading.Thread(target=reply,daemon=True).start();return True
with tempfile.TemporaryDirectory(prefix='safecode-credentials-') as directory:
 # The disposable identities live outside the project. Only the public halves
 # are registered with the loopback SSH server.
 key_folder=Path(directory)/'local identities';key_folder.mkdir(mode=0o700)
 phrase=b'fixture-local-passphrase'
 encrypted=ed25519.Ed25519PrivateKey.generate()
 (key_folder/'encrypted').write_bytes(encrypted.private_bytes(encoding.Encoding.PEM,encoding.PrivateFormat.OpenSSH,encoding.BestAvailableEncryption(phrase)))
 plain=paramiko.RSAKey.generate(2048)
 plain.write_private_key_file(str(key_folder/'plain'))
 paramiko.RSAKey.generate(2048).write_private_key_file(str(key_folder/'other'))
 authorized={plain.asbytes(),base64.b64decode(encrypted.public_key().public_bytes(encoding.Encoding.OpenSSH,encoding.PublicFormat.OpenSSH).split()[1])}
 private_markers=[phrase,os.fsencode(key_folder),*((p.read_bytes().splitlines()[1]) for p in key_folder.iterdir())]
 stop=threading.Event();transports=[];remote_dirs=[];listener=socket.socket();listener.bind(('127.0.0.1',0));listener.listen()
 def connection(sock):
  t=paramiko.Transport(sock);transports.append(t);t.add_server_key(key);t.set_subsystem_handler('sftp',paramiko.SFTPServer,Files);server=Server()
  try:
   t.start_server(server=server)
   while t.is_active() and not stop.is_set():
    channel=t.accept(.1)
    if channel:channels.append(channel)
  except (EOFError,OSError,paramiko.SSHException):pass
  finally:
   for port in list(server.listeners):server.cancel_port_forward_request('127.0.0.1',port)
 channels=[]
 def serve(listener):
  while not stop.is_set():
   try:sock,_=listener.accept()
   except OSError:return
   threading.Thread(target=connection,args=(sock,),daemon=True).start()
 second=socket.socket();second.bind(('127.0.0.1',0));second.listen()
 for endpoint in (listener,second):threading.Thread(target=serve,args=(endpoint,),daemon=True).start()
 config=Path(directory)/'fixture.json';config.write_text(json.dumps({'directory':directory,'port':listener.getsockname()[1],'second':second.getsockname()[1],'key':base64.b64encode(key.asbytes()).decode()}))
 try:
  dotnet=root/'.local/dotnet/dotnet'
  subprocess.run([str(dotnet) if dotnet.is_file() else 'dotnet','run','--project',str(root/'tools/SafeCode.CredentialRecovery.Verify'),'--',str(config)],check=True,timeout=90)
  assert 'password' not in key_attempts and {'ssh-rsa','ssh-ed25519'}<=set(key_attempts),key_attempts
  for remote in remote_dirs:
   for f in remote.iterdir():
    if f.is_file():check_payload(f.read_bytes())
  assert not leaks,leaks
  print('SSH_PRIVATE_KEY_AND_PASSPHRASE_ABSENT_FROM_COMMANDS_AND_UPLOADS')
 finally:
  stop.set();listener.close();second.close()
  for t in transports:t.close()
  import shutil
  for path in remote_dirs:shutil.rmtree(path)
